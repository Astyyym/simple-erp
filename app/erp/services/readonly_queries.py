"""手机只读端的查询层：**物理只读连接** + 列常量 + 批量余额。

为什么单独一层（不是复用 `routes/` 里的实现）：

1. 手机端所有查询必须走 `sqlite3.connect("file:...?mode=ro", uri=True)` +
   `PRAGMA busy_timeout`。主应用是 `threads=8`（`desktop_app.py:217`）且用
   `BEGIN IMMEDIATE` 写，普通连接读会撞 `database is locked`；`mode=ro` 同时让
   「只读」成为数据库层的物理保证——代码写错也写不进去。
2. 只查需要的列（**不写 `SELECT *`**，`SELECT *` 会把进价、软删原因等
   一并带进手机端可访问面）。

口径来源（不许自创，2026-10-17 复核）：

- 客户余额：权威实现是 `services/accounting.py:get_customer_account_ledger()`；
  `customer_balance_cents()` 在 `app/` 内零调用（只有测试在调），**禁止调用**。
- 今日 4 类：`routes/orders.py:_today_history()`（销售/退货，`order_date`，
  `status IN ('saved','printed')`）+ `routes/purchases.py:_purchase_today_history()`
  （拿货/退拿货，`business_date`，`status='saved'`）。**合并这两个函数的返回值**，
  不重写 UNION、不自己发明状态过滤。
- 退货单金额库里已是负数（`accounting.py:382/427`），拿货/退拿货存正数；
  手机端唯一的减法是两个净额。
"""
from __future__ import annotations

import sqlite3
from contextlib import contextmanager
from datetime import date, datetime, timedelta, timezone

from erp.db import db_path
from erp.routes.orders import _resolve_date_range, _today_history
from erp.routes.purchases import _purchase_today_history
from erp.services.accounting import get_customer_account_ledger
from erp.utils.filter_chips import ORDER_TYPE_ORDER
from erp.utils.pinyin import name_match_clause, name_match_params

# 列常量：任何新增查询都从这里挑列，避免 SELECT * 把不该给手机端的字段带出去。
CUSTOMER_COLUMNS = "c.id, c.name, c.pinyin_initials, c.phone"
PRODUCT_COLUMNS = "p.id, p.name, p.unit, p.usage_count"
DOCUMENT_COLUMNS = (
    "id, order_no, customer_id, customer_name, business_date, "
    "order_type, total_amount_cents, status, created_at"
)

# 手机端只看「生效的单据」：销售/退货有效态是 saved/printed，拿货/退拿货只有 saved。
# 与今日概览、余额口径一致（作废单不计金额，也不该出现在手机列表里）。
ORDER_STATUS_SQL = "('saved','printed')"
PURCHASE_STATUS_SQL = "('saved')"

BUSY_TIMEOUT_MS = 4000
# 手机端列表上限（2026-10-31 从 200 提到 400）。
# 为什么跟着快照一起放大：快照里的「单据详情」是从 `date_mode=all` 这份列表里取的，
# 列表只有 200 张时，详情上限再高也覆盖不到更早的单据 —— 两个上限必须一起动。
DOCUMENT_LIST_LIMIT = 400
# 商品列表上限（2026-10-31 从 60 提到 300）。
# 消防器材店的商品常见 100~300 个；60 会让「商品」页和快照都只覆盖前 60 个，
# 而且页面上没有任何提示（用户以为这就是全部）。
PRODUCT_LIST_LIMIT = 300


@contextmanager
def connect_readonly():
    """手机端唯一的数据库入口：`mode=ro` + `busy_timeout` + `query_only`。"""
    conn = sqlite3.connect(
        f"file:{db_path().as_posix()}?mode=ro", uri=True, timeout=BUSY_TIMEOUT_MS / 1000
    )
    conn.row_factory = sqlite3.Row
    conn.execute(f"PRAGMA busy_timeout={BUSY_TIMEOUT_MS}")
    conn.execute("PRAGMA query_only=1")
    try:
        yield conn
    finally:
        conn.close()


def _placeholders(values) -> str:
    return ", ".join("?" for _ in values)


def customer_balances(ids: list[int]) -> dict[int, int]:
    """一条 SQL 批量算多个客户的当前欠款（不做 N+1、不逐客户开连接）。

    口径与 `get_customer_account_ledger()` 的 `current_balance_cents` 逐项一致：
    期初 + 销售/退货（saved/printed 且未删）+ 调整（active）− 收款（active）
    − 拿货（saved 且未删）+ 退拿货（saved 且未删）。
    对拍测试见 `tests/test_mobile_queries.py`。
    """
    cleaned: list[int] = []
    for value in ids or []:
        try:
            number = int(value)
        except (TypeError, ValueError):
            continue
        if number not in cleaned:
            cleaned.append(number)
    if not cleaned:
        return {}
    sql = f"""
        SELECT c.id AS customer_id,
               COALESCE(c.opening_balance_cents, 0)
             + COALESCE((SELECT SUM(o.total_amount_cents) FROM orders o
                          WHERE o.customer_id = c.id AND o.status IN {ORDER_STATUS_SQL}
                            AND o.deleted_at IS NULL), 0)
             + COALESCE((SELECT SUM(a.amount_cents) FROM adjustments a
                          WHERE a.customer_id = c.id AND a.status='active'), 0)
             - COALESCE((SELECT SUM(p.amount_cents) FROM payments p
                          WHERE p.customer_id = c.id AND p.status='active'), 0)
             - COALESCE((SELECT SUM(po.total_amount_cents) FROM purchase_orders po
                          WHERE po.customer_id = c.id AND po.status='saved'
                            AND po.deleted_at IS NULL), 0)
             + COALESCE((SELECT SUM(pr.total_amount_cents) FROM purchase_return_orders pr
                          WHERE pr.customer_id = c.id AND pr.status='saved'
                            AND pr.deleted_at IS NULL), 0) AS balance_cents
          FROM customers c
         WHERE c.id IN ({_placeholders(cleaned)}) AND c.deleted_at IS NULL
    """
    with connect_readonly() as conn:
        rows = conn.execute(sql, cleaned).fetchall()
    return {int(row["customer_id"]): int(row["balance_cents"] or 0) for row in rows}


# ---------------------------------------------------------------------------
# 客户
# ---------------------------------------------------------------------------

def list_customers(
    q: str = "",
    *,
    only_debt: bool = False,
    # 2026-10-31：400 → 1000。门店客户数通常在几百，400 会静默截断；
    # 快照要「全部客户详情」，列表也必须是全量（快照的客户详情就是按这份列表遍历的）。
    limit: int = 1000,
    sort: str = "pinyin",
    order: str = "",
) -> dict:
    """客户列表。

    sort="pinyin"（默认，2026-10-18 用户定稿）：按拼音首字母 A→Z，同首字母再按名称，
        找不到拼音的排最后 —— 柜台前按店名首字母找客户是最快的路径。
    sort="debt"：按当前欠款从多到少，用于「谁欠得多」的追问场景。
    两种排序都在 SQL 里做名次，欠款另用批量 SQL 只算一次。

    order=""（默认）/ "asc" / "desc"：同一种排序的正倒序（2026-10-21 用户要求加切换）。
        **不传时保持各自的历史默认方向**（拼音 A→Z、欠款多→少），
        这样老调用方和缓存里的旧行为完全不变；只有显式传了才反转。"""
    q = (q or "").strip()
    where = ["c.deleted_at IS NULL"]
    params: list = []
    if q:
        where.append(name_match_clause("c."))
        params.extend(name_match_params(q))
    with connect_readonly() as conn:
        rows = conn.execute(
            f"SELECT {CUSTOMER_COLUMNS} FROM customers c WHERE {' AND '.join(where)}"
            " ORDER BY c.name COLLATE NOCASE ASC LIMIT ?",
            (*params, max(limit, 1) + 1),
        ).fetchall()
    truncated = len(rows) > limit
    rows = rows[:limit]
    balances = customer_balances([row["id"] for row in rows])
    customers = [
        {
            "id": int(row["id"]),
            "name": row["name"],
            "pinyin": row["pinyin_initials"] or "",
            "phone": row["phone"] or "",
            "balance_cents": int(balances.get(int(row["id"]), 0)),
        }
        for row in rows
    ]
    if sort == "debt":
        customers.sort(key=lambda item: (-item["balance_cents"], item["name"]))
    else:
        # 拼音排序：空拼音垫底（否则空串会排到最前，把「没填拼音」的客户顶到 A 之前）。
        customers.sort(key=lambda item: (item["pinyin"] == "", item["pinyin"], item["name"]))

    # 正倒序：只在显式传了 order 时反转。默认方向保持各自历史语义，
    # 避免老调用方（网页版、已有缓存）行为漂移。
    if order == "desc":
        customers.reverse()
    elif order == "asc" and sort == "debt":
        # 欠款的历史默认是「多→少」，asc 要的就是「少→多」，反转即可。
        customers.reverse()
    if only_debt:
        customers = [item for item in customers if item["balance_cents"] > 0]
    return {"customers": customers, "truncated": truncated, "query": q}


def customer_brief(customer_id: int) -> dict | None:
    """只取客户 id + 名称（单据列表按客户筛选时显示页头用）。"""
    with connect_readonly() as conn:
        row = conn.execute(
            "SELECT c.id, c.name FROM customers c WHERE c.id=? AND c.deleted_at IS NULL",
            (customer_id,),
        ).fetchone()
    return {"id": int(row["id"]), "name": row["name"]} if row else None


def customer_detail(
    customer_id: int, *, ledger_limit: int = 30, document_limit: int = 20
) -> dict | None:
    """客户详情：余额三段 + 最近流水 + 最近单据（含拿货/退拿货）。

    `document_limit` 从 3 提到 20（2026-10-22）：原来服务端只给 3 条，
    手机端「展开全部」永远点不出来（3 条不比 3 条多）。折叠是**显示层**的事，
    接口该给足数据；上限 20 而不是无限，是防止一个老客户几千张单把响应撑大。

    余额与流水只走 `get_customer_account_ledger()`（桌面端在用的权威实现），
    这里通过 `conn=` 传入只读连接，保证手机端**没有**可写连接。
    """
    with connect_readonly() as conn:
        row = conn.execute(
            "SELECT c.id, c.name, c.pinyin_initials, c.phone, c.address FROM customers c"
            " WHERE c.id=? AND c.deleted_at IS NULL",
            (customer_id,),
        ).fetchone()
        if row is None:
            return None
        ledger = get_customer_account_ledger(customer_id, conn=conn)
        documents = _list_documents(conn=conn, customer_id=customer_id, limit=document_limit)
    return {
        "customer": {
            "id": int(row["id"]),
            "name": row["name"],
            "pinyin": row["pinyin_initials"] or "",
            "phone": row["phone"] or "",
            "address": row["address"] or "",
        },
        "opening_balance_cents": ledger["opening_balance_cents"],
        "current_balance_cents": ledger["current_balance_cents"],
        "change_cents": ledger["current_balance_cents"] - ledger["opening_balance_cents"],
        "entries": ledger["entries"][:ledger_limit],
        "documents": documents["documents"],
        "documents_truncated": documents["truncated"],
    }


# ---------------------------------------------------------------------------
# 今日概览（4 类合并）
# ---------------------------------------------------------------------------

def _local_moment(value: str):
    """UTC `CURRENT_TIMESTAMP` 字符串 → 本地 datetime；解析失败返回 None。"""
    try:
        moment = datetime.fromisoformat(str(value))
    except (TypeError, ValueError):
        return None
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    return moment.astimezone()


def _local_hm(created_at: str) -> str:
    """`created_at` 存的是 UTC（SQLite CURRENT_TIMESTAMP），显示要换成本地时间。"""
    moment = _local_moment(created_at)
    return moment.strftime("%H:%M") if moment else ""


def _local_stamp(value: str) -> str:
    """`customer_prices.updated_at`（UTC）→ 本地 `10月17日 15:44`。

    不直接显示 UTC 原串：店主看到的时间必须是本机墙上的时间。
    """
    moment = _local_moment(value)
    if moment is None:
        return str(value or "")
    return f"{moment.month}月{moment.day}日 {moment.strftime('%H:%M')}"


def mobile_document_url(order_type: str, source_id: int) -> str:
    """今日事件跳转到**手机端**单据详情（不是桌面端 URL）。"""
    return f"/m/orders/{order_type}/{int(source_id)}"


def today_overview(today: str | None = None) -> dict:
    """今日 4 类：合并两个现成函数的返回值，按类型分组求和 + 两段净额 + 时间轴。

    - 顺序固定 `ORDER_TYPE_ORDER`（同 `filter_chips.py:19`），不自定义。
    - 单数用 `len()`，不为计数再查一次库。
    - 某类为 0 也保留该行（由模板负责显示 `0 单 ¥0`）。
    """
    day = today or date.today().isoformat()
    with connect_readonly() as conn:
        sale_return = _today_history(conn, day)
        purchases = _purchase_today_history(
            conn, day, detail_url_builder=mobile_document_url
        )

    grouped = {key: {"type": key, "count": 0, "amount_cents": 0} for key in ORDER_TYPE_ORDER}
    events = []
    for row in list(sale_return) + list(purchases):
        order_type = row.get("order_type")
        if order_type not in grouped:
            continue
        grouped[order_type]["count"] += 1
        grouped[order_type]["amount_cents"] += int(row.get("total_amount_cents") or 0)
        events.append(
            {
                "order_type": order_type,
                "order_no": row.get("order_no", ""),
                "customer_name": row.get("customer_name", ""),
                "amount_cents": int(row.get("total_amount_cents") or 0),
                "source_id": int(row.get("id") or 0),
                "time": _local_hm(row.get("created_at", "")),
                "sort_at": str(row.get("created_at", "") or ""),
            }
        )
    events.sort(key=lambda item: (item["sort_at"], item["source_id"]), reverse=True)

    by_type = [grouped[key] for key in ORDER_TYPE_ORDER]
    return {
        "date": day,
        "types": by_type,
        "net_sale_cents": grouped["sale"]["amount_cents"] + grouped["return"]["amount_cents"],
        "net_purchase_cents": (
            grouped["purchase"]["amount_cents"] - grouped["purchase_return"]["amount_cents"]
        ),
        "document_count": sum(entry["count"] for entry in by_type),
        "events": events,
    }


# ---------------------------------------------------------------------------
# 单据
# ---------------------------------------------------------------------------

def resolve_mobile_range(args) -> dict:
    """手机端日期筛选 → 统一 `start_date` / `end_date`（复用桌面端的换算，不另写规则）。

    `date_mode`：
    - `day`（按日，起止两端都含）/`month`/`year`/`all`（不加日期条件）；
    - `week`（当周）—— 2026-10-23 新增：**ISO 周，周一→周日**，
      不是「最近 7 天」。用户明确要求「周月年全是日历定义的周年月」；
    - `custom`（自定义起止区间）—— 手机端「更多筛选」用，等价于 `day` 的 range。

    默认落在「今天」，与今日概览一致。
    """
    mode = str(args.get("date_mode") or "day").strip().lower()
    # `custom` 是手机端「更多筛选」选出的自定义起止区间，语义与 `day` 的 range 完全一致。
    if mode == "custom":
        mode = "day"
    if mode not in {"day", "week", "month", "year", "all"}:
        mode = "day"
    if mode == "all":
        return {
            "mode": mode,
            "start_date": "",
            "end_date": "",
            "year": date.today().year,
            "month": date.today().month,
            "label": "全部时间",
        }

    if mode == "week":
        # 以服务端「今天」为基准取本周（周一为第一天）。客户端不自己算，
        # 避免手机时区/时钟与电脑不一致时两端算出不同的「本周」。
        anchor = date.today()
        # weekday(): 周一=0 … 周日=6
        start_day = anchor - timedelta(days=anchor.weekday())
        end_day = start_day + timedelta(days=6)
        return {
            "mode": mode,
            "start_date": start_day.isoformat(),
            "end_date": end_day.isoformat(),
            "year": start_day.year,
            "month": start_day.month,
            "label": f"{start_day.month} 月 {start_day.day} 日 – {end_day.month} 月 {end_day.day} 日",
        }

    desktop_mode = {"day": "range", "month": "month", "year": "year"}[mode]
    (_, year, month, start_date, end_date, *_rest) = _resolve_date_range(
        desktop_mode,
        str(args.get("year") or "").strip(),
        str(args.get("month") or "").strip(),
        str(args.get("start_date") or "").strip(),
        str(args.get("end_date") or "").strip(),
        None,
        None,
    )
    if mode == "year":
        label = f"{year} 年"
    elif mode == "month":
        label = f"{year} 年 {month} 月"
    elif start_date == end_date:
        label = f"{int(start_date[0:4])} 年 {int(start_date[5:7])} 月 {int(start_date[8:10])} 日"
    else:
        label = f"{start_date[5:].replace('-', '/')} – {end_date[5:].replace('-', '/')}"
    return {
        "mode": mode,
        "start_date": start_date,
        "end_date": end_date,
        "year": year,
        "month": month,
        "label": label,
    }


def list_documents(
    *,
    order_type: str = "",
    start_date: str = "",
    end_date: str = "",
    customer_id: int | None = None,
    limit: int = DOCUMENT_LIST_LIMIT,
) -> dict:
    """四类单据列表：抄桌面端 `routes/orders.py:370-388` 的 UNION 结构。

    两个不同点（都是口径要求，不是偷懒）：日期列名不同（`order_date` vs
    `business_date`），状态过滤逐表照抄（销售/退货含 printed，拿货/退拿货只有 saved）。
    """
    with connect_readonly() as conn:
        return _list_documents(
            conn=conn,
            order_type=order_type,
            start_date=start_date,
            end_date=end_date,
            customer_id=customer_id,
            limit=limit,
        )


def _list_documents(
    *,
    conn: sqlite3.Connection,
    order_type: str = "",
    start_date: str = "",
    end_date: str = "",
    customer_id: int | None = None,
    limit: int = DOCUMENT_LIST_LIMIT,
) -> dict:
    if order_type and order_type not in ORDER_TYPE_ORDER:
        order_type = ""

    def build_conditions(for_orders: bool) -> tuple[str, list]:
        if for_orders:
            conditions = ["o.deleted_at IS NULL", f"o.status IN {ORDER_STATUS_SQL}"]
            date_column = "o.order_date"
            customer_column = "o.customer_id"
        else:
            conditions = ["deleted_at IS NULL", f"status IN {PURCHASE_STATUS_SQL}"]
            date_column = "business_date"
            customer_column = "customer_id"
        params: list = []
        if start_date:
            conditions.append(f"{date_column} >= ?")
            params.append(start_date)
        if end_date:
            conditions.append(f"{date_column} <= ?")
            params.append(end_date)
        if customer_id:
            conditions.append(f"{customer_column} = ?")
            params.append(int(customer_id))
        return " AND ".join(conditions), params

    order_where, order_params = build_conditions(True)
    purchase_where, purchase_params = build_conditions(False)

    branches: list[tuple[str, list]] = []
    if not order_type or order_type in {"sale", "return"}:
        for value in (["sale", "return"] if not order_type else [order_type]):
            branches.append(
                (
                    "\nSELECT o.id, o.order_no, o.customer_id,"
                    " COALESCE(c.name, '（未知客户）') AS customer_name,"
                    " o.order_date AS business_date, o.order_type, o.total_amount_cents, o.status,"
                    " o.created_at"
                    "\n  FROM orders o LEFT JOIN customers c ON c.id = o.customer_id"
                    f"\n WHERE {order_where} AND o.order_type=?",
                    [*order_params, value],
                )
            )
    if not order_type or order_type == "purchase":
        branches.append(
            (
                "\nSELECT id, order_no, customer_id,"
                " COALESCE(customer_name, '（未知对象）') AS customer_name,"
                " business_date, 'purchase' AS order_type, total_amount_cents, status, created_at"
                f"\n  FROM purchase_orders WHERE {purchase_where}",
                list(purchase_params),
            )
        )
    if not order_type or order_type == "purchase_return":
        branches.append(
            (
                "\nSELECT id, order_no, customer_id,"
                " COALESCE(customer_name, '（未知对象）') AS customer_name,"
                " business_date, 'purchase_return' AS order_type, total_amount_cents, status, created_at"
                f"\n  FROM purchase_return_orders WHERE {purchase_where}",
                list(purchase_params),
            )
        )

    if not branches:
        return {"documents": [], "truncated": False}

    union_sql = "\nUNION ALL\n".join(branch for branch, _ in branches)
    params: list = []
    for _, branch_params in branches:
        params.extend(branch_params)

    # 排序与桌面端单据列表一致：只按「业务日期倒序 + id 倒序」。
    # 旧的 `..., order_type, id DESC` 会先按类型名分组（purchase_return → purchase
    # → return → sale），同一天的退货、拿货被整体顶到销售单前面 —— 手机端列表
    # 第一条常常是一张几千元的退货，店主以为今天在赔钱（`.alma/ux-review` A2）。
    rows = conn.execute(
        f"SELECT {DOCUMENT_COLUMNS} FROM ({union_sql})"
        " ORDER BY business_date DESC, id DESC LIMIT ?",
        (*params, max(limit, 1) + 1),
    ).fetchall()
    truncated = len(rows) > limit
    documents = [
        {
            "id": int(row["id"]),
            "order_no": row["order_no"],
            "order_type": row["order_type"],
            "customer_id": row["customer_id"],
            "customer_name": row["customer_name"],
            "business_date": row["business_date"],
            "status": row["status"],
            "amount_cents": int(row["total_amount_cents"] or 0),
            "time_label": _local_hm(row["created_at"]),
        }
        for row in rows[:limit]
    ]
    return {"documents": documents, "truncated": truncated}


def document_detail(order_type: str, document_id: int) -> dict | None:
    """单据详情：四类各自一张表；单价/数量/金额都是精确值（详情页才给精确金额）。"""
    order_type = str(order_type or "")
    if order_type not in ORDER_TYPE_ORDER:
        return None
    with connect_readonly() as conn:
        if order_type in {"sale", "return"}:
            header = conn.execute(
                "SELECT o.id, o.order_no, o.order_date AS business_date, o.order_type, o.status,"
                " o.total_amount_cents, o.notes,"
                " COALESCE(c.name, '（未知客户）') AS customer_name"
                "  FROM orders o LEFT JOIN customers c ON c.id = o.customer_id"
                " WHERE o.id=? AND o.order_type=? AND o.deleted_at IS NULL",
                (document_id, order_type),
            ).fetchone()
            if header is None:
                return None
            item_rows = conn.execute(
                "SELECT product_name, unit, quantity, unit_price_cents, subtotal_cents"
                "  FROM order_items WHERE order_id=? ORDER BY id",
                (document_id,),
            ).fetchall()
            items = [
                {
                    "name": row["product_name"],
                    "unit": row["unit"],
                    "quantity": str(row["quantity"] or ""),
                    "quantity_3dp": False,
                    "unit_price_cents": int(row["unit_price_cents"] or 0),
                    "subtotal_cents": int(row["subtotal_cents"] or 0),
                }
                for row in item_rows
            ]
        elif order_type == "purchase":
            header = conn.execute(
                "SELECT id, order_no, business_date, 'purchase' AS order_type, status,"
                " total_amount_cents, source_notes AS notes,"
                " COALESCE(customer_name, '（未知对象）') AS customer_name"
                "  FROM purchase_orders WHERE id=? AND deleted_at IS NULL",
                (document_id,),
            ).fetchone()
            if header is None:
                return None
            item_rows = conn.execute(
                "SELECT product_name, unit, quantity_3dp,"
                " unit_cost_cents AS unit_price_cents, subtotal_cents"
                "  FROM purchase_order_items WHERE purchase_order_id=? ORDER BY id",
                (document_id,),
            ).fetchall()
            items = [
                {
                    "name": row["product_name"],
                    "unit": row["unit"],
                    "quantity": str(row["quantity_3dp"] or 0),
                    "quantity_3dp": True,
                    "unit_price_cents": int(row["unit_price_cents"] or 0),
                    "subtotal_cents": int(row["subtotal_cents"] or 0),
                }
                for row in item_rows
            ]
        else:
            header = conn.execute(
                "SELECT id, order_no, business_date, 'purchase_return' AS order_type, status,"
                " total_amount_cents, notes,"
                " COALESCE(customer_name, '（未知对象）') AS customer_name"
                "  FROM purchase_return_orders WHERE id=? AND deleted_at IS NULL",
                (document_id,),
            ).fetchone()
            if header is None:
                return None
            item_rows = conn.execute(
                "SELECT product_name, unit, quantity_3dp, unit_price_cents, subtotal_cents"
                "  FROM purchase_return_items WHERE purchase_return_id=? ORDER BY id",
                (document_id,),
            ).fetchall()
            items = [
                {
                    "name": row["product_name"],
                    "unit": row["unit"],
                    "quantity": str(row["quantity_3dp"] or 0),
                    "quantity_3dp": True,
                    "unit_price_cents": int(row["unit_price_cents"] or 0),
                    "subtotal_cents": int(row["subtotal_cents"] or 0),
                }
                for row in item_rows
            ]

    return {
        "id": int(header["id"]),
        "order_no": header["order_no"],
        "order_type": header["order_type"],
        "customer_name": header["customer_name"],
        "business_date": header["business_date"],
        "status": header["status"],
        "total_cents": int(header["total_amount_cents"] or 0),
        "notes": header["notes"] or "",
        "items": items,
    }


# ---------------------------------------------------------------------------
# 商品价
# ---------------------------------------------------------------------------

def product_prices(customer_id: int, q: str = "", *, limit: int = PRODUCT_LIST_LIMIT) -> dict:
    """商品价屏：该客户专属价 + 该客户最近一次成交价，一屏并排显示。

    - 专属价来源 `customer_prices`（售价唯一来源 = 开单学习出的客户专属价）。
    - 最近成交价 = 该客户最近一张有效销售/退货单里这个商品的单价。
    - 两者不一致时由模板给差额提示，**不静默取其一**。
    """
    q = (q or "").strip()
    conditions = ["p.deleted_at IS NULL"]
    params: list = []
    if q:
        conditions.append(name_match_clause("p."))
        params.extend(name_match_params(q))
    sql = f"""
        SELECT {PRODUCT_COLUMNS},
               cp.price_cents AS customer_price_cents,
               (SELECT oi.unit_price_cents
                  FROM order_items oi JOIN orders o ON o.id = oi.order_id
                 WHERE oi.product_id = p.id AND o.customer_id = ?
                   AND o.status IN {ORDER_STATUS_SQL} AND o.deleted_at IS NULL
                 ORDER BY o.order_date DESC, o.id DESC LIMIT 1) AS last_price_cents
          FROM products p
          LEFT JOIN customer_prices cp ON cp.product_id = p.id AND cp.customer_id = ?
         WHERE {' AND '.join(conditions)}
         ORDER BY CASE WHEN cp.price_cents IS NULL THEN 1 ELSE 0 END,
                  p.usage_count DESC, p.name
         LIMIT ?
    """
    with connect_readonly() as conn:
        customer = conn.execute(
            "SELECT id, name FROM customers WHERE id=? AND deleted_at IS NULL",
            (customer_id,),
        ).fetchone()
        rows = conn.execute(
            sql, (int(customer_id), int(customer_id), *params, max(limit, 1) + 1)
        ).fetchall()
    truncated = len(rows) > limit
    products = [
        {
            "id": int(row["id"]),
            "name": row["name"],
            "unit": row["unit"],
            "customer_price_cents": (
                None if row["customer_price_cents"] is None else int(row["customer_price_cents"])
            ),
            "last_price_cents": (
                None if row["last_price_cents"] is None else int(row["last_price_cents"])
            ),
        }
        for row in rows[:limit]
    ]
    return {
        "customer": ({"id": int(customer["id"]), "name": customer["name"]} if customer else None),
        "products": products,
        "truncated": truncated,
        "query": q,
    }


CUSTOMER_PRICE_LIMIT = 200
NO_PRICE_NAME_LIMIT = 10


def product_price_summary(
    q: str = "",
    *,
    limit: int = PRODUCT_LIST_LIMIT,
    sort: str = "pinyin",
    order: str = "",
) -> dict:
    """商品优先的商品价列表：每个商品有多少客户价、价格区间（精确值）。

    2026-10-17 用户反馈：商品价页不应先选客户，应该直接搜商品名，
    点进去再看这个商品在每个客户处的专属价。这里只给列表摘要，
    详情仍走 `product_customer_prices()`，口径不分叉。
    """
    q = (q or "").strip()
    conditions = ["p.deleted_at IS NULL"]
    params: list = []
    if q:
        conditions.append(name_match_clause("p."))
        params.extend(name_match_params(q))
    # 排序：两档，与客户页「拼音 / 欠款」的结构对应（2026-10-22 用户要求）。
    # 商品没有「欠款」概念，所以第二档用**最低价** —— 店主查商品主要就是看价格。
    # 没有专属价的商品（min_price_cents IS NULL）永远垫底：它们没有可比的价格，
    # 混在价格序列里会打断「从便宜到贵」的阅读（同客户页空拼音垫底的思路）。
    if sort == "price":
        direction = "DESC" if order == "desc" else "ASC"
        order_by = (
            "CASE WHEN MIN(cp.price_cents) IS NULL THEN 1 ELSE 0 END, "
            f"MIN(cp.price_cents) {direction}, p.name COLLATE NOCASE ASC"
        )
    else:
        # 拼音：空拼音**始终垫底**，所以这一项固定 ASC、不跟 direction 翻转。
        # 写成 f"... {direction}" 是个真踩过的坑：倒序时空串会翻到最前，
        # 把「没填拼音」的商品顶到 Z 之后（看起来像排序坏了）。
        direction = "DESC" if order == "desc" else "ASC"
        order_by = (
            "p.pinyin_initials = '' ASC, "
            f"p.pinyin_initials COLLATE NOCASE {direction}, "
            "p.name COLLATE NOCASE ASC"
        )
    sql = f"""
        SELECT p.id, p.name, p.unit,
               COUNT(cp.id) AS price_count,
               MIN(cp.price_cents) AS min_price_cents,
               MAX(cp.price_cents) AS max_price_cents
          FROM products p
          LEFT JOIN customer_prices cp ON cp.product_id = p.id
         WHERE {' AND '.join(conditions)}
         GROUP BY p.id
         ORDER BY {order_by}
         LIMIT ?
    """
    with connect_readonly() as conn:
        rows = conn.execute(sql, (*params, max(limit, 1) + 1)).fetchall()
    truncated = len(rows) > limit
    products = [
        {
            "id": int(row["id"]),
            "name": row["name"],
            "unit": row["unit"],
            "price_count": int(row["price_count"] or 0),
            "min_price_cents": (
                None if row["min_price_cents"] is None else int(row["min_price_cents"])
            ),
            "max_price_cents": (
                None if row["max_price_cents"] is None else int(row["max_price_cents"])
            ),
        }
        for row in rows[:limit]
    ]
    return {"products": products, "truncated": truncated, "query": q}


def product_customer_prices(
    product_id: int,
    *,
    limit: int = CUSTOMER_PRICE_LIMIT,
    q: str = "",
    sort: str = "price",
    order: str = "desc",
) -> dict | None:
    """商品视角：这个商品在**每个客户**那里的专属价。

    与桌面端商品编辑页的「客户专属价」卡片同源：都是 `customer_prices` JOIN
    `customers`，**不额外过滤已删客户**（桌面端也没有），否则两边会少一行。
    `last_price_cents` 仍按「该客户最近一张有效销售/退货单里这个商品的单价」取，
    与 `product_prices()` 的口径一致，供模板给差额提示。

    2026-10-24（用户要求，App 商品详情页加搜索与排序）：
    - `q`：按客户名称 / 拼音首字母 / 全拼过滤（复用 `name_match_clause`，与其它页同源）；
    - `sort="price"`（默认）/ `"pinyin"`：按专属价或客户拼音排；
    - `order="desc"`（默认，价格降序）/ `"asc"`。
      默认值保持历史行为不变（HTML 页面与既有测试都按价格降序断言）。
    """
    q = (q or "").strip()
    if sort not in {"price", "pinyin"}:
        sort = "price"
    descending = (order or "desc").strip() != "asc"
    direction = "DESC" if descending else "ASC"
    if sort == "pinyin":
        # 空拼音**始终垫底**（与客户列表同一约定）：写成 f"... {direction}" 时
        # 倒序会把空串翻到最前，看起来像「排序坏了」。
        order_by = (
            "CASE WHEN COALESCE(c.pinyin_initials, '') = '' THEN 1 ELSE 0 END, "
            f"c.pinyin_initials COLLATE NOCASE {direction}, c.name COLLATE NOCASE ASC, c.id ASC"
        )
    else:
        order_by = f"cp.price_cents {direction}, c.name COLLATE NOCASE ASC, c.id ASC"
    where = ["cp.product_id = ?"]
    params: list = [int(product_id)]
    if q:
        where.append(name_match_clause("c."))
        params.extend(name_match_params(q))
    with connect_readonly() as conn:
        product = conn.execute(
            "SELECT id, name, unit FROM products WHERE id=? AND deleted_at IS NULL",
            (product_id,),
        ).fetchone()
        if product is None:
            return None
        rows = conn.execute(
            f"""
            SELECT cp.customer_id, c.name AS customer_name,
                   c.deleted_at AS customer_deleted_at,
                   cp.price_cents, cp.updated_at,
                   (SELECT oi.unit_price_cents
                      FROM order_items oi JOIN orders o ON o.id = oi.order_id
                     WHERE oi.product_id = ? AND o.customer_id = cp.customer_id
                       AND o.status IN {ORDER_STATUS_SQL} AND o.deleted_at IS NULL
                     ORDER BY o.order_date DESC, o.id DESC LIMIT 1) AS last_price_cents
              FROM customer_prices cp
              JOIN customers c ON c.id = cp.customer_id
             WHERE {' AND '.join(where)}
             ORDER BY {order_by}
             LIMIT ?
            """,
            (int(product_id), *params, max(limit, 1) + 1),
        ).fetchall()
        # 「没有这个商品专属价」的客户：只在未删客户里算，避免把回收站里的名字点出来。
        missing_rows = conn.execute(
            "SELECT c.id, c.name FROM customers c"
            " WHERE c.deleted_at IS NULL"
            "   AND NOT EXISTS (SELECT 1 FROM customer_prices cp"
            "                    WHERE cp.product_id=? AND cp.customer_id=c.id)"
            " ORDER BY c.name COLLATE NOCASE ASC, c.id ASC",
            (int(product_id),),
        ).fetchall()
    truncated = len(rows) > limit
    prices = [
        {
            "customer_id": int(row["customer_id"]),
            "customer_name": row["customer_name"],
            "customer_deleted": row["customer_deleted_at"] is not None,
            "price_cents": int(row["price_cents"]),
            "updated_at": row["updated_at"],
            "updated_label": _local_stamp(row["updated_at"]),
            "last_price_cents": (
                None if row["last_price_cents"] is None else int(row["last_price_cents"])
            ),
        }
        for row in rows[:limit]
    ]
    return {
        "product": {
            "id": int(product["id"]),
            "name": product["name"],
            "unit": product["unit"],
        },
        "prices": prices,
        "price_count": len(prices),
        "truncated": truncated,
        "query": q,
        "sort": sort,
        "order": "desc" if descending else "asc",
        "customers_without_price": {
            "count": len(missing_rows),
            "names": [row["name"] for row in missing_rows[:NO_PRICE_NAME_LIMIT]],
        },
    }


def customer_price_list(customer_id: int, *, limit: int = CUSTOMER_PRICE_LIMIT) -> dict | None:
    """客户视角：这个客户有哪些商品的专属价（价格降序），用于客户详情「专属价」段。"""
    with connect_readonly() as conn:
        customer = conn.execute(
            "SELECT id, name FROM customers WHERE id=? AND deleted_at IS NULL",
            (customer_id,),
        ).fetchone()
        if customer is None:
            return None
        rows = conn.execute(
            f"""
            SELECT cp.product_id, p.name AS product_name, p.unit,
                   cp.price_cents, cp.updated_at,
                   (SELECT oi.unit_price_cents
                      FROM order_items oi JOIN orders o ON o.id = oi.order_id
                     WHERE oi.product_id = cp.product_id AND o.customer_id = ?
                       AND o.status IN {ORDER_STATUS_SQL} AND o.deleted_at IS NULL
                     ORDER BY o.order_date DESC, o.id DESC LIMIT 1) AS last_price_cents
              FROM customer_prices cp
              JOIN products p ON p.id = cp.product_id AND p.deleted_at IS NULL
             WHERE cp.customer_id = ?
             ORDER BY cp.price_cents DESC, p.name COLLATE NOCASE ASC, p.id ASC
             LIMIT ?
            """,
            (int(customer_id), int(customer_id), max(limit, 1) + 1),
        ).fetchall()
    truncated = len(rows) > limit
    prices = [
        {
            "product_id": int(row["product_id"]),
            "product_name": row["product_name"],
            "unit": row["unit"],
            "price_cents": int(row["price_cents"]),
            "updated_at": row["updated_at"],
            "updated_label": _local_stamp(row["updated_at"]),
            "last_price_cents": (
                None if row["last_price_cents"] is None else int(row["last_price_cents"])
            ),
        }
        for row in rows[:limit]
    ]
    return {
        "customer": {"id": int(customer["id"]), "name": customer["name"]},
        "prices": prices,
        "price_count": len(prices),
        "truncated": truncated,
    }
