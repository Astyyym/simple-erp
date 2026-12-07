"""工作台「应收合计」卡 + 空库首启引导 + 外壳窄屏折叠（2026-12-08）。

对应 `.alma/ux-review/B-账款与资料.md` B9 与 `D-首启与边界.md` C1/C2/C3/P4：

- 首页原来一个「欠款 / 应收 / 余额」都没有，而库里 12 家欠款合计 ¥16,796.79；
- 空库首屏只有五个 ¥0.00 和一段**不可点**的纯文本步骤，没有任何「下一步」；
- 首跑提示不改店名就永远关不掉；
- ≤1200 侧栏 280px 占 27%，正文被挤；纯键盘开单要 Tab 14 次穿过导航。

这些用例都按**渲染出来的 DOM / CSS 文本**断言，不复制一份与实现漂移的逻辑。
"""
from html.parser import HTMLParser

from erp import create_app
from erp.config import load_config
from erp.db import init_db
from erp.services.accounting import (
    add_payment,
    create_customer,
    create_order_from_typed_rows,
    customer_balance_map,
)
from erp.utils.money import cents_to_yuan


class AnchorCollector(HTMLParser):
    """收集一段 HTML 里的 <a>（href / class / 文本），用来核对链接去向。"""

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.links = []
        self._current = None

    def handle_starttag(self, tag, attrs):
        if tag != "a":
            return
        attributes = dict(attrs)
        self._current = {"href": attributes.get("href", ""), "class": attributes.get("class", ""), "text": ""}
        self.links.append(self._current)

    def handle_endtag(self, tag):
        if tag == "a":
            self._current = None

    def handle_data(self, data):
        if self._current is not None:
            self._current["text"] += data


def _anchors(html: str) -> list[dict]:
    parser = AnchorCollector()
    parser.feed(html)
    return parser.links


def _index_html() -> str:
    response = create_app().test_client().get("/")
    assert response.status_code == 200
    return response.get_data(as_text=True)


def _seed_receivables() -> dict[str, int]:
    """两家欠我钱 + 一家「我先收过钱」（余额为负，不该进应收）。

    德邦：期初 6,000.00 + 一张 229.80 的销售单 = 6,229.80（与评审实测同一量级，首页要能一眼看到）。
    晨光：期初 4,588.14。
    预付户：只收了 1,000.00 的款，没有单据 → 余额 −1,000.00（我欠对方）。
    """
    init_db()
    debang = create_customer("德邦物流园区", opening_balance_cents=600000)
    create_order_from_typed_rows(
        debang, "MD202612080001",
        [{"product_name": "消防水带", "unit": "根", "quantity": "1", "unit_price_yuan": "229.80"}],
        status="saved", order_date="2026-12-08",
    )
    chenguang = create_customer("晨光文具批发", opening_balance_cents=458814)
    prepaid = create_customer("先付后拿货的门店", opening_balance_cents=0)
    add_payment(prepaid, 100000, "2026-12-01")
    return {"debang": debang, "chenguang": chenguang, "prepaid": prepaid}


def test_workbench_receivable_card_matches_customer_balance_map():
    """首页应收合计 = 服务层 customer_balance_map() 的正数余额求和（同一口径，不另写 SQL）。"""
    ids = _seed_receivables()
    balances = customer_balance_map()
    expected_total_cents = sum(amount for amount in balances.values() if amount > 0)
    expected_debtor_count = sum(1 for amount in balances.values() if amount > 0)
    # 前提核对：第三家是负余额（我欠对方），不进应收合计。
    assert balances[ids["prepaid"]] == -100000

    html = _index_html()

    # 卡片存在，且整张卡是通往「只看欠款 + 金额倒序」的链接。
    assert 'id="receivableCard"' in html
    card = html.split('id="receivableCard"', 1)[1].split("</a>", 1)[0]
    links = _anchors('<a class="metric-card receivable-card" id="receivableCard"' + card)
    href = links[0]["href"]
    assert href.startswith("/accounts/?")
    for parameter in ("sort=balance", "order=desc", "debt_only=1"):
        assert parameter in href, href

    # 主数字：与服务层算出的同一个数（正数余额求和，负数不抵减）。
    assert f'id="receivableTotal">¥{cents_to_yuan(expected_total_cents)}<' in html
    # 三个客户里只有三家全部计入余额表，但只有两家正数 → 合计与家数都只算这两家。
    assert expected_total_cents == 622980 + 458814
    assert expected_debtor_count == 2
    # 副行：几家欠款 + 最大一家（名字与金额都写出来）。
    assert f"{expected_debtor_count} 家欠款 · 最大 <strong>德邦物流园区</strong> ¥{cents_to_yuan(622980)}" in html
    # 负余额那家只在余额表里，不进首页应收合计：合计里没有被它抵减/相加。
    assert f"¥{cents_to_yuan(expected_total_cents + balances[ids['prepaid']])}" not in card
    assert "先付后拿货的门店" not in card


def test_workbench_receivable_card_says_no_debt_without_customers():
    """空库不是「¥0.00 + 空白」：副行要说明「还没有客户欠款」，卡片仍是有效链接。"""
    init_db()
    html = _index_html()

    assert 'id="receivableTotal">¥0.00<' in html
    assert "还没有客户欠款" in html


def test_workbench_empty_database_shows_clickable_first_run_guide():
    """空库首启：引导条三步都是链接，四步业务流程可点，净业务额补口径说明。"""
    init_db()
    html = _index_html()

    assert 'id="firstRunGuide"' in html
    guide = html.split('id="firstRunGuide"', 1)[1].split("</section>", 1)[0]
    steps = [(link["href"], link["text"].strip()) for link in _anchors(guide)]
    assert ("/customers/", "先建客户") in steps
    assert ("/products/", "建商品") in steps
    assert ("/orders/new", "开第一单") in steps
    # Excel 批量导入入口（模板与导入按钮都在客户页）也在引导条里。
    assert any(link["href"] == "/customers/" and "用 Excel 批量导入" in link["text"] for link in _anchors(guide))

    # 四步业务流程在空库时变成链接，且指向对应页面。
    flow_links = [link for link in _anchors(html) if "flow-step" in link["class"].split()]
    assert [link["href"] for link in flow_links] == ["/customers/", "/orders/new", "/orders/", "/accounts/"]
    labels = [link["text"].strip() for link in flow_links]
    for label, expected in zip(labels, ["1. 维护资料", "2. 销售 / 退货", "3. 打印单据", "4. 核对账款"]):
        assert label.startswith(expected), labels
    assert '<div class="flow-step"' not in html, "空库时四步不应退回纯文本"

    # 五个 ¥0.00 自己不会解释为什么是 0。
    assert 'id="netEmptyNote"' in html
    assert "还没有单据时不计入；开第一单后这里显示今天卖货减退货的净额。" in html


def test_workbench_hides_first_run_guide_once_data_exists():
    """有客户之后引导条消失；四步退回纯文本（有数据时保持现状）。"""
    init_db()
    create_customer("已经建档的客户", opening_balance_cents=0)

    html = _index_html()

    assert 'id="firstRunGuide"' not in html
    assert 'id="netEmptyNote"' in html, "还没有单据，口径说明应保留"
    flow_links = [link for link in _anchors(html) if "flow-step" in link["class"].split()]
    assert flow_links == [], "有数据时四步保持不可点的现状"
    assert html.count('<div class="flow-step">') == 4


def test_base_shell_sidebar_rail_layout_and_skip_link():
    """外壳：≤1200 收成 72px 图标条（≥1201 仍是 280px）、可展开并记住、正文前有 skip link。"""
    init_db()
    html = _index_html()

    # 宽档宽度一个字没动：224px × ui_scale（本机 125% → 实测 280px）。
    assert "flex:0 0 calc(224px * var(--erp-scale));width:calc(224px * var(--erp-scale))" in html
    # 收起态只在 ≤1200 生效，且挂在 html[data-sidebar="rail"] 下 —— nav.sidebar 选择器与链接结构不变。
    assert "@media(max-width:1200px){" in html
    assert 'html[data-sidebar="rail"] .sidebar{flex:0 0 72px;width:72px;padding:0 6px 12px}' in html
    # 展开按钮 + localStorage 记忆。
    assert 'id="sidebarRailToggle"' in html
    assert 'aria-label="展开侧栏"' in html and 'aria-expanded="false"' in html
    assert "localStorage.setItem('erp:sidebar'" in html
    assert "localStorage.getItem('erp:sidebar')" in html
    # 收起后文字仍留在 DOM 里（font-size:0 只影响视觉），可访问名就是链接文字；
    # 不加 aria-label / title：侧栏开标签串是 tests/test_sidebar_ownership.py 等钉住的精确契约。
    assert 'href="/orders/new">' in html
    assert 'href="/accounts/">' in html
    assert 'aria-label="开单"' not in html
    assert 'html[data-sidebar="rail"] .sidebar a{justify-content:center;gap:0;padding-left:0;padding-right:0;font-size:0}' in html

    # skip link：body 里第一个可聚焦元素，且落点是正文容器。
    body = html.split("<body", 1)[1]
    assert 'class="skip-link" href="#pageBody"' in body
    assert body.index('class="skip-link"') < body.index('<nav class="sidebar">')
    assert 'id="pageBody"' in body and 'tabindex="-1"' in body
    assert "transform:translateY(-220%)" in html, "未聚焦时移出视口"
    assert ".skip-link:focus" in html


def test_topbar_search_placeholder_switches_and_hides_button_at_1100():
    """≤1100：收起「搜索」按钮，placeholder 换短版（1024 宽时原来只剩半句）。"""
    init_db()
    html = _index_html()

    assert 'data-placeholder-wide="搜索单号 / 客户 / 商品 / 资料…"' in html
    assert 'data-placeholder-narrow="搜索单号/客户/商品"' in html
    assert ".page-topbar .topbar-search .btn{display:none}" in html
    assert "matchMedia('(max-width:1100px)')" in html
    # 无 JS / 未匹配断点时仍用长句，输入框不会空 placeholder。
    assert 'placeholder="搜索单号 / 客户 / 商品 / 资料…"' in html


def test_first_run_prompt_has_close_button_and_writes_dismissed_flag_on_save():
    """P4：补右上 × 与 Esc；「保存并开始使用」成功即写回 first_run_prompt_dismissed。"""
    init_db()
    client = create_app().test_client()
    html = client.get("/").get_data(as_text=True)
    assert 'id="firstRunModal"' in html
    assert 'id="firstRunClose"' in html and 'aria-label="关闭引导"' in html
    assert "event.key !== 'Escape'" in html

    # 不改店名直接保存（评审实测的路径）：保存后配置写回「引导已完成」，刷新不再弹。
    client.post("/settings/first-run/save", data={
        "shop_name": "简单ERP",
        "print_order_phone": "0571-88886666",
        "print_order_address": "",
    }, follow_redirects=True)

    assert 'id="firstRunModal"' not in client.get("/").get_data(as_text=True)
    assert load_config()["first_run_prompt_dismissed"] is True
