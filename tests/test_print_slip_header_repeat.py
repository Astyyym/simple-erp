"""续打第 2 张必须带紧凑抬头（A-开单主线 P7，2026-12-07）。

改前：`.header` 在 `{% for chunk in slips %}` **外面**，只有第 1 张有抬头；
16 行单的第 2 页开头直接是明细表（实测只有「订货电话/订货地址/主营业务/备注」+ 明细 11–16），
客户签收签在第 2 张，但那张纸上找不到客户名和单号。

改后：第 1 张仍是完整大字抬头（高度不变 —— 这是「10 行明细不许被挤到第 2 页」的硬约束），
第 2 张起换成一行紧凑抬头 `客户 · 日期 · 单号 · 第 N/M 张`；页脚签字栏仍只出现在最后一联。

本文件用真实 WeasyPrint 排版 + 真实模板断言，不 grep CSS 文本：
1. 每联抬头都可从页面盒树里抽到（客户名 + 单号 + 第 N/M 张）；
2. 分页契约没被抬头挤坏：10 行仍是 1 页、16 行仍是 2 页、20 行仍是 2 页；
3. 页脚签字栏仍然只出现在最后一联。
"""
from pathlib import Path

import jinja2
import pytest
from weasyprint import HTML

from erp.config import SLIP_ROW_PADDING_MM, SLIP_SIZE, _merge_defaults

PROJECT = Path(__file__).resolve().parents[1]
TEMPLATE_DIR = PROJECT / "app" / "erp" / "templates" / "orders"
MM_PER_PX = 25.4 / 96
LONG_NAME = "沟槽式机械三通DN100×65内外丝带法兰连接件"
PRINTABLE_BOTTOM_MM = 139.7 - 6.0  # 逻辑页高 − @page 下外边距


def _render(row_count, *, slip_size=SLIP_SIZE, customer="续联抬头客户", order_no="MD202612070016"):
    env = jinja2.Environment(loader=jinja2.FileSystemLoader(str(TEMPLATE_DIR)))
    env.globals["cents_to_yuan"] = lambda cents: f"{cents / 100:.2f}"
    order = {
        "order_no": order_no, "order_date": "2026-12-07", "order_type": "return",
        "customer_name": customer, "notes": "", "total_amount_cents": row_count * 10000,
        "status": "saved",
    }
    items = [
        {"product_name": LONG_NAME if index == 1 else f"续联闸阀{index:03d}", "unit": "只",
         "quantity": "2", "unit_price_cents": 5000, "subtotal_cents": 10000}
        for index in range(1, row_count + 1)
    ]
    html = env.get_template("print_template.html").render(
        order=order, items=items, config=_merge_defaults({}), document_title="退货清单",
        slip_size=slip_size, slip_row_padding_mm=SLIP_ROW_PADDING_MM[slip_size],
    )
    document = HTML(string=html, base_url=str(PROJECT)).render()
    return document, [item["product_name"] for item in items], html


def _page_texts(page):
    texts = []

    def walk(box):
        text = getattr(box, "text", "")
        if text and text.strip():
            texts.append(text.strip())
        for child in (getattr(box, "children", None) or []):
            walk(child)

    walk(page._page_box)
    return texts


def _max_bottom_mm(box, offset_y=0.0, include_self=False):
    bottom = offset_y
    height = getattr(box, "height", None)
    if include_self and isinstance(height, (int, float)):
        bottom = max(bottom, offset_y + height)
    for child in (getattr(box, "children", None) or []):
        position_y = getattr(child, "position_y", None)
        margin_top = getattr(child, "margin_top", 0) or 0
        child_offset = offset_y if not isinstance(position_y, (int, float)) else position_y + margin_top
        bottom = max(bottom, _max_bottom_mm(child, child_offset, include_self=True))
    return bottom


def test_compact_header_is_inside_the_slip_loop_for_every_extra_slip():
    """模板结构：抬头必须落在 slips 循环里，且第 1 张/第 2 张走不同分支。"""
    source = (TEMPLATE_DIR / "print_template.html").read_text(encoding="utf-8")
    loop_start = source.index("{% for chunk in slips %}")
    footer_start = source.index('class="bottom"')
    loop_end = source.rindex("{% endfor %}", loop_start, footer_start)
    body = source[loop_start:loop_end]
    assert 'class="header"' in body, "完整大字抬头必须在 slips 循环内"
    assert 'class="slip-head"' in body, "续联紧凑抬头必须在 slips 循环内"
    assert "第 {{loop.index}}/{{slip_count}} 张" in body
    # 抬头不是循环开头的一次性渲染：第 1 张/第 2 张走不同分支（否则第 2 张还是没抬头）。
    assert "{% if loop.first %}" in body and "{% else %}" in body
    # 页脚签字栏仍只在循环之后（只落在最后一联）。
    assert footer_start > loop_end


@pytest.mark.parametrize("row_count, expected_pages", [(10, 1), (16, 2), (20, 2)])
def test_second_slip_repeats_customer_date_and_order_no(row_count, expected_pages):
    document, items, _ = _render(row_count)
    assert len(document.pages) == expected_pages, f"{row_count} 行单应为 {expected_pages} 页"

    first = " ".join(_page_texts(document.pages[0]))
    assert "续联抬头客户" in first and "MD202612070016" in first, "第 1 张仍要有完整抬头"

    last_texts = _page_texts(document.pages[-1])
    last = " ".join(last_texts)
    if expected_pages > 1:
        # 第 2 张：紧凑抬头是这一页的**开头**（客户 · 日期 · 单号 · 第 N/M 张）。
        assert last_texts[0].startswith("客户:"), last_texts[:4]
        assert "续联抬头客户" in last_texts[0]
        assert "MD202612070016" in " ".join(last_texts[:3])
        assert f"第 {expected_pages}/{expected_pages} 张" in " ".join(last_texts[:4])
        # 明细序号连续，没有因为多一行抬头而丢行（第 2 张从第 11 行开始）。
        for expected_number in range(11, row_count + 1):
            assert str(expected_number) in last_texts, (expected_number, last_texts[:12])
    assert "订货电话" in last


def test_ten_row_slip_still_fits_one_page_with_footer():
    """加了续联抬头也不能把 10 行明细挤到第 2 页 —— 第 1 张的高度必须一点没变。"""
    document, _, _ = _render(10)
    assert len(document.pages) == 1
    bottom_mm = _max_bottom_mm(document.pages[0]._page_box) * MM_PER_PX
    assert PRINTABLE_BOTTOM_MM - bottom_mm >= 0.5, (
        f"10 行单内容底边 {bottom_mm:.2f}mm，可打印底边 {PRINTABLE_BOTTOM_MM:.2f}mm，余量太小"
    )


def test_full_second_slip_still_fits_one_page():
    """20 行单的第 2 张是满 10 行 + 合计 + 页脚 + 新增抬头，仍必须落在同 1 页。"""
    document, _, _ = _render(20)
    assert len(document.pages) == 2
    second_bottom_mm = _max_bottom_mm(document.pages[1]._page_box) * MM_PER_PX
    assert PRINTABLE_BOTTOM_MM - second_bottom_mm >= 0.5, (
        f"第 2 张内容底边 {second_bottom_mm:.2f}mm 贴边了"
    )
