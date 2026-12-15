from datetime import date
from decimal import InvalidOperation
from uuid import uuid4

from flask import Blueprint, render_template, request, redirect, url_for, Response, jsonify
from erp.db import get_db
from erp.services import readonly_queries
from erp.services.accounting import (
    CUSTOMER_NAME_MAX_LENGTH,
    CustomerNameConflict,
    create_customer,
    customer_name_conflict,
    get_customer_account_ledger,
    normalize_customer_name,
)
from erp.services.master_data_import import (
    CUSTOMER_HEADERS,
    CUSTOMER_TEMPLATE_NOTES,
    build_customer_preview,
    customer_totals,
    ImportPreview,
)
from erp.services.master_data_quality import COMPLETION_ORIGINS_SQL
from erp.services.reconciliation import customer_recent_reconciliations, last_recon_map
from erp.utils.exporting import (
    customer_export_headers,
    customer_export_rows,
    export_filename,
    workbook_download,
)
from erp.utils.errors import error_response, not_found
from erp.utils.importing import ImportFileError, ImportResult, excel_template, read_upload_detailed
from erp.utils.money import yuan_to_cents, cents_to_yuan
from erp.utils.pinyin import name_like_pattern, name_match_clause, name_match_params, pinyin_fields as build_pinyin_fields
from erp.utils.backup import list_backups

customers_bp = Blueprint("customers", __name__, url_prefix="/customers")

CUSTOMER_NOT_FOUND_MESSAGE = "客户不存在，可能已被删除或从未存在。"
# SQLite INTEGER 只有 64 位：超出这个范围的值不可能存在于库里。
MAX_SQLITE_INTEGER = (1 << 63) - 1


@customers_bp.before_request
def _reject_out_of_range_customer_ids():
    """超长客户 id 直接按「客户不存在」返回 404，不再 500。

    `<int:customer_id>` 只要求「一串数字」，`/customers/999…9`（30 位）也能匹配进视图；
    随后这个 Python 大整数绑进 SQLite 参数时抛 `OverflowError: Python int too large
    to convert to SQLite INTEGER` → 500。与 `routes/orders.py` 的
    `_reject_out_of_range_document_ids` 同一口径（那是单据侧，这里是客户侧）。
    """
    value = (request.view_args or {}).get("customer_id")
    if isinstance(value, int) and not 1 <= value <= MAX_SQLITE_INTEGER:
        return _customer_not_found()
    return None


def _customer_not_found():
    """客户不存在（含已删除）：统一中文 404，回到客户列表，不给 500。"""
    return not_found(CUSTOMER_NOT_FOUND_MESSAGE, back_url=url_for("customers.list_customers"))


def _backup_hint() -> dict:
    """A-6/A-7：迁移前提醒与「本库尚无任何备份」告警。"""
    return {"has_backup": bool(list_backups())}


def _requested_opening_balance_cents() -> int:
    """解析期初余额；非法输入抛出 ValueError（供调用方转成中文错误页）。"""
    try:
        return yuan_to_cents(request.form.get("opening_balance", "0") or "0")
    except (InvalidOperation, TypeError, ValueError):
        raise ValueError("期初余额不是有效数字，请填写例如 0.00 的金额") from None

@customers_bp.get("/import/template")
def download_import_template():
    return excel_template(list(CUSTOMER_HEADERS[1]), "客户导入模板.xlsx", CUSTOMER_TEMPLATE_NOTES)


@customers_bp.get("/export.xlsx")
def export_customers_excel():
    q = request.args.get("q", "").strip()
    with get_db() as conn:
        customers, _suggestions, _truncated, _todo, _stale = _customer_list_context(conn, q)
    return workbook_download(
        customer_export_headers(),
        customer_export_rows(customers),
        sheet_title="客户导出",
        filename=export_filename("客户导出"),
    )


def _customer_balance_map(conn, customer_ids: list[int]) -> dict[int, int]:
    """一次算出这批客户的**当前欠款**（分），口径与账款管理页 / 手机端完全一致。

    正数 = 客户欠我（应收），负数 = 我欠客户（多付/预付）。

    为什么必须与 `services/accounting.py:get_customer_account_ledger()` 逐项同源：
    客户列表这一列现在显示「欠款」而不是「期初」，如果这里换一套加减法，
    同一个客户在客户管理页和账款管理页会给出两个数 —— 那比不显示更糟。
    加减项：期初 + 销售/退货（saved/printed 且未删）+ 调整（active）
    − 收款（active）− 拿货（saved 且未删）+ 退拿货（saved 且未删）。
    """
    ids = sorted({int(value) for value in customer_ids})
    if not ids:
        return {}
    placeholders = ",".join("?" for _ in ids)
    rows = conn.execute(
        f"""
        SELECT c.id AS customer_id,
               COALESCE(c.opening_balance_cents, 0)
             + COALESCE((SELECT SUM(o.total_amount_cents) FROM orders o
                          WHERE o.customer_id = c.id AND o.status IN ('saved','printed')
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
         WHERE c.id IN ({placeholders})
        """,
        ids,
    ).fetchall()
    return {int(row["customer_id"]): int(row["balance_cents"] or 0) for row in rows}


def _customer_document_count_map(conn, customer_ids: list[int]) -> dict[int, int]:
    """一次算出这批客户各有多少张**未删除的单据**（销售/退货 + 拿货 + 退拿货）。

    A5/B3：行内「删除」一次点击就没，删之前必须告诉用户「你正在删掉的是 9 张单据的客户」。
    单据数在列表页没有现成聚合，这里补一次批量查询（不逐行查，避免 N+1）。
    口径 = `deleted_at IS NULL`（回收站里的单据不算「还在」），
    与 `_customer_balance_map()` 取单据的那几张表同源。
    """
    ids = sorted({int(value) for value in customer_ids})
    if not ids:
        return {}
    placeholders = ",".join("?" for _ in ids)
    rows = conn.execute(
        f"""
        SELECT customer_id, SUM(doc_count) AS doc_count FROM (
            SELECT customer_id, COUNT(*) AS doc_count FROM orders
             WHERE customer_id IN ({placeholders}) AND deleted_at IS NULL
             GROUP BY customer_id
            UNION ALL
            SELECT customer_id, COUNT(*) AS doc_count FROM purchase_orders
             WHERE customer_id IN ({placeholders}) AND deleted_at IS NULL
             GROUP BY customer_id
            UNION ALL
            SELECT customer_id, COUNT(*) AS doc_count FROM purchase_return_orders
             WHERE customer_id IN ({placeholders}) AND deleted_at IS NULL
             GROUP BY customer_id
        )
        GROUP BY customer_id
        """,
        (*ids, *ids, *ids),
    ).fetchall()
    return {int(row["customer_id"]): int(row["doc_count"] or 0) for row in rows}


# 「超过 30 天没对账」的阈值（2026-12-08）。与客户列表「上次对账」列的警示色同一个数：
# 严格大于 30 天才算「该出单了」，第 30 天当天仍是正常色（口径写死在这里，模板只读）。
STALE_RECON_DAYS = 30


def _recon_age_today() -> date:
    return date.today()


def _recon_age_days(last_end: str | None, today: date) -> int | None:
    """上次对账截止日距今天数；没有记录 / 日期坏掉返回 None（模板显示「从未对账」）。"""
    if not last_end:
        return None
    try:
        parsed = date.fromisoformat(str(last_end).strip())
    except (TypeError, ValueError):
        return None
    return (today - parsed).days


def _stale_recon_customer_ids(last_recon: dict[int, str], balances: dict[int, int], today: date) -> set[int]:
    """「欠款待对账」的客户 id。

    口径（2026-12-08 用户决定）：**有欠款**（当前余额 > 0）且满足任一：
      - 从未对账（没有「已出单且截止日非空」的快照）；
      - 上次对账截止日距今**严格大于** 30 天。

    余额直接用 `customer_balance_map()` 的结果，不在这里另算一套加减法；
    「我欠对方 / 已结清」（余额 ≤ 0）不算 —— 该收的钱都没有，谈不上催对账。
    「从未对账」此前被有意排除，导致新装第一天空列表；用户要求并进来。
    """
    stale: set[int] = set()
    for customer_id, balance in balances.items():
        if balance <= 0:
            continue
        last_end = last_recon.get(int(customer_id))
        days = _recon_age_days(last_end, today)
        if days is None or days > STALE_RECON_DAYS:
            stale.add(int(customer_id))
    return stale


def _customer_list_context(conn, q: str = "", quality: str = "", sort: str = "", order: str = "", today: date | None = None):
    # 待补全口径（2026-10-14 第二轮）：来源 = 开单攒出 + 批量导入，且电话与地址都为空。
    # 必须与 services/master_data_quality 同源，别在这里另写一套条件。
    todo_sql = (
        f" AND origin IN {COMPLETION_ORIGINS_SQL}"
        " AND TRIM(COALESCE(phone, ''))='' AND TRIM(COALESCE(address, ''))=''"
        if quality == "todo"
        else ""
    )
    # 排序（2026-10-24 用户要求，与手机端客户页同构）：
    #   sort=""（默认）/ "name" = 按名称（NOCASE），维持历史行为；
    #   sort="pinyin" = 按拼音 A→Z，空拼音始终垫底（不跟方向翻转）；
    #   sort="debt"   = 按当前欠款（多→少为正序），需要先算余额再在 Python 里排。
    # order="desc" 才反转；默认 asc —— 与手机端「只在倒序时传 order」同一约定。
    descending = order == "desc"
    direction = "DESC" if descending else "ASC"
    if sort == "pinyin":
        order_by = (
            "ORDER BY (CASE WHEN COALESCE(pinyin_full, '') = '' THEN 1 ELSE 0 END), "
            f"pinyin_full COLLATE NOCASE {direction}, name COLLATE NOCASE ASC, id ASC"
        )
    else:
        order_by = "ORDER BY name COLLATE NOCASE ASC, id ASC"
    # 按欠款排序 / 按「超过 30 天没对账」筛时不能靠 SQL 的 LIMIT 截断（顺序或命中的客户
    # 还没算出来），先取全量再排/筛再截。
    fetch_limit = "" if sort == "debt" or quality == "stale" else " LIMIT 200"
    if q:
        customers = conn.execute(
            f"SELECT * FROM customers WHERE deleted_at IS NULL AND ({name_match_clause()} OR phone LIKE ? OR address LIKE ?)"
            + todo_sql
            + f" {order_by}{fetch_limit}",
            (*name_match_params(q), name_like_pattern(q), name_like_pattern(q)),
        ).fetchall()
    else:
        customers = conn.execute(
            "SELECT * FROM customers WHERE deleted_at IS NULL"
            + todo_sql
            + f" {order_by}{fetch_limit}"
        ).fetchall()
    # 2026-10-24：列表把「期初」换成「欠款」（用户要求，同手机端）。
    # 一次批量 SQL 算好，模板只负责上色（正数绿=别人欠我，负数红=我欠别人）。
    balances = _customer_balance_map(conn, [row["id"] for row in customers])
    # A5/B3：删除确认文案要报「还有几张单据」，同样一次批量查好（模板只读）。
    document_counts = _customer_document_count_map(conn, [row["id"] for row in customers])
    # 2026-12-08「上次对账」列：客户 → 最近一张已出单快照的 end_date（一次批量查完）。
    # 口径与对账台账一致（只算已出单、end_date 非空、取最大截止日）。
    last_recon = last_recon_map(conn)
    today = today or _recon_age_today()
    stale_ids = _stale_recon_customer_ids(last_recon, balances, today)
    records = []
    for row in customers:
        record = dict(row)
        record["balance_cents"] = balances.get(int(row["id"]), 0)
        record["document_count"] = document_counts.get(int(row["id"]), 0)
        last_end = last_recon.get(int(row["id"]))
        record["last_recon_end"] = last_end or ""
        record["last_recon_days"] = _recon_age_days(last_end, today)
        record["last_recon_stale"] = int(row["id"]) in stale_ids
        records.append(record)
    if quality == "stale":
        # 「欠款待对账」= 有欠款 且（从未对账 或 上次截止日距今 > 30 天）。
        # 该收的钱一分没有的客户不进这个筛选（见 _stale_recon_customer_ids）。
        records = [record for record in records if record["last_recon_stale"]]
    # chip 上的数字口径是「全库」（不是当前这页结果），否则用户看不出还有多少家该对账了。
    stale_count = len(stale_ids)
    if sort == "debt":
        # 欠款正序 = 多→少（柜台最常问「谁欠得多」）；倒序 = 少→多。
        records.sort(key=lambda item: (-item["balance_cents"], item["name"]), reverse=descending)
        truncated = len(records) > 200
        records = records[:200]
    else:
        truncated = len(records) >= 200
        records = records[:200]
    customers = records
    suggestions = conn.execute(
        f"SELECT DISTINCT name FROM customers WHERE deleted_at IS NULL AND {name_match_clause()} ORDER BY name LIMIT 20",
        (*name_match_params(q),),
    ).fetchall()
    todo_count = conn.execute(
        "SELECT COUNT(*) AS c FROM customers WHERE deleted_at IS NULL"
        f" AND origin IN {COMPLETION_ORIGINS_SQL}"
        " AND TRIM(COALESCE(phone, ''))='' AND TRIM(COALESCE(address, ''))=''"
    ).fetchone()["c"]
    return customers, suggestions, truncated, todo_count, stale_count


@customers_bp.post("/import")
def import_customers():
    """B-4：第一段——只解析出预览，不落库。"""
    try:
        headers, rows = read_upload_detailed(request.files.get("file"), CUSTOMER_HEADERS)
    except (ImportFileError, AttributeError) as exc:
        message = str(exc) if str(exc) else "请选择要导入的文件"
        with get_db() as conn:
            customers, suggestions, truncated, todo_count, stale_count = _customer_list_context(conn)
        return _render_customer_list(
            customers, suggestions, truncated, todo_count, stale_count,
            status_code=400,
            import_error=message,
        )

    with get_db() as conn:
        existing_names = {row["name"] for row in conn.execute("SELECT name FROM customers WHERE deleted_at IS NULL")}
        soft_deleted = {row["name"] for row in conn.execute("SELECT name FROM customers WHERE deleted_at IS NOT NULL")}
    same_name = request.form.get("same_name", "skip")
    if same_name not in ("skip", "update"):
        same_name = "skip"
    preview = build_customer_preview(headers, rows, existing_names, soft_deleted, same_name=same_name)
    preview.batch_id = uuid4().hex
    return render_template(
        "import_preview.html",
        kind="customers",
        title="客户导入预览",
        action_url=url_for("customers.import_customers_confirm"),
        back_url=url_for("customers.list_customers"),
        preview=preview,
        totals=customer_totals(preview),
        cents_to_yuan=cents_to_yuan,
        **_backup_hint(),
    )


@customers_bp.post("/import/confirm")
def import_customers_confirm():
    """B-4：第二段——服务端二次校验后落库。"""
    raw = request.form.get("preview_json", "")
    # 同名策略已经在预览阶段烘进 preview.rows[].action（add/update/skip），
    # 这里不再读 same_name：确认段的职责是二次校验后按 action 落库。
    try:
        preview = ImportPreview.from_json(raw)
    except Exception:  # noqa: BLE001 — 预览态损坏一律拒绝，不猜测
        return error_response("导入预览已失效，请重新上传文件。", title="导入未执行",
                              back_url=url_for("customers.list_customers"))
    if preview.kind != "customers":
        return error_response("导入预览类型不匹配，请重新上传。", title="导入未执行",
                              back_url=url_for("customers.list_customers"))

    result = ImportResult()
    with get_db() as conn:
        existing_names = {row["name"] for row in conn.execute("SELECT name FROM customers WHERE deleted_at IS NULL")}
        soft_deleted = {row["name"] for row in conn.execute("SELECT name FROM customers WHERE deleted_at IS NOT NULL")}
        for row in preview.rows:
            if row.action == "error":
                result.add_error(f"第{row.line_number}行：{row.reason}")
                continue
            if row.action == "skip":
                result.skipped += 1
                continue
            name = row.payload.get("name", "")
            # 二次校验：预览后库可能已变化。
            if name in soft_deleted:
                result.add_error(f"第{row.line_number}行：该名称已被回收站记录占用")
                continue
            if row.action == "add":
                if name in existing_names:
                    result.skipped += 1
                    continue
                initials, full = build_pinyin_fields(name)
                conn.execute(
                    "INSERT INTO customers(name, phone, address, opening_balance_cents, pinyin_initials, pinyin_full, origin) VALUES (?, ?, ?, ?, ?, ?, 'import')",
                    (name, row.payload.get("phone", ""), row.payload.get("address", ""),
                     int(row.payload.get("opening_balance_cents", 0)), initials, full),
                )
                existing_names.add(name)
                result.added += 1
                if row.completion:
                    # 字段不完整的新增行：列表里已经带上「待补全」徽标，摘要里如实报数。
                    result.pending_completion += 1
            elif row.action == "update":
                if name not in existing_names:
                    result.add_error(f"第{row.line_number}行：同名客户已不存在，无法更新")
                    continue
                # 只覆盖可空档案字段，不动业务流水。
                conn.execute(
                    "UPDATE customers SET phone=?, address=?, opening_balance_cents=?, updated_at=CURRENT_TIMESTAMP WHERE name=? AND deleted_at IS NULL",
                    (row.payload.get("phone", ""), row.payload.get("address", ""),
                     int(row.payload.get("opening_balance_cents", 0)), name),
                )
                result.added += 1
        customers, suggestions, truncated, todo_count, stale_count = _customer_list_context(conn)
    return _render_customer_list(
        customers, suggestions, truncated, todo_count, stale_count,
        import_result=result,
    )


def _render_customer_list(customers, suggestions, truncated, todo_count, stale_count=0, *, status_code: int = 200, **extra):
    """客户列表页的统一出口（4 条路径都从这里渲染，避免各自漏传新变量）。"""
    context = {
        "customers": customers,
        "suggestions": suggestions,
        "truncated": truncated,
        "todo_count": todo_count,
        "stale_count": stale_count,
        "quality": "",
        "sort": "",
        "order": "",
        "cents_to_yuan": cents_to_yuan,
        "q": "",
        "name_max_length": CUSTOMER_NAME_MAX_LENGTH,
        **_backup_hint(),
    }
    context.update(extra)
    return render_template("customers/list.html", **context), status_code


@customers_bp.get("/")
def list_customers():
    q = request.args.get("q", "").strip()
    # 档案筛选与排序都只接受白名单取值（不把任意串带进查询）。
    quality = request.args.get("quality", "").strip()
    # 2026-12-08 加 "stale"（超过 30 天没对账）；白名单外的值一律当「全部」。
    if quality not in ("", "todo", "stale"):
        quality = ""
    sort = request.args.get("sort", "").strip()
    if sort not in ("", "pinyin", "debt"):
        sort = ""
    # 正倒序：只有显式 desc 才反转，默认保持各排序的历史方向（与手机端同一约定）。
    order = request.args.get("order", "").strip()
    if order not in ("", "asc", "desc"):
        order = ""
    # 「客户已存在」页的「返回改成别的名字」= 带着原名回到这一页并把新增面板展开，
    # 名称预填在框里让用户就地改（D-P1 的第二个出口）。
    create_open = request.args.get("create") == "1"
    create_form = {"name": request.args.get("name", "").strip()} if create_open else None
    with get_db() as conn:
        customers, suggestions, truncated, todo_count, stale_count = _customer_list_context(conn, q, quality, sort, order)
    return _render_customer_list(
        customers, suggestions, truncated, todo_count, stale_count,
        quality=quality, sort=sort, order=order, q=q,
        create_open=create_open, create_form=create_form,
    )

@customers_bp.get("/api/suggestions")
def customer_suggestions():
    q = request.args.get("q", "").strip()
    with get_db() as conn:
        rows = conn.execute(
            f"SELECT DISTINCT name FROM customers WHERE deleted_at IS NULL AND {name_match_clause()} ORDER BY name LIMIT 20",
            (*name_match_params(q),),
        ).fetchall()
    return jsonify([row["name"] for row in rows])


@customers_bp.post("/create")
def create_customer_view():
    """新增客户：空名/超长（400）与重名（409）都回到人话页面，不再整页 500。

    D-P1/B-B4 实测：重名此前是 `sqlite3.IntegrityError` → 通用「服务器内部错误」，
    而同期商品重名能正常提示 —— 同一件事两套反馈。这里按「是不是业务冲突」分开：
    - `CustomerNameConflict` → 409，页面写清「已存在，当前余额 ¥X」并给两个出口；
    - 其他 `ValueError`（空名、超长）→ 400，回到列表页把新增面板展开、
      把用户已填的内容原样填回去（不清空）。
    """
    form = {
        "name": (request.form.get("name") or "").strip(),
        "phone": request.form.get("phone", ""),
        "address": request.form.get("address", ""),
        "opening_balance": request.form.get("opening_balance", "0"),
    }
    # 期初金额不是数字：维持原有「全篇最好的一条错误提示」形态（error_response 带例子），
    # 不并进名称校验那条路 —— 那是「填错了什么」而不是「名字不能用」。
    try:
        opening_balance_cents = _requested_opening_balance_cents()
    except ValueError as exc:
        return error_response(str(exc), title="客户未保存", back_url=url_for("customers.list_customers"))
    try:
        create_customer(form["name"], form["phone"], form["address"], opening_balance_cents)
    except CustomerNameConflict as conflict:
        return render_template(
            "customers/create_conflict.html",
            conflict=conflict,
            retry_url=url_for("customers.list_customers", create=1, name=conflict.name),
            **_backup_hint(),
        ), 409
    except ValueError as exc:
        with get_db() as conn:
            customers, suggestions, truncated, todo_count, stale_count = _customer_list_context(conn)
        return _render_customer_list(
            customers, suggestions, truncated, todo_count, stale_count,
            status_code=400,
            create_error=str(exc),
            create_form=form,
            create_open=True,
        )
    return redirect(url_for("customers.list_customers"))


# ---------------------------------------------------------------------------
# 客户详情（只读）—— `.alma/ux-review` B14/C11：客户列表点名字此前点不动，
# 想知道「他拿过什么货、欠多少」只能去单据管理按客户名筛。
# 只读页：不提供编辑/作废/删除入口，动作全部指向别的页面。
# ---------------------------------------------------------------------------

CUSTOMER_DETAIL_DOCUMENT_LIMIT = 5     # 「最近 5 张单据」
CUSTOMER_DETAIL_PRICE_LIMIT = 20       # 专属价最多列 20 条，超出只报总数
CUSTOMER_DETAIL_RECON_LIMIT = 3        # 2026-12-08「最近 3 次对账」（需求写死 3 次）

# 四类单据的标签口径与 `routes/orders.py:list_orders()` 一致（同一个中文词，不另造一套）。
DOCUMENT_TYPE_LABELS = {"sale": "销售单", "return": "退货单", "purchase": "拿货单", "purchase_return": "退拿货单"}
DOCUMENT_STATUS_LABELS = {"draft": "草稿", "saved": "正式保存", "printed": "已打印", "void": "已作废"}


def _document_detail_url(order_type: str, document_id: int) -> str:
    """单据的只读详情页地址（四类分属两张表、两个蓝图，写死路径迟早会漂）。"""
    if order_type == "purchase":
        return url_for("purchases.purchase_detail", purchase_id=document_id)
    if order_type == "purchase_return":
        return url_for("purchases.return_detail", return_id=document_id)
    return url_for("orders.view_order", order_id=document_id)


def _customer_recent_documents(conn, customer_id: int, limit: int = CUSTOMER_DETAIL_DOCUMENT_LIMIT) -> list[dict]:
    """这个客户最近 N 张单据（销售/退货 + 拿货 + 退拿货，按业务日期倒序）。

    表集合与 `_customer_document_count_map()` 同源（那页报「累计单据数」用的就是它），
    所以「累计 3 张」与这里列出来的行不会各说各话。
    排序只按 `business_date DESC, id DESC`，不掺类型名 —— 同一天里退货单不该被顶到
    最新一张销售单前面（与桌面端单据列表、手机端同一约定）。
    """
    rows = conn.execute(
        """
        SELECT id, order_no, order_date AS business_date, order_type, total_amount_cents, status
          FROM orders
         WHERE customer_id=? AND deleted_at IS NULL
        UNION ALL
        SELECT id, order_no, business_date, 'purchase' AS order_type, total_amount_cents, status
          FROM purchase_orders
         WHERE customer_id=? AND deleted_at IS NULL
        UNION ALL
        SELECT id, order_no, business_date, 'purchase_return' AS order_type, total_amount_cents, status
          FROM purchase_return_orders
         WHERE customer_id=? AND deleted_at IS NULL
         ORDER BY business_date DESC, id DESC
         LIMIT ?
        """,
        (int(customer_id), int(customer_id), int(customer_id), max(int(limit), 1)),
    ).fetchall()
    return [
        {
            "id": int(row["id"]),
            "order_no": row["order_no"],
            "business_date": row["business_date"],
            "order_type": row["order_type"],
            "type_label": DOCUMENT_TYPE_LABELS.get(row["order_type"], row["order_type"]),
            "status": row["status"],
            "status_label": DOCUMENT_STATUS_LABELS.get(row["status"], row["status"]),
            "status_is_void": row["status"] == "void",
            # 单据金额在库里恒为正值，方向由类型表达（退货单/退拿货单 = 减欠款）。
            "amount_cents": int(row["total_amount_cents"] or 0),
            "detail_url": _document_detail_url(row["order_type"], int(row["id"])),
        }
        for row in rows
    ]


def _customer_price_count(conn, customer_id: int) -> int:
    """这个客户一共有多少条专属价（页面只列前 N 条，总数要如实报）。

    条件与 `readonly_queries.customer_price_list()` 同源：客户价表 + **未删除**的商品
    （商品进回收站后，这条专属价也就不该再露出来）。
    """
    return int(conn.execute(
        "SELECT COUNT(*) AS c FROM customer_prices cp"
        " JOIN products p ON p.id = cp.product_id AND p.deleted_at IS NULL"
        " WHERE cp.customer_id = ?",
        (int(customer_id),),
    ).fetchone()["c"])


@customers_bp.get("/<int:customer_id>")
def customer_detail(customer_id: int):
    """客户只读详情页：档案 + 三个数字 + 最近 5 张单据 + 专属价。

    余额与流水**不在这里另算一套加减法**：`get_customer_account_ledger()` 就是
    账款页 `#currentBalance` 的实现，两边同源，同一个客户不会出现两个数。
    """
    with get_db() as conn:
        customer = conn.execute(
            "SELECT * FROM customers WHERE id=? AND deleted_at IS NULL", (customer_id,)
        ).fetchone()
        if customer is None:
            return _customer_not_found()
        ledger = get_customer_account_ledger(customer_id, conn=conn)
        document_count = _customer_document_count_map(conn, [customer_id]).get(int(customer_id), 0)
        documents = _customer_recent_documents(conn, customer_id)
        price_total = _customer_price_count(conn, customer_id)
    # 2026-12-08「最近 3 次对账」：只列已出单（草稿不算一次「对过账」）。
    recent_reconciliations = customer_recent_reconciliations(customer_id, limit=CUSTOMER_DETAIL_RECON_LIMIT)
    # 专属价复用手机端同一个查询（商品名/单价/学习时间口径一致），只取前 N 条。
    price_list = readonly_queries.customer_price_list(customer_id, limit=CUSTOMER_DETAIL_PRICE_LIMIT) or {"prices": []}
    return render_template(
        "customers/detail.html",
        customer=customer,
        current_balance_cents=ledger["current_balance_cents"],
        opening_balance_cents=ledger["opening_balance_cents"],
        document_count=document_count,
        documents=documents,
        prices=price_list["prices"],
        price_total=price_total,
        price_limit=CUSTOMER_DETAIL_PRICE_LIMIT,
        document_limit=CUSTOMER_DETAIL_DOCUMENT_LIMIT,
        recent_reconciliations=recent_reconciliations,
        recon_limit=CUSTOMER_DETAIL_RECON_LIMIT,
        cents_to_yuan=cents_to_yuan,
    )


def _render_customer_edit(customer_id: int, *, error: str = "", status_code: int = 200, form: dict | None = None):
    with get_db() as conn:
        customer = conn.execute("SELECT * FROM customers WHERE id=? AND deleted_at IS NULL", (customer_id,)).fetchone()
    if customer is None:
        return _customer_not_found()
    return render_template(
        "customers/edit.html",
        customer=customer,
        form=form,
        error=error,
        cents_to_yuan=cents_to_yuan,
        name_max_length=CUSTOMER_NAME_MAX_LENGTH,
        **_backup_hint(),
    ), status_code


@customers_bp.get("/<int:customer_id>/edit")
def edit_customer(customer_id: int):
    return _render_customer_edit(customer_id)


@customers_bp.post("/<int:customer_id>/edit")
def update_customer(customer_id: int):
    """改客户档案：名称同样走规范化 + 同名检查（别在改名的入口留一个 500 后门）。"""
    form = {
        "name": (request.form.get("name") or "").strip(),
        "phone": request.form.get("phone", ""),
        "address": request.form.get("address", ""),
        "opening_balance": request.form.get("opening_balance", "0"),
    }
    try:
        opening_balance_cents = _requested_opening_balance_cents()
    except ValueError as exc:
        return error_response(str(exc), title="客户未保存",
                              back_url=url_for("customers.edit_customer", customer_id=customer_id))
    try:
        name = normalize_customer_name(form["name"])
    except ValueError as exc:
        return _render_customer_edit(customer_id, error=str(exc), status_code=400, form=form)
    with get_db() as conn:
        existing = conn.execute("SELECT 1 FROM customers WHERE id=? AND deleted_at IS NULL", (customer_id,)).fetchone()
        if existing is None:
            return _customer_not_found()
        conflict = customer_name_conflict(conn, name, exclude_customer_id=customer_id)
        if conflict is not None:
            return _render_customer_edit(customer_id, error=conflict.message, status_code=409, form=form)
        initials, full = build_pinyin_fields(name)
        conn.execute("UPDATE customers SET name=?, phone=?, address=?, opening_balance_cents=?, pinyin_initials=?, pinyin_full=?, updated_at=CURRENT_TIMESTAMP WHERE id=?", (name, form["phone"], form["address"], opening_balance_cents, initials, full, customer_id))
    return redirect(url_for("customers.list_customers"))

@customers_bp.post("/bulk_delete")
def bulk_delete_customers():
    ids = [int(x) for x in request.form.getlist("ids")]
    with get_db() as conn:
        conn.executemany("UPDATE customers SET deleted_at=CURRENT_TIMESTAMP, delete_reason='批量删除' WHERE id=?", [(i,) for i in ids])
    return redirect(url_for("customers.list_customers"))


@customers_bp.post("/<int:customer_id>/delete")
def delete_customer(customer_id: int):
    with get_db() as conn:
        conn.execute("UPDATE customers SET deleted_at=CURRENT_TIMESTAMP, delete_reason='用户删除' WHERE id=?", (customer_id,))
    if request.headers.get("X-Requested-With") or "fetch" in request.headers.get("Sec-Fetch-Mode", ""):
        return Response(status=204)
    return redirect(url_for("customers.list_customers"))
