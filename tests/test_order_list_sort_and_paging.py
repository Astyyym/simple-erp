"""单据管理列表：同一天排序（P4）、分页/跳页（X3）、常驻类型+状态、导出 Excel、非法参数。

2026-12-07 用户体验复盘（.alma/ux-review/A-开单主线.md P4 / X3）修复后的契约：

- P4：列表 SQL 是 `ORDER BY business_date DESC, id DESC`。改前带 `order_type`，
  而 `'return' < 'sale'` 是字母序 —— 同一天里退货单整体排在销售单前面，
  开单员刚开的那张销售单被压到第 9 行。
- X3：页码补齐首页/末页 + 跳页输入；「单据类型 / 单据状态」从折叠面板提到常驻条件行；
  列表动作条新增「导出 Excel」入口（/orders/export/sales.xlsx，按当前客户/日期筛选）。
- 非法参数：`page=abc` / `page=-3` / `start_date=2026-13-45` 回落默认值而不是 500；
  30 位超长单据 id 返回 404 而不是 500（SQLite INTEGER 溢出）。
"""
import re

from erp import create_app
from erp.db import init_db
from erp.services.accounting import create_customer, create_order_from_typed_rows, create_product


def _seed_order(customer_id, product_id, order_no, *, order_date, order_type="sale", status="saved",
                product_name="排序契约商品"):
    return create_order_from_typed_rows(
        customer_id,
        order_no,
        [{"product_id": product_id, "product_name": product_name, "unit": "个",
          "unit_price_yuan": "10", "quantity": "1"}],
        status=status,
        order_date=order_date,
        order_type=order_type,
    )


def _list_html(query_string=None):
    return create_app().test_client().get("/orders/", query_string=query_string or {}).get_data(as_text=True)


def _order_numbers(html):
    """按 DOM 顺序取列表里的单号（单号格带 `.order-no-cell` 类）。"""
    return re.findall(r'<td class="order-no-cell"[^>]*>([^<]+)</td>', html)


# --------------------------- P4：同一天按开单先后倒序 ---------------------------

def test_same_day_sale_opens_after_return_still_ranks_first():
    """同一天先开退货单、后开销售单：销售单 id 更大，必须排第一。

    改前 SQL 是 `ORDER BY business_date DESC, order_type, id DESC`，`'return' < 'sale'`
    会让后开的销售单排到退货单**后面**（实测被压到第 9 行）。
    """
    init_db()
    product_id = create_product("排序契约商品", "个")
    customer_id = create_customer("排序契约客户")
    _seed_order(customer_id, product_id, "MD202612070001", order_date="2026-12-07", order_type="return")
    sale_id = _seed_order(customer_id, product_id, "MD202612070002", order_date="2026-12-07", order_type="sale")

    html = _list_html({"start_date": "2026-12-07", "end_date": "2026-12-07"})
    numbers = _order_numbers(html)
    assert numbers[:2] == ["MD202612070002", "MD202612070001"], numbers
    # 首行确实是那张销售单（按 document_key 反查，不只看单号文本）。
    first_row = html.split("data-document-key=", 2)[1]
    assert first_row.split('"')[1] == f"sale:{sale_id}", first_row[:60]


def test_newest_document_of_the_day_is_first_row_even_across_types():
    """同一天多张单：首行必须是当天 id 最大的一张，而不是某个类型的第一张。"""
    init_db()
    product_id = create_product("排序契约商品二", "个")
    customer_id = create_customer("排序契约客户二")
    _seed_order(customer_id, product_id, "MD202612060001", order_date="2026-12-06", order_type="return")
    _seed_order(customer_id, product_id, "MD202612070001", order_date="2026-12-07", order_type="return")
    _seed_order(customer_id, product_id, "MD202612070002", order_date="2026-12-07", order_type="sale")
    newest = _seed_order(customer_id, product_id, "MD202612070003", order_date="2026-12-07", order_type="return")

    html = _list_html()
    numbers = _order_numbers(html)
    assert numbers[0] == "MD202612070003", numbers
    first_row = html.split("data-document-key=", 2)[1]
    assert first_row.split('"')[1] == f"return:{newest}", first_row[:60]


# --------------------------- X3：分页补首页/末页 + 跳页 ---------------------------

def _seed_many(count, prefix="MD20261101"):
    digits = "".join(ch for ch in prefix if ch.isdigit())
    order_date = f"{digits[0:4]}-{digits[4:6]}-{digits[6:8]}"
    product_id = create_product("分页契约商品", "个")
    customer_id = create_customer("分页契约客户")
    for index in range(count):
        _seed_order(customer_id, product_id, f"{prefix}{index + 1:04d}", order_date=order_date)


def test_pagination_offers_first_and_last_page_in_one_click():
    """页码窗口原本只有 3 个（1 2 3），到第 5 页要连点两次「下一页」。"""
    init_db()
    _seed_many(210)  # 每页 50 → 5 页（与复盘里的 206 条同一场景）
    html = _list_html()
    assert "第 1 / 5 页" in html
    # 首屏在第 1 页：「首页」是禁用态，「末页」是可点链接，且直达 page=5。
    assert 'aria-label="首页" aria-disabled="true"' in html
    last_match = re.search(r'<a class="page-link" data-inplace aria-label="末页" href="([^"]+)"', html)
    assert last_match, "末页必须是一步可达的链接"
    assert "page=5" in last_match.group(1)

    page3 = _list_html({"page": 3})
    assert "第 3 / 5 页" in page3
    first_match = re.search(r'<a class="page-link" data-inplace aria-label="首页" href="([^"]+)"', page3)
    last_match = re.search(r'<a class="page-link" data-inplace aria-label="末页" href="([^"]+)"', page3)
    assert first_match and "page=1" in first_match.group(1)
    assert last_match and "page=5" in last_match.group(1)

    page5 = _list_html({"page": 5})
    assert "第 5 / 5 页" in page5
    assert 'aria-label="末页" aria-disabled="true"' in page5


def test_pagination_has_jump_input_that_carries_current_filters():
    """跳页输入（`?page=` 已有）必须有；跳页是独立 GET 表单，筛选条件要由 hidden input 带走。"""
    init_db()
    _seed_many(120)  # 3 页
    html = _list_html({"order_type": ["sale"], "status": ["saved"], "customer": "分页契约客户"})
    jump_form = html.split('class="orders-jump', 1)[1].split("</form>", 1)[0]
    assert 'name="page"' in jump_form
    assert 'type="number"' in jump_form
    assert 'max="3"' in jump_form
    assert 'name="order_type" value="sale"' in jump_form
    assert 'name="status" value="saved"' in jump_form
    assert 'name="customer" value="分页契约客户"' in jump_form
    # 跳页走就地刷新：与页码链接同一套 data-inplace 机制，不整页重载。
    assert "data-inplace" in jump_form


# --------------------------- X3：类型/状态常驻 + 导出 Excel ---------------------------

def test_type_and_status_filters_are_always_visible_not_behind_advanced_panel():
    """类型/状态多选原先默认折叠在「高级筛选」里（aria-expanded=false、面板高 0）。"""
    init_db()
    html = _list_html()
    form = html.split('id="ordersFilterForm"', 1)[1].split("</form>", 1)[0]
    # 折叠开关与折叠面板都已经从本页撤掉（本页没有其它冷门条件需要折叠）。
    assert "data-filter-advanced-toggle" not in form
    assert 'class="filter-advanced-panel"' not in form
    # 条件是查询表单里的常驻块，且在动作条之前（`.filter-tier-conditions` 直接被 form 包着）。
    assert 'class="filter-tier-conditions"' in form
    conditions = form.split('class="filter-tier-conditions"', 1)[1].split('class="filter-actions"', 1)[0]
    for value in ("sale", "return", "purchase", "purchase_return"):
        assert f'id="orderType{value}"' in conditions
    for value in ("draft", "saved", "printed", "void"):
        assert f'id="orderStatus{value}"' in conditions


def test_list_actions_offer_excel_export_with_current_filters():
    """列表要一个「导出 Excel」入口，指向已有的 /orders/export/sales.xlsx。

    导出路由只认 customer 与日期参数（order_type 在导出端固定为 sale，status 不支持），
    所以前端同步 href 时必须把 order_type / status / page 去掉。
    """
    init_db()
    html = _list_html()
    form = html.split('id="ordersFilterForm"', 1)[1].split("</form>", 1)[0]
    actions = form.split('class="filter-actions"', 1)[1]
    assert 'id="exportSalesExcelBtn"' in actions
    assert "导出 Excel" in actions
    assert 'href="/orders/export/sales.xlsx"' in actions
    assert "['order_type', 'status', 'page', 'desktop_preview', 'return_to'].forEach" in html


# --------------------------- 非法参数：回落默认值 / 404 ---------------------------

def test_invalid_query_params_fall_back_instead_of_erroring():
    init_db()
    _seed_many(60)
    client = create_app().test_client()
    cases = {
        "?page=abc": "第 1 / 2 页",
        "?page=-3": "第 1 / 2 页",
        "?page=0": "第 1 / 2 页",
        "?page=9999": "第 2 / 2 页",
        "?start_date=2026-13-45&end_date=2026-13-45": "共",
        "?date_mode=year&year=abc": "共",
        "?date_mode=month&start_month_raw=2026-99": "共",
        "?order_type=bogus&status=bogus": "共",
    }
    for query, marker in cases.items():
        response = client.get("/orders/" + query)
        html = response.get_data(as_text=True)
        assert response.status_code == 200, (query, response.status_code)
        assert marker in html, query
        assert "Traceback" not in html


def test_overlong_document_id_returns_404_not_500():
    """`<int:order_id>` 会匹配任意长度数字，绑进 SQLite 时抛 OverflowError → 500。

    SQLite INTEGER 只有 64 位，超出必然不存在，所以入口处直接给「单据不存在」的 404。
    """
    init_db()
    client = create_app().test_client()
    huge = "9" * 30
    for url in (f"/orders/{huge}", f"/orders/{huge}/pdf", f"/orders/{huge}/edit", "/orders/0"):
        response = client.get(url)
        assert response.status_code == 404, (url, response.status_code)
