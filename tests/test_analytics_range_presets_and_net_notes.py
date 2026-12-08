"""数据分析页 2026-12-08 评审遗留项：常用区间预设、单月趋势提示、两个净额的口径注解与差额行。

三条需求各自钉一个测试：
1. 查询行四个预设（本月 / 上月 / 近半年 / 今年）= 带 start_date / end_date 的真链接，
   保留其余筛选，当前区间高亮；
2. 区间只有 1 个月时，「月度趋势」旁有一句提示 + 一个「近半年」按钮，换到近半年后消失；
3. 「净销售额」「流水净额」各带行列式口径注解，两者不等时另给一行差额（数字 = 流水净额 − 净销售额）。
"""
import re
from datetime import date, timedelta
from html import unescape
from urllib.parse import parse_qs, urlsplit

from erp import create_app
from erp.db import get_db, init_db
from erp.services import purchase_returns
from erp.services.accounting import (
    create_customer,
    create_order_from_typed_rows,
    create_product,
    create_return_order_from_source,
)
from erp.services.analytics import summarize_analytics
from erp.services.purchases import create_purchase_order

PRESET_KEYS = ("this_month", "last_month", "last_6_months", "this_year")
PRESET_LABELS = {"this_month": "本月", "last_month": "上月",
                 "last_6_months": "近半年", "this_year": "今年"}


# ---------------------------------------------------------------- helpers

def _expected_presets() -> dict[str, tuple[date, date]]:
    """按需求原话独立算一遍（不与实现共用代码，避免「自己跟自己对齐」）。

    - 本月 = 1 日 → 今天（与页面默认区间同口径，默认打开时必须是它高亮）；
    - 上月 = 上月 1 日 → 上月最后一天；
    - 近半年 = 含本月在内往前 6 个月的 1 日 → 今天；
    - 今年 = 今年 1 月 1 日 → 今天。
    """
    today = date.today()
    last_month_end = today.replace(day=1) - timedelta(days=1)
    first_days = []
    for back in range(6):
        year, month = today.year, today.month - back
        while month < 1:
            month += 12
            year -= 1
        first_days.append(date(year, month, 1))
    return {
        "this_month": (today.replace(day=1), today),
        "last_month": (last_month_end.replace(day=1), last_month_end),
        "last_6_months": (min(first_days), today),
        "this_year": (date(today.year, 1, 1), today),
    }


def _preset_links(html: str) -> dict[str, dict]:
    """从页面里取出查询行的四个预设链接：{key: {href, label, tag}}。

    只认带 `data-start-date` 的那颗：趋势提示里的「近半年」按钮同样是
    `data-range-preset="last_6_months"`，但它不是查询行的预设按钮，不能顶替掉。
    """
    links: dict[str, dict] = {}
    for match in re.finditer(
        r'<a [^>]*data-range-preset="([a-z_0-9]+)"[^>]*data-start-date="[^"]*"'
        r'[^>]*?href="([^"]+)"[^>]*>([^<]*)</a>', html
    ):
        links[match.group(1)] = {
            "tag": unescape(match.group(0)),
            "href": unescape(match.group(2)),
            "label": match.group(3).strip(),
        }
    return links


def _query(href: str) -> dict[str, list[str]]:
    return parse_qs(urlsplit(href).query)


def _seed_sale(customer_id: int, product_id: int, order_no: str, day: str,
               quantity: str = "1", price: str = "100") -> int:
    return create_order_from_typed_rows(
        customer_id,
        order_no,
        [{"product_id": product_id, "product_name": "预设商品", "unit": "个",
          "quantity": quantity, "unit_price_yuan": price}],
        status="saved",
        order_date=day,
    )


# ---------------------------------------------------------------- 1. 常用区间预设

def test_analytics_range_presets_are_links_with_dates_and_highlight_current_range():
    init_db()
    customer = create_customer("预设客户")
    product = create_product("预设商品", "个")
    today = date.today().isoformat()
    _seed_sale(customer, product, "MD202612080001", today)

    client = create_app().test_client()
    # 带其余筛选打开：预设链接必须把它们原样带走，而不是变成「重置」。
    html = client.get(
        "/analytics/",
        query_string={"customer_id": customer, "product_name": "预设商品",
                      "metric": "amount", "document_type": "sale"},
    ).get_data(as_text=True)

    links = _preset_links(html)
    assert set(links) == set(PRESET_KEYS), links
    assert [links[key]["label"] for key in PRESET_KEYS] == [PRESET_LABELS[key] for key in PRESET_KEYS]

    expected = _expected_presets()
    for key in PRESET_KEYS:
        query = _query(links[key]["href"])
        assert query["start_date"] == [expected[key][0].isoformat()], (key, query)
        assert query["end_date"] == [expected[key][1].isoformat()], (key, query)
        # 预设一律按「按日到日」走，其余筛选（客户 / 商品 / 订单类型 / 指标）跟着走。
        assert query["date_mode"] == ["range"], (key, query)
        assert query["customer_id"] == [str(customer)], (key, query)
        assert query["product_name"] == ["预设商品"], (key, query)
        assert query["document_type"] == ["sale"], (key, query)
        assert query["metric"] == ["amount"], (key, query)
        # 不带按月/按年的旧值，也不带旧的热力图选中日（换区间后必然越界 → 400）。
        assert "year" not in query and "start_month_raw" not in query and "end_month_raw" not in query
        assert "day" not in query

    # 默认区间就是「本月」：恰好一个预设有填充色 + aria-current，其余是描边按钮。
    assert "btn-primary" in links["this_month"]["tag"]
    assert 'aria-current="true"' in links["this_month"]["tag"]
    assert sum("btn-primary" in links[key]["tag"] for key in PRESET_KEYS) == 1
    assert "btn-outline-secondary" in links["last_6_months"]["tag"]

    # 真按钮真链接：点「近半年」后区间真的换了，且高亮跟着移到近半年。
    half_year = client.get(links["last_6_months"]["href"])
    assert half_year.status_code == 200
    half_year_html = half_year.get_data(as_text=True)
    half_year_links = _preset_links(half_year_html)
    assert "btn-primary" in half_year_links["last_6_months"]["tag"]
    assert "btn-primary" not in half_year_links["this_month"]["tag"]
    # 换区间后客户 / 商品筛选仍在（没有被链接丢掉）。
    assert 'id="customerFilter" name="customer_id" value="' + str(customer) + '"' in half_year_html
    assert 'id="productFilter" name="product_name" value="预设商品"' in half_year_html


# ---------------------------------------------------------------- 2. 单月趋势提示

def test_analytics_trend_hint_shows_only_for_single_month_scope():
    init_db()
    customer = create_customer("单月提示客户")
    product = create_product("预设商品", "个")
    today = date.today()
    # 两个月的数据：近半年区间里趋势该有 ≥ 2 根柱，单月区间只有 1 个月。
    _seed_sale(customer, product, "MD202612080002", today.isoformat())
    _seed_sale(customer, product, "MD202612080003",
               (today - timedelta(days=60)).isoformat())

    client = create_app().test_client()
    default_html = client.get("/analytics/").get_data(as_text=True)
    assert 'id="monthlyTrendHint"' in default_html
    assert "当前区间只有 1 个月，趋势看不出变化 —— 试试" in default_html
    # 提示里必须是真按钮（链到近半年），不是纯文字。
    hint_block = re.search(r'<p[^>]*id="monthlyTrendHint".*?</p>', default_html, re.S).group(0)
    assert "analytics-range-presets" not in hint_block
    assert 'data-range-preset="last_6_months"' in hint_block
    assert "近半年</a>" in hint_block
    # 提示里的按钮点下去就是「近半年」区间（与查询行那颗走同一个 URL）。
    hint_href = unescape(re.search(r'href="([^"]+)"', hint_block).group(1))
    assert hint_href == _preset_links(default_html)["last_6_months"]["href"]
    assert re.search(r"共 1 个月", default_html), "默认区间应只有 1 个月的趋势柱"

    half_year_url = _preset_links(default_html)["last_6_months"]["href"]
    half_year_html = client.get(half_year_url).get_data(as_text=True)
    assert "当前区间只有 1 个月" not in half_year_html
    assert 'id="monthlyTrendHint"' not in half_year_html
    months = int(re.search(r"共 (\d+) 个月", half_year_html).group(1))
    assert months >= 2, months


# ---------------------------------------------------------------- 3. 两个净额的口径注解

def test_analytics_net_amount_cards_explain_both_formulas_without_touching_four_card_copy():
    init_db()
    customer = create_customer("口径注解客户")
    product = create_product("预设商品", "个")
    today = date.today().isoformat()
    _seed_sale(customer, product, "MD202612080004", today)

    html = create_app().test_client().get("/analytics/").get_data(as_text=True)

    # 两个净额各一行行列式；文案就是需求里那句，不许含糊。
    assert ('<div class="help analytics-net-formula" id="netSalesFormula">'
            "= 销售 − 退货（只算销售/退货两类）</div>") in html
    assert ('<div class="help analytics-net-formula" id="netFlowFormula">'
            "= 四类相抵：销售 + 退拿货 − 退货 − 拿货（含拿货，所以和净销售额不同）</div>") in html
    # 注解挂在「净销售额」「流水净额」两张卡里，四类卡片原有说明一字未动。
    net_sales_card = re.search(r'<div class="analytics-card analytics-card-net">.*?净销售额.*?</div></div>', html, re.S).group(0)
    assert "netSalesFormula" in net_sales_card and "销售 − 退货</div>" in net_sales_card
    flow_card = re.search(r'<div class="analytics-card analytics-card-net"><div class="label">流水净额.*?净销售额不同）</div></div>', html, re.S).group(0)
    assert "netFlowFormula" in flow_card
    assert "销售 + / 退货 − / 拿货 − / 退拿货 +" in flow_card
    for label in ("销售金额", "退货金额", "拿货金额", "退拿货金额"):
        assert label in html, label


def test_analytics_new_copy_stays_visible_when_ui_hints_are_switched_off():
    """「界面说明文字」关掉时（用户当前就是关的）这三样也不许消失。

    `html[data-ui-hints="off"] [data-ui-hint]{display:none!important}` 会隐藏所有带
    `data-ui-hint` 的元素。预设按钮、单月提示、两个净额的行列式都是这次要交付的内容本身，
    不是可选帮助文字 —— 一旦挂上 data-ui-hint，用户在默认配置下看到的还是原样。
    """
    from erp.config import load_config, save_config

    init_db()
    customer = create_customer("说明开关客户")
    product = create_product("开关商品", "个")
    today = date.today().isoformat()
    _seed_sale(customer, product, "MD202612080008", today)
    create_purchase_order(
        "NH202612080002", today,
        [{"product_id": product, "quantity": "2", "unit_cost_yuan": "10"}],
        customer_id=customer, request_key="hints-off-purchase",
    )
    save_config({"ui_show_hints": False}, base=load_config())

    html = create_app().test_client().get("/analytics/").get_data(as_text=True)
    assert 'data-ui-hints="off"' in html
    for element_id in ("netSalesFormula", "netFlowFormula", "netAmountsGap", "monthlyTrendHint"):
        tag = re.search(r'<[^>]*\bid="' + element_id + r'"[^>]*>', html)
        assert tag is not None, element_id
        assert "data-ui-hint" not in tag.group(0), element_id
    assert 'data-range-preset="this_month"' in html


def test_analytics_net_amount_gap_line_equals_flow_net_minus_net_sales():
    """差额行：数字必须等于「流水净额 − 净销售额」，拿货/退拿货部分来自既有字段。"""
    init_db()
    customer = create_customer("差额客户")
    product = create_product("预设商品", "个")
    today = date.today().isoformat()
    sale_id = _seed_sale(customer, product, "MD202612080005", today)
    with get_db() as conn:
        sale_item = conn.execute("SELECT id FROM order_items WHERE order_id=?", (sale_id,)).fetchone()["id"]
    # 销售 100、退 20、拿货 30、退拿货 10：四类都有，两个净额必然不等。
    create_return_order_from_source(
        customer, "MD202612080006", sale_id,
        [{"source_item_id": sale_item, "quantity": "0.2"}],
        status="saved", order_date=today,
    )
    purchase = create_purchase_order(
        "NH202612080001", today,
        [{"product_id": product, "quantity": "3", "unit_cost_yuan": "10"}],
        customer_id=customer, request_key="net-gap-purchase",
    )
    with get_db() as conn:
        purchase_item = conn.execute(
            "SELECT id FROM purchase_order_items WHERE purchase_order_id=?", (purchase["order_id"],)
        ).fetchone()["id"]
    purchase_returns.create(
        customer_id=customer, source_order_id=purchase["order_id"], business_date=today,
        items=[{"source_item_id": purchase_item, "quantity": "1"}],
        request_key="net-gap-purchase-return",
    )

    result = summarize_analytics(start_date=today, end_date=today)
    flow = result["flow_totals"]
    net_sales_cents = result["summary"]["net_sales_amount_cents"]
    assert net_sales_cents == 10000 - 2000
    assert flow["purchase_amount_cents"] == 3000 and flow["purchase_return_amount_cents"] == 1000
    # 差额与拿货净贡献都直接出自既有字段，不引入新口径。
    assert flow["purchase_net_cents"] == 1000 - 3000 == -2000
    assert flow["net_sales_gap_cents"] == flow["net_flow_cents"] - net_sales_cents
    assert flow["net_sales_gap_cents"] != 0
    # 回归钉子：退货单 total_amount_cents 本身就是负数，流水侧不能再乘 -1。
    # 销售 100 − 退货 20 − 拿货 30 + 退拿货 10 = 60（元），旧实现在这里会给出 100。
    assert flow["net_flow_cents"] == 10000 - 2000 - 3000 + 1000

    html = create_app().test_client().get(
        "/analytics/", query_string={"start_date": today, "end_date": today}
    ).get_data(as_text=True)
    gap_line = re.search(r'<p[^>]*id="netAmountsGap".*?</p>', html, re.S).group(0)
    gap_text = re.sub(r"<[^>]+>", "", gap_line)
    # 需求里那句：两者相差 ¥X，差额来自拿货/退拿货 ¥Y。金额带符号（负数印 −¥）。
    def signed(cents: int) -> str:
        return f"−¥{abs(cents) / 100:.2f}" if cents < 0 else f"¥{cents / 100:.2f}"

    assert (
        f"两者相差 {signed(flow['net_sales_gap_cents'])}，"
        f"差额来自拿货/退拿货 {signed(flow['purchase_net_cents'])}。" in gap_text
    )
    # 退货单金额本身是负数，流水侧 sign 取 +1 之后，差额恒等于拿货/退拿货净贡献，
    # 不再出现"另有 ¥Z 与退货单据在流水里的计入方式有关"这句残差说明。
    assert flow["net_sales_gap_cents"] == flow["purchase_net_cents"]
    assert "另有" not in gap_text

    # 两张卡数字与差额行自洽：流水净额 − 净销售额 = 差额行开头那个数。
    assert f"¥{abs(flow['net_flow_cents']) / 100:.2f}" in html
    assert f"¥{net_sales_cents / 100:.2f}" in html

    # 两边相等时不出这行（另一位客户只有销售，没有拿货/退货）。
    only_customer = create_customer("无差额客户")
    only_product = create_product("无差额商品", "个")
    _seed_sale(only_customer, only_product, "MD202612080007", today)
    equal = summarize_analytics(start_date=today, end_date=today, customer_id=only_customer)
    assert equal["flow_totals"]["net_sales_gap_cents"] == 0
    equal_html = create_app().test_client().get(
        "/analytics/", query_string={"start_date": today, "end_date": today,
                                    "customer_id": only_customer}
    ).get_data(as_text=True)
    assert 'id="netAmountsGap"' not in equal_html
    assert "两者相差" not in equal_html
    # 只有销售时两个净额本来就相等：注解仍在，差额行不出现。
    assert "netFlowFormula" in equal_html
