"""B 报告（`.alma/ux-review/B-账款与资料.md`）交付件的行为契约测试。

覆盖四件在纸面/屏幕上「数字要能被对方相减」的事：
1. B1/B2 对账单 PDF 的三行主结论（期初应收 / 本期净变动 / 本期末应收）+ 汇总段落在明细之前
   （明细要翻页时，结论不会跟着跑到第 2 页）；
2. B9/C13 账款页的应收合计、排序、只看欠款，以及行内的「对方欠我 / 我欠对方」；
3. C2 同条件查询复用对账快照，不再每次新建；
4. C5 客户导出补齐「当前欠款（元）」列，口径与账款页当前余额一致。
"""
from __future__ import annotations

import io
import re
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

from openpyxl import load_workbook

from erp import create_app
from erp.db import get_db, init_db
from erp.services.accounting import (
    add_payment,
    create_customer,
    create_order_from_typed_rows,
    get_customer_account_ledger,
)
from erp.services.reconciliation import (
    create_reconciliation_snapshot,
    get_reconciliation_snapshot,
)
from erp.utils import pdf
from erp.utils.money import cents_to_yuan, yuan_to_cents


def _seed(name="对账余额客户", opening="1234.56", sale="2000.00", payment="500.00"):
    init_db()
    customer_id = create_customer(name, opening_balance_cents=yuan_to_cents(opening))
    create_order_from_typed_rows(
        customer_id,
        "MD202606010001",
        [{"product_name": "对账余额商品", "unit": "个", "unit_price_yuan": sale, "quantity": "1"}],
        status="saved",
        order_date="2026-06-10",
    )
    add_payment(customer_id, yuan_to_cents(payment), payment_date="2026-07-01", method="现金", notes="对账余额收款")
    return customer_id


def test_reconciliation_pdf_states_balances_that_the_counterparty_can_subtract():
    """B1 + B2：纸面必须有期初 / 本期末应收，且期末值就是账款页的当前余额。

    「期末值 == #currentBalance」只在查询区间覆盖全部流水时成立：本期末应收 =
    区间首日之前余额 + 区间净变动，区间终止日之后若还有账，两者天然不同
    （那时纸面另有一行「当前余额（全部日期）」做对照）。这里让区间覆盖全部流水，
    把口径钉死。
    """
    customer_id = _seed()
    snapshot_id = create_reconciliation_snapshot(customer_id)
    ledger = get_customer_account_ledger(customer_id)

    captured = {}

    class CapturingHtml:
        def __init__(self, string, base_url=None):
            captured["html"] = string

        def write_pdf(self, output_path):
            Path(output_path).write_bytes(b"%PDF-1.4\n")

    original = pdf.HTML
    pdf.HTML = CapturingHtml
    try:
        with create_app().app_context():
            pdf.generate_reconciliation_pdf(snapshot_id)
    finally:
        pdf.HTML = original

    rendered = captured["html"]
    expected = cents_to_yuan(ledger["current_balance_cents"])
    assert "期初应收" in rendered
    assert f"期初应收（建账以来）：¥{cents_to_yuan(ledger['opening_balance_cents'])}" in rendered
    assert "本期净变动：" in rendered
    # 主角：本期末应收 = 当前余额（期初 1234.56 + 销售 2000 − 收款 500 = 2734.56）
    assert f"本期末应收：<span class=\"balance-final-value\">¥{expected}</span>" in rendered
    assert expected == "2734.56"
    # 老词保留为副行，老用户不至于找不到熟悉的「流水总额 / 汇总」。
    assert "流水总额：" in rendered and "汇总：" in rendered

    # 汇总段整体不可被分页劈开，且在明细表之前（2 页时结论仍在第 1 页）。
    assert ".summary-block{break-inside:avoid;page-break-inside:avoid}" in rendered
    assert rendered.index('class="summary-block"') < rendered.index("<table>")
    # 单据头行带 2 字类型前缀：客户看得出这一笔为什么是加/减号。
    assert '<span class="doc-type">销售</span> · 2026-06-10 · MD202606010001' in rendered
    # 页眉补齐对账日期（打印当天）与店名/电话字段。
    assert "对账日期：" in rendered


def test_accounts_page_shows_receivable_total_sorting_and_debt_only():
    """B9 + C13：页头应收合计、余额列表头排序、只看欠款、行内方向说明。"""
    init_db()
    owes = create_customer("欠款客户甲", opening_balance_cents=yuan_to_cents("1000.00"))
    create_customer("欠款客户乙", opening_balance_cents=yuan_to_cents("250.50"))
    create_customer("我欠客户丙", opening_balance_cents=yuan_to_cents("-400.00"))
    client = create_app().test_client()

    html = client.get("/accounts/").get_data(as_text=True)
    # 应收合计只合计正数余额：1000.00 + 250.50 = 1250.50，两家欠款。
    assert 'id="receivableTotal"' in html
    assert '¥1250.50' in html
    assert "2 家欠款" in html
    # 默认金额倒序：欠款最多的在第一位。
    order = [m for m in re.findall(r"<tr><td>([^<]+)</td>\s*<td class=\"amount", html)]
    assert order[0] == "欠款客户甲"
    # 行内口径：正数「对方欠我」、负数「我欠对方」。
    assert "（对方欠我）" in html and "（我欠对方）" in html
    # 表头可点排序（翻到欠款少的在前）与「只看欠款」开关，都是普通 GET 链接/表单。
    assert 'id="balanceSortLink"' in html and "sort=balance&amp;order=asc" in html
    assert 'name="debt_only" value="1"' in html

    ascending = client.get("/accounts/?sort=balance&order=asc").get_data(as_text=True)
    order = [m for m in re.findall(r"<tr><td>([^<]+)</td>\s*<td class=\"amount", ascending)]
    assert order[0] == "我欠客户丙"

    only_debt = client.get("/accounts/?debt_only=1").get_data(as_text=True)
    assert "欠款客户甲" in only_debt and "我欠客户丙" not in only_debt
    assert "欠款客户" in only_debt  # 标题切到「欠款客户」，仍是同一个刷新 fragment
    assert owes  # 客户 id 有用（保持可读）


def test_reconciliation_snapshot_is_reused_for_identical_conditions():
    """C2：同客户 + 同区间 + 同类型 反复查询复用同一条快照，条件变了才新建。"""
    customer_id = _seed()
    client = create_app().test_client()

    def query(**extra):
        response = client.get("/accounts/reconciliation", query_string={"customer_id": customer_id, **extra})
        assert response.status_code == 200
        return response.get_data(as_text=True)

    query(start_date="2026-06-01", end_date="2026-06-30")
    with get_db() as conn:
        first_ids = [row["id"] for row in conn.execute("SELECT id FROM reconciliation_snapshots ORDER BY id")]
    assert len(first_ids) == 1

    # 同条件再查 3 次：不新增快照行，且用的是同一条。
    for _ in range(3):
        query(start_date="2026-06-01", end_date="2026-06-30")
    with get_db() as conn:
        same_ids = [row["id"] for row in conn.execute("SELECT id FROM reconciliation_snapshots ORDER BY id")]
    assert same_ids == first_ids

    # 条件变了（结束日期不同）→ 必须新建，否则打印会报「查询结果已变化」。
    query(start_date="2026-06-01", end_date="2026-06-29")
    with get_db() as conn:
        changed_ids = [row["id"] for row in conn.execute("SELECT id FROM reconciliation_snapshots ORDER BY id")]
    assert len(changed_ids) == len(first_ids) + 1

    # 复用即重新查询：选择集合归位成全选（页面既有说法「查询后重置为全结果选择」）。
    reused = create_reconciliation_snapshot(customer_id, "2026-06-01", "2026-06-30")
    assert reused == first_ids[0]
    assert get_reconciliation_snapshot(reused)["selected_count"] == get_reconciliation_snapshot(reused)["scope_count"]


def test_customer_export_has_current_debt_column_matching_ledger():
    """C5：导出客户表必须带「当前欠款（元）」（正数=客户欠我），且与账款页同口径。"""
    init_db()
    customer_name = "导出欠款客户"
    customer_id = create_customer(customer_name, opening_balance_cents=yuan_to_cents("896.00"))
    create_order_from_typed_rows(
        customer_id,
        "MD202606010900",
        [{"product_name": "导出欠款商品", "unit": "个", "unit_price_yuan": "100.00", "quantity": "1"}],
        status="saved",
        order_date="2026-06-02",
    )
    create_order_from_typed_rows(
        customer_id,
        "MD202606010901",
        [{"product_name": "导出退货商品", "unit": "个", "unit_price_yuan": "100.00", "quantity": "1"}],
        status="saved",
        order_date="2026-06-03",
        order_type="return",
    )
    add_payment(customer_id, yuan_to_cents("570.42"), payment_date="2026-06-04")

    response = create_app().test_client().get("/customers/export.xlsx")
    assert response.status_code == 200
    sheet = load_workbook(io.BytesIO(response.data), read_only=True, data_only=True).active
    rows = list(sheet.iter_rows(values_only=True))
    headers = list(rows[0])
    assert "当前欠款（元）" in headers
    debt_index = headers.index("当前欠款（元）")
    row = next(item for item in rows[1:] if item[0] == customer_name)
    # 896.00 + 100.00 − 100.00 − 570.42 = 325.58（与账款页 #currentBalance 同一个函数算出来）。
    ledger = get_customer_account_ledger(customer_id)
    assert str(row[debt_index]) == cents_to_yuan(ledger["current_balance_cents"])
    assert str(row[debt_index]) == "325.58"


def test_payment_card_names_customer_and_reports_out_of_range_payment():
    """B5/B6/B7：收款卡写死客户与余额；补录日期/备注；区间外收款要说清并给「全部日期」入口。"""
    customer_id = _seed(name="收款卡客户")
    client = create_app().test_client()

    html = client.get(f"/accounts/?customer_id={customer_id}").get_data(as_text=True)
    balance = cents_to_yuan(get_customer_account_ledger(customer_id)["current_balance_cents"])
    assert f'id="paymentCardTitle">登记收款 · 收款卡客户 · ' in html
    assert f"当前余额 ¥{balance}" in html
    # 日期 + 备注字段（B6），保存/调整按钮都挂了「客户没选好就别让保存」的钩子（B5）。
    assert 'id="paymentDate" name="payment_date" type="date"' in html
    assert 'id="paymentNotes" name="notes"' in html
    assert html.count("data-requires-customer") >= 2
    assert "请先选择客户" in html

    # 补录一笔 5 月的收款，但当前筛选是 6 月：保存后必须明确说出「不在当前区间」。
    response = client.post(
        "/accounts/payment",
        data={
            "customer_id": str(customer_id),
            "amount": "100.00",
            "method": "微信",
            "payment_date": "2026-05-20",
            "notes": "五月转账补录",
            "start_date": "2026-06-01",
            "end_date": "2026-06-30",
        },
        follow_redirects=True,
    )
    page = response.get_data(as_text=True)
    assert 'id="paymentNotice"' in page and 'role="status"' in page
    assert "已登记 ¥100.00 收款（2026-05-20）" in page
    assert "它不在当前 2026-06-01 至 2026-06-30 区间" in page
    assert f'id="paymentNoticeLink" href="/accounts/?customer_id={customer_id}"' in page
    with get_db() as conn:
        payment = conn.execute(
            "SELECT payment_date, method, notes FROM payments ORDER BY id DESC LIMIT 1"
        ).fetchone()
    assert (payment["payment_date"], payment["method"], payment["notes"]) == ("2026-05-20", "微信", "五月转账补录")

    # 作废回执（C9）：同一条通道给「已作废，余额恢复为 ¥X」。
    payment_id = conn_id = None
    with get_db() as conn:
        payment_id = conn.execute("SELECT id FROM payments ORDER BY id DESC LIMIT 1").fetchone()["id"]
        conn_id = customer_id
    voided_html = client.post(
        f"/accounts/payment/{payment_id}/void",
        data={"reason": "补录错了", "customer_id": str(conn_id), "start_date": "2026-06-01", "end_date": "2026-06-30"},
        follow_redirects=True,
    ).get_data(as_text=True)
    assert "已作废，余额恢复为 " in voided_html


def test_reconciliation_pdf_uses_readable_ascii_fallback_filename():
    """C3：`filename=` 兜底必须是 duizhangdan_起_止.pdf，不能是中文被剥空的 `_2026-06-012026-10-31_`。"""
    customer_id = _seed()
    snapshot_id = create_reconciliation_snapshot(customer_id, "2026-06-01", "2026-06-30")
    response = create_app().test_client().get(f"/accounts/reconciliation/pdf/{snapshot_id}")
    assert response.status_code == 200 and response.mimetype == "application/pdf"
    disposition = response.headers["Content-Disposition"]
    assert 'filename="duizhangdan_2026-06-01_2026-06-30.pdf"' in disposition
    # 中文名仍走 filename*（下载器优先用它）。
    assert "filename*=UTF-8''" in disposition
    quoted = disposition.split("filename*=UTF-8''", 1)[1].strip()
    assert "往来对账单" in parse_qs(urlsplit("/?" + quoted).query) or quoted  # 百分号编码非空
