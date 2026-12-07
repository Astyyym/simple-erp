"""开单页明细校验的「说清楚 + 指到行 + 有上限」（2026-12-08 体验评审 A-P3/D-E3/D-P6/X1）。

三条口径，每条都锁死用户能看到的原文：

1. **0 行明细不能存**：旧版一行不填也能落成 ¥0.00 的「正式保存」单，
   前端拦截可以被绕过（脚本未加载、直接 POST），所以后端必须自己兜。
2. **文案分叉 + 行号**：`数量或单价不是有效数字` 一句话盖住「没填」和「填错」，
   而且空单价其实是因为「该客户没有这个商品的专属价」（售价唯一来源 = 客户专属价）。
   现在：数量空 → 「第 N 行还没填数量」；单价空 → 「第 N 行还没填单价：该客户没有
   这个商品的专属价，请手动输入」；只有真的解析失败才说「不是有效数字」。
   行号按**页面表格里的行序**算（中间留空行不错位）。
3. **业务上限**：数量 99999999999 曾能存成 ¥9,999,999,999,900.00 进账本。
"""

from erp import create_app
from erp.db import get_db, init_db


def _counts():
    with get_db() as conn:
        return (
            conn.execute("SELECT COUNT(*) AS count FROM orders").fetchone()["count"],
            conn.execute("SELECT COUNT(*) AS count FROM customers").fetchone()["count"],
        )


def _post(client, **overrides):
    data = {
        "customer_name": "校验反馈客户",
        "status": "saved",
        "product_name": ["灭火器"],
        "unit": ["具"],
        "unit_price": ["10"],
        "quantity": ["1"],
    }
    data.update(overrides)
    return client.post("/orders/create", data=data,
                       headers={"X-Requested-With": "fetch"})


def _assert_rejected(response, expected_text):
    assert response.status_code == 400, response.get_data(as_text=True)
    payload = response.get_json()
    assert payload is not None, "开单页 fetch 保存读 JSON 的 message，不能回整页 HTML"
    assert expected_text in payload["message"], payload["message"]
    # 页面上的错误面板直接显示 message；error 键是 base.html 行内删除读的。
    assert payload["error"] == payload["message"]


def test_zero_row_order_is_rejected_and_creates_nothing():
    """一行明细都没有 → 400 + 「没有商品明细」，且不建单、不建客户。"""
    init_db()
    client = create_app().test_client()
    before_orders, before_customers = _counts()

    response = client.post(
        "/orders/create",
        data={"customer_name": "空明细不应建档客户", "status": "saved",
              "product_name": [""], "unit": [""], "unit_price": [""], "quantity": [""]},
        headers={"X-Requested-With": "fetch"},
    )

    _assert_rejected(response, "单据还没有商品明细")
    assert _counts() == (before_orders, before_customers)


def test_empty_quantity_says_not_filled_instead_of_invalid_number():
    """填了商品、数量空 → 「第 N 行还没填数量」（不是「不是有效数字」，也不是整行被丢掉）。"""
    init_db()
    client = create_app().test_client()
    before_orders, before_customers = _counts()

    response = _post(client, quantity=[""], unit_price=["10"])

    _assert_rejected(response, "第 1 行还没填数量")
    assert "有效数字" not in response.get_json()["message"]
    assert _counts() == (before_orders, before_customers)


def test_empty_unit_price_explains_customer_price_rule():
    """单价空 → 说明「该客户没有这个商品的专属价」，而不是让人去猜哪个数字错了。"""
    init_db()
    client = create_app().test_client()
    before_orders, before_customers = _counts()

    response = _post(client, unit_price=[""], quantity=["2"])

    _assert_rejected(response, "第 1 行还没填单价：该客户没有这个商品的专属价，请手动输入")
    assert _counts() == (before_orders, before_customers)


def test_non_numeric_values_still_report_invalid_number_per_field():
    """真的输错了才说「不是有效数字」，并且分开说数量还是单价。"""
    init_db()
    client = create_app().test_client()

    price_error = _post(client, unit_price=["不是金额"], quantity=["1"])
    _assert_rejected(price_error, "第 1 行单价不是有效数字")

    quantity_error = _post(client, unit_price=["10"], quantity=["abc"])
    _assert_rejected(quantity_error, "第 1 行数量不是有效数字")


def test_row_number_follows_page_row_not_filtered_row():
    """页面第 1 行留空、第 2 行有商品 → 报错说的是**第 2 行**（旧版会丢掉空行后说第 1 行）。"""
    init_db()
    client = create_app().test_client()

    response = _post(
        client,
        product_name=["", "灭火器"],
        unit=["", "具"],
        unit_price=["", ""],
        quantity=["", "3"],
    )

    _assert_rejected(response, "第 2 行还没填单价")


def test_absurd_quantity_is_capped_before_it_reaches_the_ledger():
    """数量 99999999999 曾能存成 ¥9,999,999,999,900.00（评审 D-P6 实测）。"""
    init_db()
    client = create_app().test_client()
    before_orders, before_customers = _counts()

    response = _post(client, unit_price=["100"], quantity=["99999999999"])

    _assert_rejected(response, "第 1 行数量过大，最多 10,000,000")
    assert _counts() == (before_orders, before_customers)


def test_unit_price_and_line_amount_caps():
    """单价 ≤ 100,000,000 元、单行金额 ≤ 1,000,000,000.00 元。"""
    init_db()
    client = create_app().test_client()

    price_error = _post(client, unit_price=["100000001"], quantity=["1"])
    _assert_rejected(price_error, "第 1 行单价过大，最多 100,000,000")

    # 数量与单价都在各自上限内，但相乘超过单行金额上限（10,000,000 × 20,000 元 = 2 千亿）。
    amount_error = _post(client, unit_price=["20000"], quantity=["10000000"])
    _assert_rejected(amount_error, "第 1 行金额过大，单行最多 1,000,000,000.00 元")


def test_amounts_inside_the_caps_still_save():
    """上限不能误伤正常单：上限边上的合法值照存。"""
    init_db()
    client = create_app().test_client()

    response = _post(client, unit_price=["100"], quantity=["10000000"])

    assert response.status_code == 200, response.get_data(as_text=True)
    payload = response.get_json()
    assert payload["ok"] is True
    with get_db() as conn:
        total = conn.execute("SELECT total_amount_cents FROM orders WHERE id=?",
                            (payload["order_id"],)).fetchone()[0]
    assert total == 10000000 * 100 * 100  # 数量 × 单价(分)


def test_entry_page_carries_price_hint_and_collapsed_history():
    """页面契约：单价表头下有常驻说明；当天历史默认折叠成一行。

    A-P3：页面上没有任何一句「单价取该客户专属价，没有就留空自己填」。
    A-X7：首屏就有「当天历史开单」整张表（16 个可点目标），跟开单主任务抢注意力。
    """
    html = create_app().test_client().get("/orders/new").get_data(as_text=True)

    assert "单价 = 该客户专属价；没有则留空手填" in html
    assert 'class="th-hint" data-ui-hint' in html
    # 折叠：summary 是唯一常驻可见的一行，表体仍在 DOM 里（展开后行为不变）。
    assert '<details id="todayHistoryDetails">' in html
    assert '<summary id="todayHistorySummary">今天已开 ' in html
    assert 'id="todayHistoryRows"' in html
    # 报错要指到行：行级红标与可见焦点环写在本页样式里。
    assert ".order-table tbody tr.is-error" in html
    assert ".form-control:focus-visible" in html
