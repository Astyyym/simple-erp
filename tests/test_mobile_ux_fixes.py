"""手机只读端「读得更好用」的一批修复的回归测试（`.alma/ux-review/C-移动端与窄屏.md`）。

覆盖四类，每类都钉住一条**可测**的结论，不钉「代码里写了这行」：

1. **C2 首屏应收**：`/m/` 首屏必须出现「应收合计」与金额，金额与桌面账款页同一口径
   （正数余额求和），且窄条可点、落点是客户列表按欠款排序。
2. **A2 单据排序**：同一天多类单据按 `id` 倒序列，不再按类型名分组把退货顶到最前。
3. **C12/C13 配对**：没生成过码 ≠ 码过期（两句不同的话）；输错一位保留前 5 位、只清最后一位。
4. **C6/C7/C19 触摸目标**：搜索药丸/返回/日期面板的可点尺寸 ≥44px，且搜索有可点提交按钮。

浏览器里的**几何实测**（`getBoundingClientRect`、横向溢出）不在这里做 —— pytest 没有
真浏览器；这里读 CSS 声明做回归，真机数字见交付说明里的 CDP 实测记录。
"""
from __future__ import annotations

import re
from pathlib import Path

import pytest

from erp.db import get_db, init_db
from erp.mobile_app import create_mobile_app
from erp.services import accounting, mobile_pairing, readonly_queries
from mobile_fixtures import pair_client, seed_all

PROJECT_ROOT = Path(__file__).resolve().parents[1]
MOBILE_CSS = PROJECT_ROOT / "app" / "erp" / "static" / "css" / "mobile.css"


@pytest.fixture(autouse=True)
def clean_pairing_store():
    """每个用例都从「电脑上还没生成过码」开始（与 test_mobile_pairing.py 同一做法）。"""
    mobile_pairing.save_store(mobile_pairing._empty_store())
    mobile_pairing._last_seen_cache.clear()
    yield
    mobile_pairing.save_store(mobile_pairing._empty_store())
    mobile_pairing._last_seen_cache.clear()


@pytest.fixture()
def seeded():
    return seed_all()


@pytest.fixture()
def app():
    init_db()
    return create_mobile_app()


@pytest.fixture()
def paired_client(app):
    client = app.test_client()
    pair_client(client)
    return client


# ---------------------------------------------------------------------------
# C2：首屏「应收合计」
# ---------------------------------------------------------------------------

def test_today_first_screen_shows_receivable_total_matching_accounts(paired_client, seeded):
    """首屏必须有「应收」，金额 = 正数余额之和（桌面账款页页头同一个算式）。"""
    html = paired_client.get("/m/").get_data(as_text=True)
    assert "应收合计" in html, "首屏必须出现「应收合计」（要账是掏手机的第一动机）"

    with get_db() as conn:
        balances = accounting.customer_balance_map(conn)
    expected_cents = sum(value for value in balances.values() if value > 0)
    expected_debtors = sum(1 for value in balances.values() if value > 0)
    assert expected_cents > 0 and expected_debtors > 0, "seed 数据必须真的有欠款"

    from erp.utils.mobile_format import money_short

    assert money_short(expected_cents) in html
    assert f"{expected_debtors} 位客户欠款" in html
    # 窄条整条可点，落点是客户列表的欠款排序（不是首页自己、也不是只读的空页）
    assert 'href="/m/customers?sort=debt"' in html


def test_today_receivable_excludes_negative_balances(paired_client):
    """负余额（我欠对方）不计入应收 —— 否则「应收合计」会把两家互相抵消掉。"""
    init_db()
    owing = accounting.create_customer("欠我钱的客户", opening_balance_cents=50_000)
    accounting.create_customer("我欠他钱的客户", opening_balance_cents=-80_000)
    html = paired_client.get("/m/").get_data(as_text=True)
    assert "¥500" in html
    assert "¥-800" not in html and "-¥800" not in html
    assert "1 位客户欠款" in html
    assert owing  # 用掉变量，避免 lint 噪音（同时保证客户确实建出来了）


def test_mobile_pages_say_orders_are_created_on_the_desktop(paired_client):
    """C1：手机端没有开单入口，首屏与设置页都要写清「开单回电脑」。"""
    for path in ("/m/", "/m/settings"):
        html = paired_client.get(path).get_data(as_text=True)
        assert "开单请回电脑" in html, path
        assert "只能查账" in html, path


# ---------------------------------------------------------------------------
# A2：单据列表排序（与桌面端一致）
# ---------------------------------------------------------------------------

def test_document_list_orders_by_date_then_id_not_order_type(paired_client, seeded):
    """同一天的单据按 id 倒序（与桌面端 `routes/orders.py:432` 一致）。

    旧实现是 `ORDER BY business_date DESC, order_type, id DESC`，类型名排在 id 前面
    （purchase < purchase_return < return < sale），于是同一天的退货、拿货被整体顶到
    销售单前面 —— 手机列表第一条常常是一张几千元的退货。
    """
    # 在 seed 之后再加一张**销售单**：它的 id 比同一天的退货单更大，
    # 两种排序对「谁在前」给出的答案不同，这个用例才有鉴别力。
    late_sale_id = accounting.create_order_from_typed_rows(
        seeded["customer_id"],
        "MD202610170005",
        [
            {
                "product_id": seeded["product_id"],
                "product_name": "手机端测试商品 MFZ/ABC4",
                "unit": "具",
                "quantity": "1",
                "unit_price_yuan": "10",
            }
        ],
        status="saved",
        order_date=seeded["day"],
    )
    assert late_sale_id > seeded["return_id"], "前提：这张销售单比退货单更新"

    documents = readonly_queries.list_documents(
        start_date=seeded["day"], end_date=seeded["day"]
    )["documents"]
    assert len(documents) == 5
    # 新排序 = 「日期倒序 + id 倒序」，与桌面端 `routes/orders.py:432` 同一句。
    # 四类单据在四张表里，id 会跨表并列，所以只比较 (business_date, id) 序列非递增。
    keys = [(item["business_date"], item["id"]) for item in documents]
    assert keys == sorted(keys, reverse=True), keys
    # 旧排序下第一条一定是「拿货单」（类型名最小的 purchase），id 最大的销售单永远垫底；
    # 这条断言就是它与新排序的分水岭。
    assert documents[0]["order_type"] == "sale"
    assert documents[0]["id"] == late_sale_id


# ---------------------------------------------------------------------------
# C12/C13：配对文案与重输体验
# ---------------------------------------------------------------------------

def _submit_pair(client, code: str):
    """按真实页面提交：6 个 `digit*` 格 + JS 收集出来的隐藏 `code`。"""
    payload = {f"digit{index}": digit for index, digit in enumerate(code)}
    payload["code"] = code
    return client.post("/m/pair", data=payload)


def test_pair_without_any_generated_code_says_generate_on_desktop(app):
    """C12：从没生成过码时不能回「已过期」—— 用户手里根本没有码。"""
    client = app.test_client()
    response = _submit_pair(client, "123456")
    assert response.status_code == 400
    body = response.get_data(as_text=True)
    assert "电脑上还没有生成配对码" in body
    assert "生成配对码" in body and "手机访问" in body
    assert "过期" not in body


def test_pair_expired_code_tells_the_ttl(app):
    """C12：真过期是另一句话，并说清有效期 2 分钟。"""
    client = app.test_client()
    code, error = mobile_pairing.generate_pair_code()
    assert error == ""

    store = mobile_pairing.load_store()
    store["code"]["expires_at"] = "2000-01-01T00:00:00"
    mobile_pairing.save_store(store)

    response = _submit_pair(client, code)
    assert response.status_code == 400
    body = response.get_data(as_text=True)
    assert "这个码已过期（有效期 2 分钟）" in body
    assert "电脑上还没有生成配对码" not in body


def test_pair_wrong_code_keeps_first_five_digits(app):
    """C13：输错一位不清空 6 位，保留前 5 位、只清最后一位。"""
    client = app.test_client()
    code, error = mobile_pairing.generate_pair_code()
    assert error == ""
    wrong = code[:5] + str((int(code[5]) + 1) % 10)

    response = _submit_pair(client, wrong)
    assert response.status_code == 400
    body = response.get_data(as_text=True)
    assert "配对码不正确" in body

    prefill = re.findall(r'name="digit(\d)"\s+value="(\d*)"', body)
    values = {int(index): value for index, value in prefill}
    assert len(values) == 6, prefill
    assert [values[index] for index in range(5)] == list(wrong[:5])
    assert values[5] == "", "第 6 位必须被清空，等用户改它"


def test_pair_wrong_code_ignores_hidden_field_when_js_is_off(app):
    """没有 JS 时隐藏 `code` 永远是空的，6 个格子才是真数据（配对页必须无脚本可用）。"""
    client = app.test_client()
    code, error = mobile_pairing.generate_pair_code()
    assert error == ""
    payload = {f"digit{index}": digit for index, digit in enumerate(code)}  # 不带 code
    response = client.post("/m/pair", data=payload)
    assert response.status_code == 302, response.get_data(as_text=True)
    assert mobile_pairing.device_count() == 1


# ---------------------------------------------------------------------------
# C6/C7/C19：触摸目标与可点提交按钮（CSS 声明级回归）
# ---------------------------------------------------------------------------

def _rule(selector: str) -> str:
    """取 mobile.css 里某条规则的声明块原文（只为读尺寸，不做 CSS 解析）。"""
    text = MOBILE_CSS.read_text(encoding="utf-8")
    match = re.search(rf"(?m)^{re.escape(selector)}\s*\{{(.*?)\}}", text, re.S)
    assert match, f"mobile.css 里找不到规则：{selector}"
    return match.group(1)


def _px(declarations: str, prop: str) -> int:
    match = re.search(rf"{re.escape(prop)}\s*:\s*(\d+)px", declarations)
    assert match, f"规则里没有 {prop}：{declarations}"
    return int(match.group(1))


def test_mobile_touch_targets_are_at_least_44px():
    """C6/C7：报告里点名的 8 处 <44px 全部拉起（≥44 才算达标）。"""
    assert _px(_rule(".search"), "min-height") >= 44
    assert _px(_rule(".search input"), "min-height") >= 44
    assert _px(_rule(".search .go"), "width") >= 44
    assert _px(_rule(".search .go"), "height") >= 44
    assert _px(_rule(".hd .back"), "width") >= 44
    assert _px(_rule(".hd .back"), "height") >= 44
    assert _px(_rule(".date-btn"), "min-height") >= 44
    assert _px(_rule(".sheet-x"), "width") >= 44
    assert _px(_rule(".sheet-x"), "height") >= 44
    assert _px(_rule(".quick-row button"), "min-height") >= 44
    assert _px(_rule(".pick-grid .pick-cell"), "min-height") >= 44
    assert _px(_rule(".pick-years .pick-cell"), "min-height") >= 44


def test_search_pill_has_a_real_submit_button(paired_client):
    """C19：纯 `<form>` 靠软键盘回车，页面上必须有能点的搜索按钮。"""
    for path in ("/m/customers", "/m/products"):
        html = paired_client.get(path).get_data(as_text=True)
        assert 'class="go" type="submit"' in html, path
        assert 'aria-label="搜索' in html, path


# ---------------------------------------------------------------------------
# C8/C9：返回带筛选、客户详情的历史单据可点
# ---------------------------------------------------------------------------

def test_detail_back_link_keeps_list_filters(paired_client, seeded):
    """C8：从「按客户筛过的单据列表」点进详情，返回链接带着同一个 query。"""
    listing = f"/m/orders?customer_id={seeded['customer_id']}&date_mode=all&order_type=sale"
    html = paired_client.get(listing).get_data(as_text=True)
    detail_url = re.search(r'href="(/m/orders/sale/\d+\?back=[^"]+)"', html)
    assert detail_url, "单据行必须把来源 URL 带进详情页"

    detail = paired_client.get(detail_url.group(1).replace("&amp;", "&"))
    back = re.search(r'<a class="back" href="([^"]+)"', detail.get_data(as_text=True))
    assert back, "详情页必须有返回键"
    back_href = back.group(1).replace("&amp;", "&")
    assert f"customer_id={seeded['customer_id']}" in back_href
    assert "date_mode=all" in back_href
    assert "order_type=sale" in back_href


def test_detail_back_link_rejects_offsite_url(paired_client, seeded):
    """返回参数是用户可控的 query，站外地址必须退回默认（不做开放重定向）。"""
    html = paired_client.get(
        f"/m/orders/sale/{seeded['sale_id']}?back=https://evil.example/x"
    ).get_data(as_text=True)
    back = re.search(r'<a class="back" href="([^"]+)"', html)
    assert back and back.group(1) == "/m/orders"


def test_customer_detail_history_documents_are_links(paired_client, seeded):
    """C9：客户详情的历史单据行可以点进只读单据详情，并带回客户详情这一页。"""
    html = paired_client.get(f"/m/customers/{seeded['customer_id']}").get_data(as_text=True)
    links = re.findall(r'href="(/m/orders/(?:sale|return|purchase|purchase_return)/\d+\?back=[^"]+)"', html)
    assert links, "历史单据必须是链接，不能是 <div>"
    detail = paired_client.get(links[0].replace("&amp;", "&"))
    assert detail.status_code == 200
    assert "只读页：不提供编辑、作废、删除入口" in detail.get_data(as_text=True)


# ---------------------------------------------------------------------------
# C14：改名「查价」
# ---------------------------------------------------------------------------

def test_products_tab_and_page_are_renamed_to_price_lookup(paired_client):
    html = paired_client.get("/m/products").get_data(as_text=True)
    assert "查价" in html
    assert "<title>查价" in html
    # 副标题保留说明（别把「点进去看每个客户的专属价」一起删掉）
    assert "点进去看每个客户的专属价" in html
    # 底部 tab 也不再叫「商品价」
    assert ">商品价<" not in html
