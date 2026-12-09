from datetime import date
from decimal import InvalidOperation
from urllib.parse import quote

from flask import Blueprint, render_template, request, redirect, url_for, jsonify
import re
import sqlite3

from erp.db import get_db
from erp.services.accounting import (
    add_payments,
    add_adjustment,
    customer_balance_map,
    get_customer_account_ledger,
    get_ledger_document_items,
    void_payment as void_payment_record,
    void_adjustment as void_adjustment_record,
)
from erp.services.reconciliation import (
    ISSUE_STATUS_LABELS,
    confirm_snapshot,
    create_reconciliation_snapshot,
    default_reconciliation_range,
    get_reconciliation_order_detail,
    get_reconciliation_print_context,
    get_reconciliation_snapshot,
    get_snapshot_issue,
    issue_snapshot,
    issue_status,
    last_issued_for_customer,
    list_issued_snapshots,
    short_range,
    snapshot_funds,
    toggle_reconciliation_selection,
    unissue_snapshot,
    update_reconciliation_selection,
)
from erp.utils.errors import error_response, not_found, RecordNotFound
from erp.utils.money import yuan_to_cents, cents_to_yuan
from erp.utils.exporting import (
    export_filename,
    ledger_export_headers,
    ledger_export_rows,
    workbook_download,
)
from erp.utils.pdf import (
    ensure_account_summary_printable,
    generate_account_summary_pdf,
    generate_reconciliation_pdf,
    render_desktop_preview,
    send_pdf_for_preview,
    wants_desktop_preview,
)

accounts_bp = Blueprint("accounts", __name__, url_prefix="/accounts")


@accounts_bp.get("/")
def accounts():
    customer_id = request.args.get("customer_id", type=int)
    # 客户字段 2026-10-17 由原生下拉改「输入即模糊匹配 + 候选点选」：
    # 可见输入框只负责回显名称，真正定位客户仍靠 hidden `customer_id`
    # （页面下方的收款 / 调整 / 作废 / 对账入口都按 id 工作）。
    # 只输入名称、没点候选时不猜是谁（半截名可能命中别的客户），直接提示去候选里选。
    customer_query = request.args.get("customer", "").strip()
    start_date = request.args.get("start_date", "").strip()
    end_date = request.args.get("end_date", "").strip()
    type_filter = [t for t in request.args.getlist("type") if t]
    # 客户余额表（2026-12-07，B9）：排序与「只看欠款」都用普通 GET 参数表达，
    # 与客户管理页同构（`sort` + `order`），没有 JS 也能用。
    #   sort  : "balance"（默认，按当前余额）/ "name"（按客户名）
    #   order : "desc" / "asc"；默认「欠款多的在前」= balance desc
    #   debt_only=1 : 只留正数余额（对方欠我）
    sort = request.args.get("sort", "").strip()
    order = request.args.get("order", "").strip()
    debt_only = request.args.get("debt_only", "").strip() == "1"
    if sort not in ("balance", "name"):
        sort = "balance"
    if order not in ("asc", "desc"):
        order = "desc" if sort == "balance" else "asc"
    with get_db() as conn:
        customers = conn.execute("SELECT * FROM customers WHERE deleted_at IS NULL ORDER BY name").fetchall()
        # 余额口径走账户服务（与账款流水 #currentBalance 同一个加减法），页面不再自带 SQL。
        balances = customer_balance_map(conn)
        # 收款方式的候选项（2026-12-09）：方式仍是自由文本，但已有方式要能点选 ——
        # 门店里「微信」「微信-老板娘」这类自造词一旦写歪，台账统计就分裂了。
        # 口径就是历史真实用过的值（DISTINCT，排除空白），不另建方式字典表。
        payment_methods = [
            row["method"]
            for row in conn.execute(
                "SELECT DISTINCT method FROM payments WHERE COALESCE(TRIM(method), '') <> '' ORDER BY method"
            )
        ]
        selected_row = None
        if customer_id:
            selected_row = conn.execute(
                "SELECT * FROM customers WHERE id=? AND deleted_at IS NULL",
                (customer_id,),
            ).fetchone()

    # 页头「应收合计」= 正数余额求和 + 欠款家数（负数余额=我欠对方，不进应收）。
    receivable_total_cents = sum(value for value in balances.values() if value > 0)
    debtor_count = sum(1 for value in balances.values() if value > 0)

    balance_rows = [
        {"id": int(customer["id"]), "name": customer["name"], "balance_cents": balances.get(int(customer["id"]), 0)}
        for customer in customers
    ]
    if debt_only:
        balance_rows = [row for row in balance_rows if row["balance_cents"] > 0]
    if sort == "name":
        balance_rows.sort(key=lambda row: (row["name"] or "", row["id"]), reverse=order == "desc")
    else:
        balance_rows.sort(key=lambda row: (row["balance_cents"], row["name"] or "", row["id"]), reverse=order == "desc")

    # 表头点击一次即翻转方向：默认（欠款多的在前）→ 欠款少的在前。
    balance_sort_url = url_for(
        "accounts.accounts",
        sort=sort,
        order=("asc" if order == "desc" else "desc") if sort == "balance" else order,
        debt_only=1 if debt_only else None,
    )

    ledger = None
    selected_customer = None
    customer_error = ""
    if selected_row is not None:
        ledger = get_customer_account_ledger(customer_id, start_date, end_date, type_filter)
        selected_customer = ledger["customer"]
    elif customer_id:
        customer_error = "该客户不存在或已删除，请重新从候选里选择。"
    elif customer_query:
        customer_error = "请从下拉候选里选择客户后再查询流水。"

    ledger_export_url = ""
    if customer_id:
        export_params: dict = {"customer_id": customer_id}
        if start_date:
            export_params["start_date"] = start_date
        if end_date:
            export_params["end_date"] = end_date
        if type_filter:
            export_params["type"] = type_filter
        ledger_export_url = url_for("accounts.export_ledger_excel", **export_params)

    notice = _ledger_notice(customer_id, start_date, end_date, ledger)

    return render_template(
        "accounts/index.html",
        customers=customers,
        balances=balances,
        balance_rows=balance_rows,
        balance_sort_url=balance_sort_url,
        balance_sort=sort,
        balance_order=order,
        debt_only=debt_only,
        receivable_total_cents=receivable_total_cents,
        debtor_count=debtor_count,
        notice=notice,
        today=date.today().isoformat(),
        selected_customer=selected_customer,
        ledger=ledger,
        customer_query=customer_query,
        customer_error=customer_error,
        start_date=start_date,
        end_date=end_date,
        type_filter=type_filter,
        ledger_export_url=ledger_export_url,
        payment_methods=payment_methods,
        cents_to_yuan=cents_to_yuan,
    )


def _ledger_notice(customer_id, start_date: str, end_date: str, ledger: dict | None) -> dict | None:
    """保存/作废之后的可见回执（2026-12-07，B7 + C9）：写进了库就要看得见。

    选这条路（把结果 id 放进重定向 query）而不是 flash 消息：本项目的页面刷新走
    `data-inplace` 局部替换，没有任何 flash/会话提示通道，query 参数是唯一
    「无 JS 也能显示」的载体；同时也让用户可以直接收藏/回看这一条。
    B7 的关键不是「有个成功提示」，而是「这笔不在当前筛选区间时要说清」——
    否则老板娘会以为没保存成功，再录一遍 = 重复收款。
    """
    if ledger is None or not customer_id:
        return None
    saved_id = request.args.get("payment_saved", type=int)
    voided_id = request.args.get("payment_voided", type=int)
    # 多方式收款一次落了 N 条（`payment_saved_ids=12,13`）：回执说整批合计与条数，
    # 单条通道（老书签/旧脚本只带 `payment_saved`）保持原样。
    saved_ids = [
        int(value) for value in (request.args.get("payment_saved_ids") or "").split(",")
        if value.strip().isdigit()
    ] or ([saved_id] if saved_id else [])
    payment = None
    batch_count = 0
    batch_total_cents = 0
    with get_db() as conn:
        if voided_id:
            payment = conn.execute(
                "SELECT id, amount_cents, payment_date, status FROM payments WHERE id=? AND customer_id=?",
                (voided_id, customer_id),
            ).fetchone()
        elif saved_ids:
            placeholders = ",".join("?" for _ in saved_ids)
            rows = conn.execute(
                f"SELECT id, amount_cents, payment_date, status FROM payments WHERE customer_id=? AND id IN ({placeholders})",
                (customer_id, *saved_ids),
            ).fetchall()
            if rows:
                payment = rows[0]
                batch_count = len(rows)
                batch_total_cents = sum(int(row["amount_cents"] or 0) for row in rows)
    if payment is None:
        return None
    payment_date = payment["payment_date"] or ""
    in_range = (
        (not start_date or payment_date >= start_date)
        and (not end_date or payment_date <= end_date)
    )
    return {
        "kind": "void" if voided_id else "saved",
        "amount_cents": batch_total_cents if batch_count > 1 else int(payment["amount_cents"] or 0),
        "count": batch_count,
        "date": payment_date,
        "in_range": in_range,
        "range_label": _range_label(start_date, end_date),
        # 不在当前区间 → 给一条直达「全部日期」的链接（用户点一下就能看见那一笔）。
        "all_dates_url": url_for("accounts.accounts", customer_id=customer_id) if not in_range else "",
        "current_balance_cents": int(ledger["current_balance_cents"]),
        "customer_name": ledger["customer"].get("name") or "",
    }


def _range_label(start_date: str, end_date: str) -> str:
    if start_date and end_date:
        return f"{start_date} 至 {end_date}"
    if start_date:
        return f"{start_date} 起"
    if end_date:
        return f"截至 {end_date}"
    return "全部日期"


@accounts_bp.get("/export.xlsx")
def export_ledger_excel():
    """导出当前客户往来流水（Excel）：字段与页面流水表一致、金额分→元、沿用当前筛选。"""
    customer_id = request.args.get("customer_id", type=int)
    if not customer_id:
        return error_response(
            "请先在账款管理页选择客户，再导出流水。",
            title="未选择客户",
            back_url=url_for("accounts.accounts"),
        )
    start_date = request.args.get("start_date", "").strip()
    end_date = request.args.get("end_date", "").strip()
    type_filter = [t for t in request.args.getlist("type") if t]
    try:
        ledger = get_customer_account_ledger(customer_id, start_date, end_date, type_filter)
    except ValueError as exc:
        return error_response(str(exc), title="流水未能导出", back_url=url_for("accounts.accounts"))
    customer_name = (ledger["customer"].get("name") or "").strip()
    return workbook_download(
        ledger_export_headers(),
        ledger_export_rows(ledger["entries"]),
        sheet_title="客户往来流水",
        filename=export_filename(f"往来流水_{customer_name}" if customer_name else "往来流水"),
    )

@accounts_bp.get("/summary_pdf")
def summary_pdf():
    customer_id = request.args.get("customer_id", type=int)
    if not customer_id:
        return error_response("请先在账款管理页选择客户，再打印客户货款汇总表。", title="未选择客户",
                              back_url=url_for("accounts.accounts"))
    start_date = request.args.get("start_date", "").strip()
    end_date = request.args.get("end_date", "").strip()
    if wants_desktop_preview():
        # 预览页只渲染工具栏；PDF 由 iframe 再请求一次（一次点击只渲染一次）。
        try:
            ensure_account_summary_printable(customer_id)
        except RecordNotFound as error:
            return not_found(str(error), back_url=url_for("accounts.accounts"))
        except ValueError as error:
            return error_response(str(error), title="客户货款汇总表未能生成", back_url=url_for("accounts.accounts"))
        return render_desktop_preview("客户货款汇总表.pdf", "客户货款汇总表")
    try:
        path = generate_account_summary_pdf(customer_id, start_date, end_date)
    except RecordNotFound as error:
        return not_found(str(error), back_url=url_for("accounts.accounts"))
    except ValueError as error:
        return error_response(str(error), title="客户货款汇总表未能生成", back_url=url_for("accounts.accounts"))
    return send_pdf_for_preview(path, "客户货款汇总表.pdf", "客户货款汇总表")


def _redirect_to_ledger(customer_id: int | None = None, *, notice: dict | None = None):
    customer_id = customer_id or request.form.get("customer_id", type=int)
    params = {}
    if customer_id:
        params["customer_id"] = customer_id
    for key in ("start_date", "end_date"):
        value = request.form.get(key, "").strip()
        if value:
            params[key] = value
    # 回执参数放最后：GET 端按 id 复查「这笔到底在不在当前区间」（B7）。
    for key, value in (notice or {}).items():
        params[key] = value
    return redirect(url_for("accounts.accounts", **params))


@accounts_bp.post("/payment/<int:payment_id>/void")
def void_payment(payment_id: int):
    try:
        void_payment_record(payment_id, request.form.get("reason", ""))
    except ValueError as error:
        return error_response(str(error), title="收款记录未能作废", back_url=url_for("accounts.accounts"))
    return _redirect_to_ledger(notice={"payment_voided": payment_id})


@accounts_bp.get("/api/ledger_items")
def api_ledger_items():
    """流水行就地展开用：某条单据的商品明细（收款/调整没有明细 → 400）。

    只在用户点「展开」时按需取，不塞进列表页 HTML：流水可能有几百行，
    明细全量渲染会白白放大页面。
    """
    source = request.args.get("source", "").strip()
    document_id = request.args.get("id", type=int)
    if not document_id:
        return jsonify({"error": "缺少单据 ID"}), 400
    try:
        payload = get_ledger_document_items(source, document_id)
    except ValueError as error:
        return jsonify({"error": str(error)}), 400
    return jsonify(payload)


@accounts_bp.post("/adjustment/<int:adjustment_id>/void")
def void_adjustment(adjustment_id: int):
    try:
        void_adjustment_record(adjustment_id, request.form.get("reason", ""))
    except ValueError as error:
        return error_response(str(error), title="调整记录未能作废", back_url=url_for("accounts.accounts"))
    return _redirect_to_ledger()


@accounts_bp.post("/payment")
def payment():
    back_url = url_for("accounts.accounts", customer_id=request.form.get("customer_id", type=int) or None,
                       start_date=request.form.get("start_date", "").strip(),
                       end_date=request.form.get("end_date", "").strip())
    try:
        customer_id = int(request.form["customer_id"])
    except (KeyError, TypeError, ValueError):
        return error_response("请先选择客户，再登记收款。", title="未能登记收款", back_url=back_url)
    # 多方式收款（2026-12-09）：表单里 `method` / `amount` 是**可以重复的字段**，
    # 一行一对，按 DOM 顺序成对出现（老表单只有一个 amount，照样走这条通道）。
    # 金额逐行解析并按 1 起的行号报错，用户不用猜是哪一行填错了。
    amounts = request.form.getlist("amount")
    methods = request.form.getlist("method")
    if not amounts:
        return error_response("请填写收款金额，例如 500.00。", title="未能登记收款", back_url=back_url)
    entries: list[tuple[str, int]] = []
    for index, raw_amount in enumerate(amounts, start=1):
        try:
            amount_cents = yuan_to_cents(raw_amount)
        except (InvalidOperation, TypeError, ValueError):
            return error_response(
                f"第 {index} 行收款金额不是有效数字，请填写例如 500.00 的金额。",
                title="未能登记收款",
                back_url=back_url,
            )
        # 方式留空 → 服务端补默认「现金」（旧脚本只有 amount 一个字段也没有方式）。
        method = methods[index - 1] if index - 1 < len(methods) else ""
        entries.append((method, amount_cents))
    # B6：收款日期由用户填（默认今天，可补录上周的转账）；备注可选，落库进 payments.notes，
    # 流水摘要优先显示备注。日期非法直接报错，不静默改回今天（否则账期又错了）。
    payment_date = (request.form.get("payment_date") or "").strip() or date.today().isoformat()
    try:
        date.fromisoformat(payment_date)
    except ValueError:
        return error_response("收款日期格式无效，请填写 2026-10-31 这样的日期。", title="未能登记收款", back_url=back_url)
    try:
        payment_ids = add_payments(
            customer_id,
            entries,
            payment_date=payment_date,
            notes=(request.form.get("notes") or "").strip(),
        )
    except (ValueError, sqlite3.IntegrityError) as error:
        return error_response(str(error) if isinstance(error, ValueError) else "收款金额不合法或客户不存在。",
                              title="未能登记收款", back_url=back_url)
    notice: dict = {"payment_saved": payment_ids[0]}
    if len(payment_ids) > 1:
        # 回执要说清「这 700 元是分几条记的」，金额取整批合计。
        notice["payment_saved_ids"] = ",".join(str(payment_id) for payment_id in payment_ids)
    return _redirect_to_ledger(customer_id, notice=notice)


@accounts_bp.post("/adjustment")
def adjustment():
    back_url = url_for("accounts.accounts", customer_id=request.form.get("customer_id", type=int) or None,
                       start_date=request.form.get("start_date", "").strip(),
                       end_date=request.form.get("end_date", "").strip())
    try:
        customer_id = int(request.form["customer_id"])
    except (KeyError, TypeError, ValueError):
        return error_response("请先选择客户，再登记账务调整。", title="未能登记调整", back_url=back_url)
    try:
        amount_cents = yuan_to_cents(request.form["amount"])
    except (KeyError, InvalidOperation, TypeError, ValueError):
        return error_response("调整金额不是有效数字，请填写例如 -100.00 的金额（可为负）。", title="未能登记调整", back_url=back_url)
    reason = (request.form.get("reason") or "").strip()
    if not reason:
        return error_response("请填写调整原因，便于后续追溯。", title="未能登记调整", back_url=back_url)
    try:
        add_adjustment(customer_id, amount_cents, reason, request.form.get("adjustment_type", "other"))
    except (ValueError, sqlite3.IntegrityError) as error:
        return error_response(str(error) if isinstance(error, ValueError) else "调整金额不合法或客户不存在。",
                              title="未能登记调整", back_url=back_url)
    return _redirect_to_ledger(customer_id)


# ── 往来对账（2026-10-14 起归属账款管理）──────────────────────────────────────
# 原路由在 /analytics/reconciliation：页面由账款管理进入，侧栏高亮与返回按钮却
# 归数据分析，`from=accounts` 覆盖机制有三个漏点（勾选跳转、全选 redirect、
# 打印预览 return_to），已实测复现。现整体并入 accounts 模块：endpoint 即
# owner，归属与返回恒定「账款管理」，不再需要来源参数。

@accounts_bp.get("/reconciliation")
def reconciliation():
    with get_db() as conn:
        customers = conn.execute("SELECT * FROM customers WHERE deleted_at IS NULL ORDER BY name").fetchall()
    customer_id = request.args.get("customer_id", type=int)
    # 往来对象字段 2026-10-17 由原生下拉改「输入即模糊匹配 + 候选点选」，与账款管理同源；
    # 真正定位对象仍靠 hidden `customer_id`（快照、返回链接、分页都按 id 工作）。
    customer_query = request.args.get("customer", "").strip()
    start_date = request.args.get("start_date", "").strip()
    end_date = request.args.get("end_date", "").strip()
    order_type_filter = request.args.get("order_type", "all").strip() or "all"
    snapshot_id = request.args.get("snapshot_id", type=int)
    page = max(request.args.get("page", 1, type=int), 1)
    page_size = 50
    error = ""
    snapshot = None
    # 默认区间（2026-12-08）：**只给客户、没给日期**时（从账款页 / 客户列表点过来）
    # 自动带出「上次已出单 end_date + 1 → 上一自然月末」，不用翻纸去回忆对到哪天。
    # 用户显式提交了 start_date / end_date（含两个都清空 = 要看全历史）就一律尊重，
    # 这里只在两个参数都不在 query 里时才动手。
    dates_given = "start_date" in request.args or "end_date" in request.args
    if customer_id and not snapshot_id and not dates_given:
        start_date, end_date = default_reconciliation_range(customer_id)
    if snapshot_id:
        try:
            snapshot = get_reconciliation_snapshot(snapshot_id)
            customer_id = snapshot["customer_id"]
            start_date = snapshot["start_date"]
            end_date = snapshot["end_date"]
            order_type_filter = snapshot["order_type_filter"]
        except ValueError as exc:
            error = str(exc)
    elif customer_id:
        try:
            snapshot_id = create_reconciliation_snapshot(customer_id, start_date, end_date, order_type_filter)
            snapshot = get_reconciliation_snapshot(snapshot_id)
        except ValueError as exc:
            error = str(exc)
    elif customer_query:
        error = "请从下拉候选里选择往来对象后再查询。"
    display_rows = []
    total_pages = 0
    if snapshot:
        total_pages = max((snapshot["scope_count"] + page_size - 1) // page_size, 1)
        page = min(page, total_pages)
        start = (page - 1) * page_size
        display_rows = snapshot["rows"][start : start + page_size]
    customer_name = next((row["name"] for row in customers if row["id"] == customer_id), "")
    # 三数卡（期初 / 本期净变动 / 本期末应收）+ 冻结值与「按当前数据重算」的差额。
    # 数字全部来自 services.accounting.get_customer_account_ledger()，这里只取。
    funds = snapshot_funds(snapshot["id"]) if snapshot else None
    # 「上次对账」提示条：排除当前这张快照（它自己就是「这次」）。
    last_issued = (
        last_issued_for_customer(customer_id, exclude_snapshot_id=snapshot["id"])
        if customer_id else None
    )
    if last_issued:
        last_issued["range_short"], last_issued["range_full"] = short_range(
            last_issued.get("start_date") or "", last_issued.get("end_date") or ""
        )
        last_issued["status"] = issue_status(last_issued.get("issued_at"), last_issued.get("confirmed_at"))
        last_issued["status_label"] = ISSUE_STATUS_LABELS[last_issued["status"]]
    # 出单/撤销回执：按 query 参数显示，不再自动开新窗口（用户要求：回到本页看回执）。
    receipt = ""
    if request.args.get("issued") == "1" and snapshot and funds and funds["issue"]["issued_at"]:
        receipt = funds["issue"]["issued_at"]
    elif request.args.get("unissued") == "1":
        receipt = "撤销"
    return render_template(
        "accounts/reconciliation.html",
        customers=customers,
        snapshot=snapshot,
        error=error,
        customer_id=customer_id,
        customer_name=customer_name,
        start_date=start_date,
        end_date=end_date,
        order_type_filter=order_type_filter,
        cents_to_yuan=cents_to_yuan,
        display_rows=display_rows,
        page=page,
        total_pages=total_pages,
        funds=funds,
        last_issued=last_issued,
        receipt=receipt,
        ledger_url=url_for("accounts.reconciliations"),
        recon_back_url=url_for(
            "accounts.accounts",
            customer_id=customer_id or None,
            start_date=start_date or None,
            end_date=end_date or None,
        ),
        recon_back_label="返回账款管理",
        return_url=(
            request.full_path.removesuffix("?")
            if request.args.get("snapshot_id", type=int) == snapshot_id and request.args.get("page", 1, type=int) == page
            else url_for("accounts.reconciliation", snapshot_id=snapshot_id, page=page)
        ) if snapshot else "",
    ), (400 if error else 200)


# ── 对账台账的三个动作（2026-12-08）──────────────────────────────────────────
# 出单 = 冻结三数 + 写 issued_at；确认 = 只写 confirmed_at；撤销 = 清回草稿并留审计。
# 三个动作都 POST + redirect 回原页：出单后用户要看到回执（含出单时间），
# 不自动弹打印窗口（用户明确要求「不自动开新窗口」）。

@accounts_bp.post("/reconciliation/<int:snapshot_id>/issue")
def reconciliation_issue(snapshot_id: int):
    try:
        issue_snapshot(snapshot_id, note=request.form.get("note", ""))
    except RecordNotFound as exc:
        return not_found(str(exc), back_url=url_for("accounts.reconciliation"))
    except ValueError as exc:
        return error_response(
            str(exc), title="对账单未能出单",
            back_url=url_for("accounts.reconciliation", snapshot_id=snapshot_id),
        )
    return redirect(url_for("accounts.reconciliation", snapshot_id=snapshot_id, issued=1))


@accounts_bp.post("/reconciliation/<int:snapshot_id>/confirm")
def reconciliation_confirm(snapshot_id: int):
    try:
        confirm_snapshot(snapshot_id, note=request.form.get("note", ""))
    except RecordNotFound as exc:
        return not_found(str(exc), back_url=url_for("accounts.reconciliation"))
    except ValueError as exc:
        return error_response(
            str(exc), title="未能标记「对方已确认」",
            back_url=url_for("accounts.reconciliation", snapshot_id=snapshot_id),
        )
    return redirect(url_for("accounts.reconciliation", snapshot_id=snapshot_id))


@accounts_bp.post("/reconciliation/<int:snapshot_id>/unissue")
def reconciliation_unissue(snapshot_id: int):
    try:
        info = get_snapshot_issue(snapshot_id)
        unissue_snapshot(snapshot_id, reason=request.form.get("reason", ""))
    except RecordNotFound as exc:
        return not_found(str(exc), back_url=url_for("accounts.reconciliation"))
    except ValueError as exc:
        return error_response(
            str(exc), title="未能撤销出单",
            back_url=url_for("accounts.reconciliation", snapshot_id=snapshot_id),
        )
    # 撤销后这条又变回草稿，而草稿只认「指纹一致」的快照：区间里有单据被改过时，
    # 打开 snapshot_id 会直接 400「查询结果已变化」。所以按区间重新查询（会建/复用
    # 一条与当前数据一致的新草稿），用户落地即可看到最新数字、改完再出单。
    return redirect(url_for(
        "accounts.reconciliation",
        customer_id=info["customer_id"],
        start_date=info["start_date"] or None,
        end_date=info["end_date"] or None,
        order_type=info["order_type_filter"],
        unissued=1,
    ))


RECON_LEDGER_PAGE_SIZE = 50


@accounts_bp.get("/reconciliations")
def reconciliations():
    """对账台账列表：只列出过单的记录（草稿需显式切换状态才看得到）。

    8 列、出单时间倒序、分页 50；「查看」跳回原有对账页（这里不复制勾选与明细），
    「重打」走既有 PDF 路由，「撤销」只清台账字段并留审计。
    """
    # 默认「全部出单」：确认完一张不能让它从列表里消失（2026-12-08 修正）。
    status = request.args.get("status", "all").strip() or "all"
    if status not in ("issued", "confirmed", "draft", "all"):
        status = "all"
    customer_query = request.args.get("customer", "").strip()
    start_date = request.args.get("start_date", "").strip()
    end_date = request.args.get("end_date", "").strip()
    page = max(request.args.get("page", 1, type=int), 1)
    error = ""
    listing = {
        "rows": [], "total": 0, "page": 1, "total_pages": 1,
        "limit": RECON_LEDGER_PAGE_SIZE, "offset": 0, "status": status,
    }
    try:
        listing = list_issued_snapshots(
            customer_query, status, start_date, end_date,
            limit=RECON_LEDGER_PAGE_SIZE, offset=(page - 1) * RECON_LEDGER_PAGE_SIZE,
        )
    except ValueError as exc:
        error = str(exc)
    page = listing["page"]
    return render_template(
        "accounts/reconciliations.html",
        listing=listing,
        rows=listing["rows"],
        error=error,
        status=listing["status"],
        statuses=[
            ("all", "全部出单"),
            ("issued", "待确认"),
            ("confirmed", "对方已确认"),
            ("draft", "草稿"),
        ],
        customer_query=customer_query,
        start_date=start_date,
        end_date=end_date,
        page=page,
        total_pages=listing["total_pages"],
        total=listing["total"],
        cents_to_yuan=cents_to_yuan,
        back_url=url_for("accounts.accounts"),
    ), (400 if error else 200)


@accounts_bp.post("/reconciliation/select/<int:snapshot_id>")
def reconciliation_select(snapshot_id: int):
    try:
        update_reconciliation_selection(
            snapshot_id,
            mode=request.form.get("mode", "explicit"),
            selected_ids=request.form.getlist("selected_ids"),
            excluded_ids=request.form.getlist("excluded_ids"),
        )
        snapshot = get_reconciliation_snapshot(snapshot_id)
    except (TypeError, ValueError) as exc:
        return error_response(str(exc), title="对账选择未保存", back_url=url_for("accounts.reconciliation"))
    return redirect(url_for(
        "accounts.reconciliation",
        customer_id=snapshot["customer_id"],
        start_date=snapshot["start_date"] or None,
        end_date=snapshot["end_date"] or None,
        order_type=snapshot["order_type_filter"],
        snapshot_id=snapshot_id,
        page=max(request.form.get("page", 1, type=int), 1),
    ))


@accounts_bp.post("/reconciliation/toggle/<int:snapshot_id>/<int:order_id>")
def reconciliation_toggle(snapshot_id: int, order_id: int):
    try:
        # Compatibility endpoint: a bare integer always refers to orders.
        snapshot = get_reconciliation_snapshot(snapshot_id)
        toggle_reconciliation_selection(
            snapshot_id,
            order_id if snapshot["scope_version"] == 1 else f"order:{order_id}",
            request.form.get("selected", "0") == "1",
        )
    except (TypeError, ValueError) as exc:
        return jsonify({"error": str(exc)}), 400
    return jsonify({"ok": True})


@accounts_bp.post("/reconciliation/toggle/<int:snapshot_id>/document/<string:document_key>")
def reconciliation_document_toggle(snapshot_id: int, document_key: str):
    try:
        toggle_reconciliation_selection(snapshot_id, document_key, request.form.get("selected", "0") == "1")
    except (TypeError, ValueError) as exc:
        return jsonify({"error": str(exc)}), 400
    return jsonify({"ok": True})


@accounts_bp.get("/reconciliation/<int:snapshot_id>/document/<string:order_id>")
def reconciliation_document_detail(snapshot_id: int, order_id: str):
    return reconciliation_order_detail(snapshot_id, order_id)


@accounts_bp.get("/reconciliation/<int:snapshot_id>/order/<int:order_id>")
def reconciliation_order_detail(snapshot_id: int, order_id: int):
    try:
        detail = get_reconciliation_order_detail(snapshot_id, order_id)
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 404
    if detail is None:
        return jsonify({"error": "单据不在当前对账查询范围内"}), 404
    return jsonify(detail)


# 对账单保存文件名 = 客户名 + 日期区间 + 「往来对账单」（2026-11-08 用户要求）。
# Windows 文件名不允许 \ / : * ? " < > | 及控制字符，统一替换成下划线。
_ILLEGAL_FILENAME_CHARS = re.compile(r'[\\/:*?"<>|\x00-\x1f]')


def _reconciliation_pdf_filename(snapshot: dict) -> str:
    customer = snapshot.get("customer") or {}
    name = str(customer.get("name") or "").strip() or "客户"
    start = str(snapshot.get("start_date") or "").strip()
    end = str(snapshot.get("end_date") or "").strip()
    if start and end:
        period = start if start == end else f"{start}至{end}"
    elif start:
        period = f"{start}起"
    elif end:
        period = f"截至{end}"
    else:
        period = "全部日期"
    base = _ILLEGAL_FILENAME_CHARS.sub("_", f"{name}_{period}_往来对账单").strip() or "往来对账单"
    return f"{base}.pdf"


def _reconciliation_pdf_ascii_filename(snapshot: dict) -> str:
    """`Content-Disposition` 的 ASCII 兜底名（2026-12-07，C3）。

    浏览器/下载器不认 `filename*=UTF-8''` 时只能用 `filename=`，而 Werkzeug 的自动兜底
    是把中文整段剥空 —— 实测 `_2026-06-012026-10-31_.pdf`（客户名消失、两个日期粘成
    一串）。这里给一个真正能读的英文名：`duizhangdan_2026-06-01_2026-10-31.pdf`。
    """
    start = str(snapshot.get("start_date") or "").strip()
    end = str(snapshot.get("end_date") or "").strip()
    if start and end:
        period = start if start == end else f"{start}_{end}"
    elif start:
        period = f"from_{start}"
    elif end:
        period = f"until_{end}"
    else:
        period = "all"
    period = re.sub(r"[^0-9A-Za-z_.-]", "", period) or "all"
    return f"duizhangdan_{period}.pdf"


def _apply_pdf_filenames(response, ascii_name: str, display_name: str):
    """把 `filename=`（纯 ASCII 兜底）与 `filename*=UTF-8''`（中文名）都写对。

    只在响应确实带 Content-Disposition（即真的在发 PDF）时动手；桌面预览页是 HTML，
    没有这个头，直接返回。前置的 inline/attachment 沿用 Werkzeug 原来的取值。
    """
    disposition = response.headers.get("Content-Disposition")
    if not disposition:
        return response
    kind = disposition.split(";", 1)[0].strip() or "inline"
    quoted = quote(display_name, safe="")
    response.headers["Content-Disposition"] = f'{kind}; filename="{ascii_name}"; filename*=UTF-8\'\'{quoted}'
    return response


@accounts_bp.get("/reconciliation/pdf/<int:snapshot_id>")
def reconciliation_pdf(snapshot_id: int):
    if wants_desktop_preview():
        # 预览页只渲染工具栏；PDF 由 iframe 再请求一次（一次点击只渲染一次）。
        try:
            # 对账单的校验口径在 get_reconciliation_print_context 内（快照非法/未选单据即抛错）。
            context = get_reconciliation_print_context(snapshot_id)
        except RecordNotFound as exc:
            return not_found(str(exc), title="对账查询不存在", back_url=url_for("accounts.reconciliation"))
        except ValueError as exc:
            return error_response(str(exc), title="对账单未能生成", back_url=url_for("accounts.reconciliation"))
        return render_desktop_preview(_reconciliation_pdf_filename(context["snapshot"]), "往来对账单")
    try:
        path = generate_reconciliation_pdf(snapshot_id)
    except RecordNotFound as exc:
        return not_found(str(exc), title="对账查询不存在", back_url=url_for("accounts.reconciliation"))
    except ValueError as exc:
        return error_response(str(exc), title="对账单未能生成", back_url=url_for("accounts.reconciliation"))
    snapshot = get_reconciliation_snapshot(snapshot_id)
    display_name = _reconciliation_pdf_filename(snapshot)
    response = send_pdf_for_preview(path, display_name, "往来对账单")
    return _apply_pdf_filenames(response, _reconciliation_pdf_ascii_filename(snapshot), display_name)
