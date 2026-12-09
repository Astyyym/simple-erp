from __future__ import annotations

import hashlib
import json
import re
from datetime import date, datetime, timedelta
from decimal import Decimal
from typing import Any

from erp.db import get_db
from erp.utils.audit import log_action
from erp.utils.errors import RecordNotFound


def _parse_date(value: str, label: str) -> str:
    text = (value or "").strip()
    if not text:
        return ""
    try:
        return date.fromisoformat(text).isoformat()
    except ValueError:
        raise ValueError(f"{label}格式无效") from None


def _scope_rows(conn, customer_id: int, start_date: str, end_date: str, order_type_filter: str):
    conditions = [
        "o.customer_id=?",
        "o.deleted_at IS NULL",
        "o.status IN ('saved','printed')",
    ]
    params: list[Any] = [int(customer_id)]
    if start_date:
        conditions.append("o.order_date >= ?")
        params.append(start_date)
    if end_date:
        conditions.append("o.order_date <= ?")
        params.append(end_date)
    if order_type_filter != "all":
        conditions.append("o.order_type=?")
        params.append(order_type_filter)
    return conn.execute(
        f"""
        SELECT o.id, o.order_no, o.order_date, o.order_type, o.status,
               o.version, o.total_amount_cents, o.updated_at
        FROM orders o
        WHERE {' AND '.join(conditions)}
        ORDER BY o.order_date ASC, o.id ASC
        """,
        params,
    ).fetchall()


def _fingerprint(rows) -> str:
    payload = [
        [
            int(row["id"]), row["order_no"], row["order_date"], row["order_type"],
            row["status"], int(row["version"] or 0), int(row["total_amount_cents"]), row["updated_at"],
        ]
        for row in rows
    ]
    encoded = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


def _scope_ids(rows) -> list[int]:
    return [int(row["id"]) for row in rows]


def _load_snapshot_row(conn, snapshot_id: int):
    row = conn.execute("SELECT * FROM reconciliation_snapshots WHERE id=?", (int(snapshot_id),)).fetchone()
    if row is None:
        # A7：快照不存在/失效属于「资源不存在」，应呈现 404 而非 400。
        # RecordNotFound 是 ValueError 子类，既有 except ValueError 调用方行为不变。
        raise RecordNotFound("对账查询不存在或已失效")
    return row


TYPE_LABELS = {
    "sale": "销售", "customer_return": "客户退货",
    "purchase": "拿货", "purchase_return": "退拿货",
}
DIRECTIONS = {
    "sale": "卖给对方（+）", "customer_return": "收回商品（−）",
    "purchase": "从对方买入（−）", "purchase_return": "退给对方（+）",
}
_CHANGED = "查询结果已变化，请重新查询后打印"


def _documents(conn, customer_id, start_date, end_date, type_filter, scope_version):
    """Private evidence and explicit public projection, in stable source/line order."""
    sources = [
        ("order", "orders", "order_items", "order_id", "order_date", "o.version", "o.notes", "o.source_order_id"),
    ]
    if scope_version == 2:
        sources += [
            ("purchase", "purchase_orders", "purchase_order_items", "purchase_order_id", "business_date", "0", "o.source_notes", "NULL"),
            ("purchase_return", "purchase_return_orders", "purchase_return_items", "purchase_return_id", "business_date", "o.version", "o.notes", "o.source_order_id"),
        ]
    documents = []
    for namespace, table, items_table, owner, date_col, version_col, notes_col, source_col in sources:
        conditions = ["o.customer_id=?", "o.deleted_at IS NULL", "o.status IN ('saved','printed')" if namespace == "order" else "o.status='saved'"]
        params = [customer_id]
        for value, operator in ((start_date, ">="), (end_date, "<=")):
            if value:
                conditions.append(f"o.{date_col} {operator} ?")
                params.append(value)
        type_col = "o.order_type" if namespace == "order" else f"'{namespace}'"
        heads = conn.execute(f"""SELECT o.id, o.customer_id, o.order_no, o.{date_col} AS order_date,
            {type_col} AS order_type, o.status, {version_col} AS version, o.updated_at,
            o.total_amount_cents, {notes_col} AS notes, {source_col} AS source_order_id
            FROM {table} o WHERE {' AND '.join(conditions)} ORDER BY o.{date_col}, o.id""", params).fetchall()
        for head in heads:
            kind = "customer_return" if head["order_type"] == "return" else head["order_type"]
            if type_filter != "all" and kind != ("customer_return" if type_filter == "return" else type_filter):
                continue
            key = int(head["id"]) if scope_version == 1 else f"{namespace}:{head['id']}"
            quantity = "quantity" if namespace == "order" else "quantity_3dp"
            price = "unit_cost_cents" if namespace == "purchase" else "unit_price_cents"
            source_item = "NULL" if namespace == "purchase" else "source_item_id"
            lines = conn.execute(f"""SELECT id, product_id, {source_item} AS source_item_id,
                product_name, unit, {quantity} AS quantity, {price} AS unit_price_cents,
                subtotal_cents FROM {items_table} WHERE {owner}=? ORDER BY id""", (head["id"],)).fetchall()
            sign = -1 if kind in {"customer_return", "purchase"} else 1
            public_items = []
            for line in lines:
                qty = line["quantity"] if namespace == "order" else format(Decimal(line["quantity"]) / 1000, 'f')
                public_items.append({"product_name": line["product_name"],
                    "unit": line["unit"], "quantity": qty,
                    "unit_price_cents": int(line["unit_price_cents"]), "subtotal_cents": sign * int(line["subtotal_cents"])})
            # orders already store signed amounts; never reverse customer returns twice.
            total = int(head["total_amount_cents"]) * (-1 if namespace == "purchase" else 1)
            public_head = {"id": key, "order_no": head["order_no"], "order_date": head["order_date"],
                "order_type": kind, "type_label": TYPE_LABELS[kind], "direction": DIRECTIONS[kind],
                "total_amount_cents": total, "notes": head["notes"] or "" if namespace == "order" else ""}
            documents.append({"key": key, "order": public_head, "items": public_items,
                "evidence": {"head": dict(head), "items": [dict(line) for line in lines]},
                "source_rank": {"order": 0, "purchase": 1, "purchase_return": 2}[namespace], "source_id": head["id"]})
    documents.sort(key=lambda doc: (doc["order"]["order_date"], doc["source_rank"], doc["source_id"]))
    return documents


def _v2_hash(documents):
    encoded = json.dumps([[doc["key"], doc["evidence"]] for doc in documents], ensure_ascii=False, separators=(",", ":"), sort_keys=True)
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


def _scope_documents(conn, snapshot) -> tuple[list, bool]:
    """现算的快照候选单据 + 「与建快照时相比是否已变化」。

    2026-12-08：拆出 `changed` 这一步是为了**已出单**的快照 —— 纸已经发出去了，
    之后有单据被改过不能让整页/整张纸直接报错（那样连冻结值都看不到，也没法重打）。
    草稿（未出单）仍然严格校验：查询结果一变就必须重新查询。
    """
    version = int(snapshot["scope_version"])
    documents = _documents(conn, snapshot["customer_id"], snapshot["start_date"], snapshot["end_date"], snapshot["order_type_filter"], version)
    keys = [doc["key"] for doc in documents]
    if version == 1:
        # The original orders-only candidate hash is an immutable legacy contract.
        rows = _scope_rows(conn, snapshot["customer_id"], snapshot["start_date"], snapshot["end_date"], snapshot["order_type_filter"])
        fingerprint = _fingerprint(rows)
    else:
        fingerprint = _v2_hash(documents)
    changed = keys != json.loads(snapshot["scope_json"]) or fingerprint != snapshot["scope_hash"]
    return documents, changed


def _read_scope(conn, snapshot):
    documents, changed = _scope_documents(conn, snapshot)
    keys = [doc["key"] for doc in documents]
    if changed:
        raise ValueError(_CHANGED)
    selected = json.loads(snapshot["selected_json"])
    if not set(selected).issubset(set(keys)):
        raise ValueError("只能选择当前客户的单据")
    return documents


def _read_scope_tolerant(conn, snapshot) -> tuple[list, bool]:
    """已出单快照的读取：**不因「查询结果已变化」拒绝**，同时把「变了」这个事实交回调用方。

    已出单的纸，冻结值才是那张纸的真相；区间里的单据被改/作废是常态（改单、作废、
    补录），不是错误。页面据此并排显示「按当前重算」，重打仍然印冻结值。
    """
    documents, changed = _scope_documents(conn, snapshot)
    return documents, changed


def create_reconciliation_snapshot(customer_id: int, start_date: str = "", end_date: str = "", order_type_filter: str = "all", *, scope_version: int = 2) -> int:
    start_date = _parse_date(start_date, "开始日期")
    end_date = _parse_date(end_date, "结束日期")
    if start_date and end_date and start_date > end_date:
        raise ValueError("开始日期不能晚于结束日期")
    allowed = {"all", "sale", "return"} if scope_version == 1 else {"all", "sale", "return", "customer_return", "purchase", "purchase_return"}
    if scope_version not in (1, 2) or order_type_filter not in allowed:
        raise ValueError("对账单据类型不合法")
    if scope_version == 2 and order_type_filter == "return":
        order_type_filter = "customer_return"
    with get_db() as conn:
        conn.execute("BEGIN IMMEDIATE")
        if conn.execute("SELECT id FROM customers WHERE id=? AND deleted_at IS NULL", (int(customer_id),)).fetchone() is None:
            raise ValueError("客户不存在")
        documents = _documents(conn, int(customer_id), start_date, end_date, order_type_filter, scope_version)
        keys = [doc["key"] for doc in documents]
        fingerprint = _v2_hash(documents) if scope_version == 2 else _fingerprint(_scope_rows(conn, int(customer_id), start_date, end_date, order_type_filter))
        # C2（2026-12-07）：同 customer + 区间 + 类型范围 反复查询不再堆快照行。
        # 复用「最近一条」同条件快照需要同时满足两件事：
        #   1. `scope_json` 归一化后相等（解析成列表再比，不依赖 JSON 里的空格/顺序写法）；
        #   2. `scope_hash` 与本次现算的指纹相等 —— 只比 key 列表不够：单据金额/版本/备注
        #      变了但单据集合没变时，复用旧快照会让「打印」立刻报「查询结果已变化」，
        #      而用户什么都没改。指纹不同 = 条件实际变了，必须新建。
        # 复用即代表用户重新查询：选择集合按页面既有说法（「查询后将重置为全结果选择」）
        # 归位成全选，旧快照里取消过的勾选不带到这次查询。
        reusable = conn.execute(
            """SELECT id, scope_json, selected_json, scope_hash FROM reconciliation_snapshots
               WHERE customer_id=? AND start_date=? AND end_date=? AND order_type_filter=? AND scope_version=?
               ORDER BY id DESC LIMIT 1""",
            (int(customer_id), start_date, end_date, order_type_filter, scope_version),
        ).fetchone()
        if reusable is not None and _scope_bytes(reusable["scope_json"]) == keys and reusable["scope_hash"] == fingerprint:
            if _scope_bytes(reusable["selected_json"]) != keys:
                conn.execute("UPDATE reconciliation_snapshots SET selected_json=?, updated_at=CURRENT_TIMESTAMP WHERE id=?",
                             (json.dumps(keys), int(reusable["id"])))
            return int(reusable["id"])
        cursor = conn.execute("""INSERT INTO reconciliation_snapshots
            (customer_id, start_date, end_date, order_type_filter, scope_json, selected_json, scope_hash, scope_version)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)""", (int(customer_id), start_date, end_date, order_type_filter,
            json.dumps(keys), json.dumps(keys), fingerprint, scope_version))
        return int(cursor.lastrowid)


def _scope_bytes(value) -> list:
    """把快照里存的 scope_json/selected_json 归一化成可比较的列表（坏数据当作不相等）。"""
    try:
        parsed = json.loads(value)
    except (TypeError, ValueError):
        return []
    return parsed if isinstance(parsed, list) else []


def validate_reconciliation_snapshot(snapshot_id: int) -> str | None:
    with get_db() as conn:
        conn.execute("BEGIN")
        snapshot = _load_snapshot_row(conn, snapshot_id)
        try:
            _read_scope(conn, snapshot)
        except ValueError as exc:
            return str(exc)
    return None


def _selection_key(value, version):
    if version == 1:
        if type(value) is int and value > 0:
            return value
        if isinstance(value, str) and re.fullmatch(r'[1-9][0-9]*', value):
            return int(value)
    elif isinstance(value, str) and re.fullmatch(r'(order|purchase|purchase_return):[1-9][0-9]*', value):
        return value
    raise ValueError("单据来源键不合法；只能选择当前客户的单据")


def _refuse_selection_change_for_issued(snapshot) -> None:
    """已出单的单不许改勾选（页面已禁用，服务端同样要拦）：要改先「撤销出单」。"""
    if _issue_fields(snapshot)["is_issued"]:
        raise ValueError("已出单的对账单不能改勾选；要改请先「撤销出单」。")


def update_reconciliation_selection(snapshot_id: int, *, mode: str, selected_ids: list | None = None, excluded_ids: list | None = None) -> None:
    with get_db() as conn:
        conn.execute("BEGIN IMMEDIATE")
        snapshot = _load_snapshot_row(conn, snapshot_id)
        _refuse_selection_change_for_issued(snapshot)
        scope = json.loads(snapshot["scope_json"])
        selected_keys = {_selection_key(value, snapshot["scope_version"]) for value in (selected_ids or [])}
        excluded_keys = {_selection_key(value, snapshot["scope_version"]) for value in (excluded_ids or [])}
        if not (selected_keys | excluded_keys).issubset(set(scope)):
            raise ValueError("只能选择当前客户的单据")
        if mode not in {"all", "explicit"}:
            raise ValueError("选择模式不合法")
        _read_scope(conn, snapshot)
        keys = selected_keys if mode == "explicit" else excluded_keys
        selected = [key for key in scope if (key in keys if mode == "explicit" else key not in keys)]
        conn.execute("UPDATE reconciliation_snapshots SET selected_json=?, updated_at=CURRENT_TIMESTAMP WHERE id=?", (json.dumps(selected), snapshot_id))


def toggle_reconciliation_selection(snapshot_id: int, order_id: int | str, selected: bool) -> None:
    with get_db() as conn:
        conn.execute("BEGIN IMMEDIATE")
        snapshot = _load_snapshot_row(conn, snapshot_id)
        _refuse_selection_change_for_issued(snapshot)
        _read_scope(conn, snapshot)
        scope = json.loads(snapshot["scope_json"])
        key = _selection_key(order_id, snapshot["scope_version"])
        if key not in scope:
            raise ValueError("只能选择当前客户的单据")
        selected_ids = set(json.loads(snapshot["selected_json"]))
        if selected:
            selected_ids.add(key)
        else:
            selected_ids.discard(key)
        ordered = [value for value in scope if value in selected_ids]
        conn.execute("UPDATE reconciliation_snapshots SET selected_json=?, updated_at=CURRENT_TIMESTAMP WHERE id=?", (json.dumps(ordered), snapshot_id))


def _public_snapshot(conn, snapshot, documents):
    keys = json.loads(snapshot["scope_json"])
    selected = set(json.loads(snapshot["selected_json"]))
    selected_documents = [doc for doc in documents if doc["key"] in selected]
    totals = {kind: 0 for kind in TYPE_LABELS}
    for doc in selected_documents:
        totals[doc["order"]["order_type"]] += doc["order"]["total_amount_cents"]
    customer = conn.execute("SELECT id, name, phone, address FROM customers WHERE id=?", (snapshot["customer_id"],)).fetchone()
    params = []
    conditions = ["customer_id IS NULL", "deleted_at IS NULL", "status='saved'"]
    for value, operator in ((snapshot["start_date"], ">="), (snapshot["end_date"], "<=")):
        if value:
            conditions.append(f"business_date {operator} ?")
            params.append(value)
    unbound_count = conn.execute(f"SELECT COUNT(*) FROM purchase_orders WHERE {' AND '.join(conditions)}", params).fetchone()[0] if snapshot["scope_version"] == 2 else 0
    return {"id": snapshot["id"], "scope_version": snapshot["scope_version"],
        "customer": dict(customer) if customer else {"id": snapshot["customer_id"], "name": "", "phone": "", "address": ""},
        "customer_id": snapshot["customer_id"], "start_date": snapshot["start_date"], "end_date": snapshot["end_date"],
        "order_type_filter": snapshot["order_type_filter"], "scope_ids": keys,
        "selected_ids": [doc["key"] for doc in selected_documents], "selected_count": len(selected_documents),
        "scope_count": len(keys), "selected_total_cents": sum(totals.values()), "type_totals_cents": totals,
        "unbound_purchase_count": unbound_count, "rows": [doc["order"] for doc in documents],
        # 2026-12-08 台账：出单状态与冻结值（草稿时全部为空 / False）。
        "issue": _issue_fields(snapshot)}


def _documents_for_snapshot(conn, snapshot) -> tuple[list, bool]:
    """草稿 → 严格校验（变了就报错）；已出单 → 宽容读取并回报「变了没有」。"""
    if _issue_fields(snapshot)["is_issued"]:
        return _read_scope_tolerant(conn, snapshot)
    return _read_scope(conn, snapshot), False


def get_reconciliation_snapshot(snapshot_id: int) -> dict[str, Any]:
    with get_db() as conn:
        conn.execute("BEGIN")
        snapshot = _load_snapshot_row(conn, snapshot_id)
        documents, changed = _documents_for_snapshot(conn, snapshot)
        public = _public_snapshot(conn, snapshot, documents)
        # 已出单且区间内单据被改过：页面据此并排显示「按当前重算」与差额。
        public["scope_changed"] = bool(changed)
        return public


def _funds_section(customer_id: int, start_date: str, end_date: str, snapshot=None) -> dict[str, Any]:
    """资金与余额段：复用账款管理页同一 ledger 口径，不新造数学。

    2026-10-14 用户决策：打印账款流水 PDF 的独有内容（收款/调整/余额三卡）
    并入往来对账单。资金行**不参与快照指纹**——快照只钉业务单据选择，
    资金按打印时点实时计算。
    2026-10-15 用户决策：纸面只留「资金流水合计」一行（= 收款 + 调整），逐笔资金
    明细与四格余额卡片不再打印；本函数仍返回完整投影（含 rows 与余额），
    供后续调整打印口径时复用，不重新造数。
    """
    from erp.services.accounting import get_customer_account_ledger

    ledger = get_customer_account_ledger(customer_id, start_date, end_date)
    rows = [
        {
            "date": entry["date"],
            "type": entry["type"],
            "reference": entry["reference"] or "",
            "description": entry["description"] or "",
            "amount_cents": int(entry["amount_cents"]),
            "balance_delta_cents": int(entry["balance_delta_cents"]),
            "_sort": (entry["date"], entry["sort_at"] or "", entry["source"], entry["source_id"]),
        }
        for entry in ledger["entries"]
        if entry["source"] in {"payment", "adjustment"} and entry["status"] == "active"
    ]
    rows.sort(key=lambda row: row["_sort"])
    for row in rows:
        del row["_sort"]
    period = ledger["period"]
    issue = _issue_fields(snapshot) if snapshot is not None else None
    # 已出单：纸面三行必须是**出单时点冻结**的数（出单后改单，重打不能变数）。
    # 冻结值本身就是出单那一刻同一个 ledger 的 period 三数，不是第二套加减法。
    frozen = bool(issue and issue["is_issued"] and issue["end_balance_cents"] is not None)
    return {
        "rows": rows,
        "opening_balance_cents": int(ledger["opening_balance_cents"]),
        "start_balance_cents": int(issue["start_balance_cents"] if frozen else period["start_balance_cents"]),
        "net_change_cents": int(issue["net_change_cents"] if frozen else period["net_change_cents"]),
        "end_balance_cents": int(issue["end_balance_cents"] if frozen else period["end_balance_cents"]),
        "frozen": frozen,
        # 按当前数据重算的两个数（只在已出单时与上面不同，页面据此提示差额）。
        "current_start_balance_cents": int(period["start_balance_cents"]),
        "current_net_change_cents": int(period["net_change_cents"]),
        "current_end_balance_cents": int(period["end_balance_cents"]),
        "payment_cents": int(period["payments_cents"]),
        "adjustments_cents": int(period["adjustments_cents"]),
        # 本期「单据」合计（销售 + 退货 + 拿货 + 退拿货），页面中间卡副行要用；
        # 与 payment_cents 同源同符号（收款为负），两者相加就是 net_change_cents。
        "document_cents": int(
            period["sales_cents"] + period["returns_cents"]
            + period["purchases_cents"] + period["purchase_returns_cents"]
        ),
        # 纸面「期初应收（至 YYYY-MM-DD）」要印的是**区间首日的前一天**：
        # 起始欠款的口径正是「首日之前已生效流水」，写「至 2026-05-31」与账本一致，
        # 写「至 2026-06-01」会把首日发生额算重（B1 的错法）。
        "start_label_date": (date.fromisoformat(start_date) - timedelta(days=1)).isoformat() if start_date else "",
        # 页眉「对账日期」= 打印当天，不是区间截止日。
        "print_date": date.today().isoformat(),
        # 全历史当前余额（= 账款页 #currentBalance）。只在「区间截止日之后还有账」
        # 时用于纸面补一句对照：纸上的「本期末应收」是**区间那天**的欠款，
        # 屏幕上的 #currentBalance 是今天的；两者不同必须说清，否则客户拿纸
        # 跟屏幕一比就以为账错了。
        "current_balance_cents": int(ledger["current_balance_cents"]),
    }


def get_reconciliation_print_context(snapshot_id: int) -> dict[str, Any]:
    """Validate ALL candidates and project selected documents in ONE read transaction."""
    with get_db() as conn:
        conn.execute("BEGIN")
        snapshot = _load_snapshot_row(conn, snapshot_id)
        documents, scope_changed = _documents_for_snapshot(conn, snapshot)
        public = _public_snapshot(conn, snapshot, documents)
        if not public["selected_count"]:
            raise ValueError("未选择任何单据，不能打印对账单")
        selected = set(public["selected_ids"])
        # Do not forward private scope keys, fingerprints, or database rows to print.
        print_snapshot = {key: public[key] for key in ("customer", "start_date", "end_date", "selected_count", "scope_count", "selected_total_cents", "type_totals_cents")}
        print_snapshot["customer"] = {key: public["customer"][key] for key in ("name", "phone", "address")}
        print_snapshot["funds"] = _funds_section(snapshot["customer_id"], snapshot["start_date"], snapshot["end_date"], snapshot)
        # 已出单且区间内单据被改过：纸面明细是当前的，汇总是出单时点冻结的。
        # 两者不同必须在纸上说一句（与屏幕的红条同一件事），否则客户拿纸对不上。
        print_snapshot["funds"]["scope_changed"] = bool(scope_changed)
        print_snapshot["issued_at"] = _issue_fields(snapshot)["issued_at"]
        return {"snapshot": print_snapshot, "documents": [{"order": {key: doc["order"][key] for key in ("order_no", "order_date", "order_type", "type_label", "direction", "total_amount_cents", "notes")}, "items": doc["items"]} for doc in documents if doc["key"] in selected]}


def get_reconciliation_orders(snapshot_id: int) -> list[dict[str, Any]]:
    """Compatibility public flattened business rows; prints use grouped documents."""
    context = get_reconciliation_print_context(snapshot_id)
    return [{**doc["order"], **item} for doc in context["documents"] for item in doc["items"]]


def get_reconciliation_order_detail(snapshot_id: int, order_id: int | str) -> dict[str, Any] | None:
    with get_db() as conn:
        conn.execute("BEGIN")
        snapshot = _load_snapshot_row(conn, snapshot_id)
        # The legacy numeric detail API is explicitly orders-only, never guessed.
        if type(order_id) is int and snapshot["scope_version"] == 2:
            order_id = f"order:{order_id}"
        key = _selection_key(order_id, snapshot["scope_version"])
        documents, _changed = _documents_for_snapshot(conn, snapshot)
        for doc in documents:
            if doc["key"] == key:
                return {"order": doc["order"], "items": doc["items"]}
        return None


# ── 对账台账（2026-12-08）─────────────────────────────────────────────────────
# 用户口述的真实流程（`开发短计划/2026-12-08_对账台账_需求与执行计划.md` §1）：
# 「对账周期不固定……付了钱下次只对后面的单，没付就得带着上次的欠款；现在全靠脑子记。」
# 所以这里只做一件事：把「上次对到哪天 + 那张纸上写了多少」记进库。
# 本段**不碰余额公式、不碰收款/单据任何写路径**，只在 reconciliation_snapshots 上写。
# 三数（期初 / 本期净变动 / 本期末应收）只有一个来源：get_customer_account_ledger().period。

# 出单状态由两个时间字段组合而成，不加新字段：
#   issued_at 为空              → 草稿（只是查询产物）
#   issued_at 有值、未确认       → 已出单
#   confirmed_at 有值            → 对方已确认
ISSUE_STATUS_LABELS = {"draft": "草稿", "issued": "已出单", "confirmed": "对方已确认"}
ISSUE_NOTE_MAX_LENGTH = 200
LEDGER_STATUSES = ("issued", "confirmed", "draft", "all")


def issue_status(issued_at: str | None, confirmed_at: str | None) -> str:
    if confirmed_at:
        return "confirmed"
    if issued_at:
        return "issued"
    return "draft"


def _issue_fields(row) -> dict[str, Any]:
    """台账字段的容错读取。

    老库在 `ensure_reconciliation_issue_columns()` 跑之前、以及测试里的合成快照，
    可能根本没有这几列 —— 一律按「从未出单」处理，不抛 KeyError。
    """
    keys = set(row.keys()) if hasattr(row, "keys") else set(row)

    def value(name: str, default: Any = None) -> Any:
        return row[name] if name in keys else default

    issued_at = value("issued_at") or ""
    confirmed_at = value("confirmed_at") or ""
    return {
        "issued_at": issued_at,
        "confirmed_at": confirmed_at,
        "start_balance_cents": value("issued_start_balance_cents"),
        "net_change_cents": value("issued_net_change_cents"),
        "end_balance_cents": value("issued_end_balance_cents"),
        "note": value("issue_note") or "",
        "status": issue_status(issued_at, confirmed_at),
        "is_issued": bool(issued_at),
    }


def _now_stamp() -> str:
    """出单/确认时间：**本地时间** `YYYY-MM-DD HH:MM:SS`。

    不用 `CURRENT_TIMESTAMP`（那是 UTC）：纸面上的「11-02 出单」会变成早上 8 点前的
    前一天，店主一看就对不上 —— 与账款流水里 adjustment 的 localtime 处理同一口径。
    """
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def _clean_note(note: str | None) -> str:
    return (note or "").strip()[:ISSUE_NOTE_MAX_LENGTH]


def post_issue_payments(customer_id: int, end_date: str, *, conn=None) -> int:
    """这张单截止日之后的有效收款合计（分，正数 = 之后又收到了多少钱）。

    口径固定为客户级：收款冲整个户头，不区分「这笔付的是哪张单」（按单核销必错，
    见需求文档「非目标」）。`end_date` 为空（全历史）时没有「之后」，返回 0 ——
    否则全历史的期末数已含全部收款，再统计一遍就是重复计算。
    """
    end_date = (end_date or "").strip()
    if not end_date:
        return 0
    sql = (
        "SELECT COALESCE(SUM(amount_cents), 0) AS v FROM payments"
        " WHERE customer_id=? AND status='active' AND payment_date > ?"
    )
    params = (int(customer_id), end_date)
    if conn is not None:
        return int(conn.execute(sql, params).fetchone()["v"] or 0)
    with get_db() as owned:
        return int(owned.execute(sql, params).fetchone()["v"] or 0)


def last_issued_for_customer(customer_id: int, *, exclude_snapshot_id: int | None = None, conn=None) -> dict[str, Any] | None:
    """该客户「上次对到哪天」—— 最近一张已出单快照。

    按 `end_date` 排而不是按出单时间：补打一张更早区间的单，不该把「对到哪天」倒退。
    `end_date` 为空的快照（全历史）没有可续的截止日，不参与。
    """
    conditions = ["customer_id=?", "issued_at IS NOT NULL", "TRIM(end_date) <> ''"]
    params: list[Any] = [int(customer_id)]
    if exclude_snapshot_id:
        conditions.append("id <> ?")
        params.append(int(exclude_snapshot_id))
    sql = (
        "SELECT * FROM reconciliation_snapshots WHERE " + " AND ".join(conditions)
        + " ORDER BY end_date DESC, issued_at DESC, id DESC LIMIT 1"
    )
    if conn is not None:
        row = conn.execute(sql, params).fetchone()
    else:
        with get_db() as owned:
            row = owned.execute(sql, params).fetchone()
    return dict(row) if row is not None else None


def default_reconciliation_range(customer_id: int, *, today: date | None = None, conn=None) -> tuple[str, str]:
    """下次对账的默认区间：**上次已出单 end_date + 1 → 上一自然月末**。

    - 上一自然月末 ≤ 上次截止日（上次已经对到月底或更晚）→ 结束日取今天；
    - 没有任何上次记录 → 返回空串（保持现状：空 = 全历史）；
    - 起点晚于终点（上次截止日就是今天或更晚）→ 收成单日，绝不给非法区间
      （`create_reconciliation_snapshot()` 会拒绝 start > end）。
    """
    last = last_issued_for_customer(customer_id, conn=conn)
    if not last:
        return "", ""
    try:
        last_end = date.fromisoformat(str(last["end_date"]).strip())
    except (TypeError, ValueError):
        return "", ""
    today = today or date.today()
    start = last_end + timedelta(days=1)
    end = today.replace(day=1) - timedelta(days=1)  # 上一自然月末（跨年同样成立）
    if end <= last_end:
        end = today
    if end < start:
        end = start
    return start.isoformat(), end.isoformat()


def _funds_summary(conn, snapshot) -> dict[str, Any]:
    """对账页三数卡的全部数据：冻结值 + 按当前数据重算 + 之后已收 + 当前余额。

    三数只有一个来源：`get_customer_account_ledger().period` 的
    `start_balance_cents` / `net_change_cents` / `end_balance_cents`。
    冻结值 = 出单那一刻的同一组数；重算值 = 这次调用的当下结果。这里不做任何加减。
    """
    from erp.services.accounting import get_customer_account_ledger

    issue = _issue_fields(snapshot)
    ledger = get_customer_account_ledger(
        int(snapshot["customer_id"]), snapshot["start_date"] or "", snapshot["end_date"] or "", conn=conn
    )
    period = ledger["period"]
    start_date = snapshot["start_date"] or ""
    frozen = bool(issue["is_issued"] and issue["end_balance_cents"] is not None)
    summary = {
        "issue": issue,
        "start_label_date": (date.fromisoformat(start_date) - timedelta(days=1)).isoformat() if start_date else "",
        # 中间卡副行「单据 +¥… · 收款 −¥…」：与 net 同一套 period 分量、同一套符号（收款为负）。
        "document_cents": int(
            period["sales_cents"] + period["returns_cents"]
            + period["purchases_cents"] + period["purchase_returns_cents"]
        ),
        "payment_cents": int(period["payments_cents"]),
        "adjustments_cents": int(period["adjustments_cents"]),
        "current_start_cents": int(period["start_balance_cents"]),
        "current_net_cents": int(period["net_change_cents"]),
        "current_end_cents": int(period["end_balance_cents"]),
        "current_balance_cents": int(ledger["current_balance_cents"]),
        "post_issue_payment_cents": post_issue_payments(
            int(snapshot["customer_id"]), snapshot["end_date"] or "", conn=conn
        ),
        "frozen": frozen,
    }
    if frozen:
        summary["start_cents"] = int(issue["start_balance_cents"])
        summary["net_cents"] = int(issue["net_change_cents"])
        summary["end_cents"] = int(issue["end_balance_cents"])
    else:
        summary["start_cents"] = summary["current_start_cents"]
        summary["net_cents"] = summary["current_net_cents"]
        summary["end_cents"] = summary["current_end_cents"]
    # 「按当前重算」与冻结值的差：只在已出单时给，页面据此显示红字与顶部红条。
    summary["diff_end_cents"] = summary["current_end_cents"] - summary["end_cents"] if frozen else 0
    summary["diff_net_cents"] = summary["current_net_cents"] - summary["net_cents"] if frozen else 0
    summary["changed"] = bool(frozen and (summary["diff_end_cents"] or summary["diff_net_cents"]))
    return summary


def snapshot_funds(snapshot_id: int) -> dict[str, Any]:
    """`_funds_summary()` 的公开入口（对账页 / 客户详情用）。"""
    with get_db() as conn:
        conn.execute("BEGIN")
        snapshot = _load_snapshot_row(conn, snapshot_id)
        return _funds_summary(conn, snapshot)


def get_snapshot_issue(snapshot_id: int) -> dict[str, Any]:
    """只读台账状态与区间（不校验 scope）：撤销出单后要把用户带回「按当前数据重查」。

    撤销之后这条快照又变回草稿，而草稿要求指纹一致才能打开 —— 直接把用户 redirect 到
    `snapshot_id=` 会在数据已经改过的场景下变成 400「查询结果已变化」。所以先取区间，
    再把人带回按区间重新查询的那一页。
    """
    with get_db() as conn:
        conn.execute("BEGIN")
        snapshot = _load_snapshot_row(conn, snapshot_id)
        return {
            "id": int(snapshot["id"]),
            "customer_id": int(snapshot["customer_id"]),
            "start_date": snapshot["start_date"],
            "end_date": snapshot["end_date"],
            "order_type_filter": snapshot["order_type_filter"],
            "issue": _issue_fields(snapshot),
        }


def issue_snapshot(snapshot_id: int, *, note: str = "") -> dict[str, Any]:
    """出单：冻结期初 / 本期净变动 / 本期末应收，并记下发单时间。

    冻结值一律取 `get_customer_account_ledger()` 的 period 三数（同一事务、同一条 SQL），
    **不另写一套加减法**。已出单的快照不能重复出单（先撤销）。
    """
    with get_db() as conn:
        conn.execute("BEGIN IMMEDIATE")
        snapshot = _load_snapshot_row(conn, snapshot_id)
        if _issue_fields(snapshot)["is_issued"]:
            raise ValueError("这张对账单已经出过单；要改数请先「撤销出单」。")
        _read_scope(conn, snapshot)  # 与打印同一道校验：查询之后单据被改过就不许出单
        if not json.loads(snapshot["selected_json"]):
            raise ValueError("未选择任何单据，不能出单")
        funds = _funds_summary(conn, snapshot)
        issued_at = _now_stamp()
        conn.execute(
            "UPDATE reconciliation_snapshots SET issued_at=?, confirmed_at=NULL,"
            " issued_start_balance_cents=?, issued_net_change_cents=?, issued_end_balance_cents=?,"
            " issue_note=?, updated_at=CURRENT_TIMESTAMP WHERE id=?",
            (
                issued_at,
                funds["current_start_cents"],
                funds["current_net_cents"],
                funds["current_end_cents"],
                _clean_note(note),
                int(snapshot_id),
            ),
        )
        log_action(
            "issue_reconciliation",
            "reconciliation_snapshot",
            int(snapshot_id),
            f"出单：{snapshot['start_date'] or '最早'} 至 {snapshot['end_date'] or '最新'}，"
            f"本期末应收 {funds['current_end_cents']} 分",
            conn=conn,
        )
        return {"issued_at": issued_at, "funds": funds}


def confirm_snapshot(snapshot_id: int, *, note: str = "") -> dict[str, Any]:
    """标记「对方已确认」：只写 confirmed_at，不记任何金额，也不改冻结值。"""
    with get_db() as conn:
        conn.execute("BEGIN IMMEDIATE")
        snapshot = _load_snapshot_row(conn, snapshot_id)
        issue = _issue_fields(snapshot)
        if not issue["is_issued"]:
            raise ValueError("这张对账单还没有出单，不能标记「对方已确认」。")
        if issue["confirmed_at"]:
            return {"confirmed_at": issue["confirmed_at"], "already": True}
        confirmed_at = _now_stamp()
        conn.execute(
            "UPDATE reconciliation_snapshots SET confirmed_at=?, issue_note=?, updated_at=CURRENT_TIMESTAMP WHERE id=?",
            (confirmed_at, _clean_note(note) or issue["note"], int(snapshot_id)),
        )
        log_action(
            "confirm_reconciliation",
            "reconciliation_snapshot",
            int(snapshot_id),
            f"对方已确认：{snapshot['start_date'] or '最早'} 至 {snapshot['end_date'] or '最新'}",
            conn=conn,
        )
        return {"confirmed_at": confirmed_at, "already": False}


def unissue_snapshot(snapshot_id: int, *, reason: str = "") -> None:
    """撤销出单：清空 issued_at / 冻结金额 / 确认时间，回到草稿（打错了重打）。

    **必须留审计**：撤销会把一张已经发出去的纸变回草稿，事后要能查出撤的是哪一张。
    """
    with get_db() as conn:
        conn.execute("BEGIN IMMEDIATE")
        snapshot = _load_snapshot_row(conn, snapshot_id)
        issue = _issue_fields(snapshot)
        if not issue["is_issued"]:
            raise ValueError("这张对账单还没有出单，无需撤销。")
        conn.execute(
            "UPDATE reconciliation_snapshots SET issued_at=NULL, confirmed_at=NULL,"
            " issued_start_balance_cents=NULL, issued_net_change_cents=NULL,"
            " issued_end_balance_cents=NULL, issue_note='', updated_at=CURRENT_TIMESTAMP WHERE id=?",
            (int(snapshot_id),),
        )
        detail = f"撤销出单：{snapshot['start_date'] or '最早'} 至 {snapshot['end_date'] or '最新'}"
        if issue["end_balance_cents"] is not None:
            detail += f"（原本期末应收 {issue['end_balance_cents']} 分）"
        reason = _clean_note(reason)
        if reason:
            detail += f"；原因：{reason}"
        log_action("unissue_reconciliation", "reconciliation_snapshot", int(snapshot_id), detail, conn=conn)


def short_range(start_date: str, end_date: str) -> tuple[str, str]:
    """台账「对账区间」列：`MM-DD → MM-DD`（跨年才带年份），完整值另外给 title。"""
    start_date = (start_date or "").strip()
    end_date = (end_date or "").strip()
    full = f"{start_date or '最早'} → {end_date or '最新'}"
    if not start_date or not end_date:
        return full, full
    cross_year = start_date[:4] != end_date[:4]
    short_start = start_date if cross_year else start_date[5:]
    short_end = end_date if cross_year else end_date[5:]
    return f"{short_start} → {short_end}", full


def list_issued_snapshots(
    customer_query: str = "",
    status: str = "all",
    start_date: str = "",
    end_date: str = "",
    *,
    limit: int = 50,
    offset: int = 0,
) -> dict[str, Any]:
    """台账列表：默认列**全部出过单的记录**（含已确认，查询产生的草稿不算）。

    2026-12-08 修正：默认值从「未确认的出单」改成「全部出单」。原来确认完一张，
    它就从默认列表里消失，用户会以为刚确认的单没了。现在状态语义：
      all       = 出过单（不论确认）
      issued    = 出过单但还没确认（chip 文案「待确认」）
      confirmed = 对方已确认
      draft     = 从没出过单（查询产物）

    排序 = 出单时间倒序（草稿没有出单时间，排最后）。
    「当前余额」用 `customer_balance_map()`（与逐客户 ledger 同源，由既有测试钉住），
    一次查完本页全部客户 —— 不在这里另写一套加减法。
    """
    from erp.services.accounting import customer_balance_map
    from erp.utils.pinyin import name_match_clause, name_match_params

    status = status if status in LEDGER_STATUSES else "all"
    conditions = ["c.deleted_at IS NULL"]
    params: list[Any] = []
    if status == "all":
        conditions.append("s.issued_at IS NOT NULL")
    elif status == "issued":
        conditions.append("s.issued_at IS NOT NULL AND s.confirmed_at IS NULL")
    elif status == "confirmed":
        conditions.append("s.confirmed_at IS NOT NULL")
    elif status == "draft":
        conditions.append("s.issued_at IS NULL")
    customer_query = (customer_query or "").strip()
    if customer_query:
        conditions.append(name_match_clause("c."))
        params.extend(name_match_params(customer_query))
    start_date = _parse_date(start_date, "出单日期起")
    end_date = _parse_date(end_date, "出单日期止")
    if start_date:
        conditions.append("substr(COALESCE(s.issued_at, s.created_at), 1, 10) >= ?")
        params.append(start_date)
    if end_date:
        conditions.append("substr(COALESCE(s.issued_at, s.created_at), 1, 10) <= ?")
        params.append(end_date)
    where = " WHERE " + " AND ".join(conditions)
    limit = max(int(limit), 1)
    offset = max(int(offset), 0)
    with get_db() as conn:
        total = int(conn.execute(
            "SELECT COUNT(*) AS c FROM reconciliation_snapshots s JOIN customers c ON c.id=s.customer_id" + where,
            params,
        ).fetchone()["c"] or 0)
        rows = conn.execute(
            """SELECT s.id, s.customer_id, s.start_date, s.end_date, s.issued_at, s.confirmed_at,
                      s.issued_start_balance_cents, s.issued_net_change_cents, s.issued_end_balance_cents,
                      s.issue_note, s.created_at, c.name AS customer_name,
                      COALESCE((SELECT SUM(p.amount_cents) FROM payments p
                                 WHERE p.customer_id=s.customer_id AND p.status='active'
                                   AND TRIM(s.end_date) <> '' AND p.payment_date > s.end_date), 0)
                          AS post_issue_payment_cents
                 FROM reconciliation_snapshots s JOIN customers c ON c.id=s.customer_id"""
            + where
            + " ORDER BY (s.issued_at IS NULL) ASC, s.issued_at DESC, s.id DESC LIMIT ? OFFSET ?",
            [*params, limit, offset],
        ).fetchall()
        balances = customer_balance_map(conn)
    records = []
    for row in rows:
        issue = _issue_fields(row)
        range_short, range_full = short_range(row["start_date"], row["end_date"])
        records.append({
            "id": int(row["id"]),
            "customer_id": int(row["customer_id"]),
            "customer_name": row["customer_name"],
            "start_date": row["start_date"],
            "end_date": row["end_date"],
            "range_short": range_short,
            "range_full": range_full,
            "issued_at": issue["issued_at"],
            "confirmed_at": issue["confirmed_at"],
            "status": issue["status"],
            "status_label": ISSUE_STATUS_LABELS[issue["status"]],
            "issue_note": issue["note"],
            "end_balance_cents": issue["end_balance_cents"],
            "post_issue_payment_cents": int(row["post_issue_payment_cents"] or 0),
            "current_balance_cents": balances.get(int(row["customer_id"]), 0),
        })
    return {
        "rows": records,
        "total": total,
        "limit": limit,
        "offset": offset,
        "page": offset // limit + 1,
        "total_pages": max((total + limit - 1) // limit, 1),
        "status": status,
    }


def customer_recent_reconciliations(customer_id: int, *, limit: int = 3) -> list[dict[str, Any]]:
    """客户详情「最近 N 次对账」：只列已出单，按出单时间倒序。"""
    with get_db() as conn:
        rows = conn.execute(
            "SELECT * FROM reconciliation_snapshots WHERE customer_id=? AND issued_at IS NOT NULL"
            " ORDER BY issued_at DESC, id DESC LIMIT ?",
            (int(customer_id), max(int(limit), 1)),
        ).fetchall()
        records = []
        for row in rows:
            issue = _issue_fields(row)
            range_short, range_full = short_range(row["start_date"], row["end_date"])
            records.append({
                "id": int(row["id"]),
                "start_date": row["start_date"],
                "end_date": row["end_date"],
                "range_short": range_short,
                "range_full": range_full,
                "issued_at": issue["issued_at"],
                "status": issue["status"],
                "status_label": ISSUE_STATUS_LABELS[issue["status"]],
                "end_balance_cents": issue["end_balance_cents"],
                "post_issue_payment_cents": post_issue_payments(
                    int(customer_id), row["end_date"] or "", conn=conn
                ),
            })
    return records


def last_recon_map(conn) -> dict[int, str]:
    """客户列表「上次对账」列：客户 id → 最近一张已出单快照的 end_date。

    一次批量查完（列表页最多 200 行），口径与 `last_issued_for_customer()` 一致：
    只看已出单、`end_date` 非空、取最大截止日（补打旧区间不会让「上次」倒退）。
    """
    rows = conn.execute(
        "SELECT customer_id, MAX(end_date) AS last_end FROM reconciliation_snapshots"
        " WHERE issued_at IS NOT NULL AND TRIM(end_date) <> '' GROUP BY customer_id"
    ).fetchall()
    return {int(row["customer_id"]): row["last_end"] for row in rows}
