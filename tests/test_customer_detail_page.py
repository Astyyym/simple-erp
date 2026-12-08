"""客户详情页（`GET /customers/<id>`）：B14/C11「客户列表点名字点不动」的验收契约。

四条钉子：
1. 详情页的「当前余额」与账款页 `#currentBalance` **字面相同**（同一个 accounting 函数）；
2. 最近单据最多 5 行、每行是真链接（可点进只读单据详情），且按业务日期倒序；
3. 专属价区给条数与商品/单价；没有专属价时给一句人话说明；
4. 客户不存在 / 已删除 / 超长 id（SQLite 64 位溢出）都是 404 中文页，不是 500。
"""
from __future__ import annotations

import re

from erp import create_app
from erp.db import get_db, init_db
from erp.services import accounting


def _text_of_element(html: str, element_id: str) -> str:
    """取 `id="x"` 那个元素的直接文本（这些元素里只有纯文本，没有嵌套标签）。"""
    match = re.search(rf'id="{re.escape(element_id)}"[^>]*>([^<]*)<', html)
    assert match is not None, f"页面里没有 #{element_id}"
    return match.group(1).strip()


def _seed_customer_with_ledger() -> int:
    """期初 1000 + 销售 2000 − 收款 500 = 2500（分单位 250000）。"""
    init_db()
    customer_id = accounting.create_customer(
        "详情页欠款客户", phone="13800001111", address="测试路 1 号",
        opening_balance_cents=100000,
    )
    product_id = accounting.create_product("详情页商品", "个")
    accounting.create_order_from_typed_rows(
        customer_id,
        "MD202611010001",
        [{"product_id": product_id, "product_name": "详情页商品", "unit": "个",
          "unit_price_yuan": "2000", "quantity": "1"}],
        status="saved",
        order_date="2026-11-01",
    )
    accounting.add_payment(customer_id, 50000, payment_date="2026-11-02", method="现金", notes="详情页收款")
    return customer_id


def test_customer_detail_balance_matches_accounts_page():
    """详情页「当前余额」必须等于账款页 `#currentBalance`（两页同一个加减法，字面可比）。"""
    customer_id = _seed_customer_with_ledger()
    client = create_app().test_client()

    detail = client.get(f"/customers/{customer_id}")
    assert detail.status_code == 200
    detail_html = detail.get_data(as_text=True)
    detail_balance = _text_of_element(detail_html, "customerCurrentBalance")

    accounts_html = client.get(f"/accounts/?customer_id={customer_id}").get_data(as_text=True)
    accounts_balance = _text_of_element(accounts_html, "currentBalance")

    assert detail_balance == accounts_balance
    # 期初 1000.00 + 销售 2000.00 − 收款 500.00 = 2500.00（正数 = 对方欠我）
    assert detail_balance == "¥2500.00", detail_balance
    assert _text_of_element(detail_html, "customerOpeningBalance") == "¥1000.00"


def test_customer_detail_recent_documents_are_clickable_and_capped_at_five():
    """最近单据只列 5 张、按业务日期倒序，并且每行都能点进该单据的只读详情。"""
    init_db()
    customer_id = accounting.create_customer("详情页多单客户")
    product_id = accounting.create_product("多单商品", "个")
    order_ids: list[int] = []
    for index in range(6):
        order_id = accounting.create_order_from_typed_rows(
            customer_id,
            f"MD20261102{index:04d}",
            [{"product_id": product_id, "product_name": "多单商品", "unit": "个",
              "unit_price_yuan": "100", "quantity": "1"}],
            status="saved",
            order_date=f"2026-11-{2 + index:02d}",
        )
        order_ids.append(order_id)

    html = create_app().test_client().get(f"/customers/{customer_id}").get_data(as_text=True)
    documents_block = html.split('id="customerDocuments"', 1)[1].split('id="customerPrice', 1)[0]
    hrefs = re.findall(r'href="(/orders/\d+)"', documents_block)

    assert len(hrefs) == 5, hrefs
    # 最新一张（日期最大）排第一行 —— 同一天里按 id 倒序，不按类型名分组。
    assert hrefs[0] == f"/orders/{order_ids[-1]}", hrefs
    assert hrefs[-1] == f"/orders/{order_ids[1]}", hrefs
    # 点进去的那一页真的是该客户的单据（不是 404 / 不是别人的单）。
    detail_page = create_app().test_client().get(hrefs[0])
    assert detail_page.status_code == 200
    assert "详情页多单客户" in detail_page.get_data(as_text=True)
    # 「累计单据数」= 全部 6 张，页面只列最近 5 张时要说清这一点。
    assert _text_of_element(html, "customerDocumentCount") == "6"
    assert "只列最近 5 张" in html


def test_customer_detail_lists_customer_prices_or_says_there_are_none():
    """专属价：有就给条数与单价，没有就给「手输价格会自动记下来」的说明。"""
    init_db()
    client = create_app().test_client()
    priced = accounting.create_customer("详情页有专属价客户")
    plain = accounting.create_customer("详情页无专属价客户")
    product_id = accounting.create_product("专属价商品甲", "件")
    accounting.set_customer_price(priced, product_id, 88800)

    html = client.get(f"/customers/{priced}").get_data(as_text=True)
    assert _text_of_element(html, "customerPriceCount") == "共 1 条"
    assert "专属价商品甲" in html
    assert "¥888.00" in html

    empty_html = client.get(f"/customers/{plain}").get_data(as_text=True)
    assert "这个客户还没有专属价，开单时手输的价格会自动记下来" in empty_html
    assert _text_of_element(empty_html, "customerPriceCount") == "共 0 条"


def test_customer_detail_missing_or_overlong_id_returns_404_not_500():
    """不存在 / 已删除 / 30 位 id 都是 404 中文页。

    `<int:customer_id>` 会匹配任意长度数字，30 位整数绑进 SQLite 时抛 OverflowError；
    SQLite INTEGER 只有 64 位，超出必然不存在，所以入口处直接给「客户不存在」的 404。
    """
    init_db()
    client = create_app().test_client()
    huge = "9" * 30
    for url in ("/customers/999999", f"/customers/{huge}", "/customers/0", f"/customers/{huge}/edit"):
        response = client.get(url)
        assert response.status_code == 404, (url, response.status_code)
        body = response.get_data(as_text=True)
        assert "客户不存在" in body or "页面不存在" in body, url
        assert "Traceback" not in body, url

    # 软删除（回收站）的客户同样 404，不是 200 半截页面。
    deleted = accounting.create_customer("详情页已删除客户")
    with get_db() as conn:
        conn.execute("UPDATE customers SET deleted_at=CURRENT_TIMESTAMP WHERE id=?", (deleted,))
    assert client.get(f"/customers/{deleted}").status_code == 404


def test_customer_detail_without_documents_says_so_instead_of_showing_an_empty_table():
    """一张单据都没有的客户：给「还没有单据」，不留一个空表体（空表看起来像页坏了）。"""
    init_db()
    customer_id = accounting.create_customer("详情页零单据客户")
    html = create_app().test_client().get(f"/customers/{customer_id}").get_data(as_text=True)
    assert _text_of_element(html, "customerDocumentCount") == "0"
    assert "还没有单据" in html
    assert 'id="customerDocuments"' not in html
    assert _text_of_element(html, "customerCurrentBalance") == "¥0.00"


def test_customer_list_name_is_a_link_to_the_detail_page():
    """列表名称列可点（保留 title 全名），列宽与行操作不变。"""
    init_db()
    customer_id = accounting.create_customer("列表点名客户", phone="13900002222")
    html = create_app().test_client().get("/customers/").get_data(as_text=True)
    assert (
        f'<a class="customer-name-link" href="/customers/{customer_id}" title="列表点名客户">列表点名客户</a>'
        in html
    )
    # 原有行操作与删除确认脚本必须还在（这次只改名称列）。
    assert f'href="/customers/{customer_id}/edit"' in html
    assert "ajax-delete-form" in html
