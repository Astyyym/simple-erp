"""客户「重名 / 空名 / 超长」与商品只读详情页（2026-12 体验评审 D-P1/P2/E1、B-B4/B-B8、A5、D-E4）。

对应实测证据（`.alma/ux-review/`）：
- **D-P1 / B-B4**：同名客户 → HTTP **500**「服务器内部错误」，一个字都没提重名；
  同期商品重名却能好好提示「商品名称已存在」（但会把 name/brand/unit 清空）。
- **D-P2 / E1**：`name=''`、`name='   '`、200 字的客户名都能直接进库。
- **A5**：「删除」一次点击就没，`window.confirm` 从未被调用，也没有任何结果提示。
- **B-B8**：商品列表「专属价 查看」→ 直接进「编辑商品」表单（标题是编辑、有保存按钮）。
- **D-E4**：客户/商品空表 `tbody` 0 行 0 文案，看起来像页面坏了。

这里全部按「用户真能看到什么」断言（状态码 + 页面原文 + DOM 属性），不测实现细节。
"""
from __future__ import annotations

from erp import create_app
from erp.db import get_db, init_db
from erp.services.accounting import create_customer, create_order_from_typed_rows, create_product
from erp.utils.money import yuan_to_cents


def _client():
    init_db()
    return create_app().test_client()


def _customer_count() -> int:
    with get_db() as conn:
        return conn.execute("SELECT COUNT(*) AS c FROM customers").fetchone()["c"]


def _html(response) -> str:
    return response.get_data(as_text=True)


# ---------------------------------------------------------------- 1. 重名 → 4xx（不是 500）


def test_duplicate_customer_name_returns_friendly_409_instead_of_500():
    """同名活客户存在 → 409 + 人话 + 两个出口，且库内客户数不变。"""
    client = _client()
    create_customer("德邦物流园区", opening_balance_cents=yuan_to_cents("6229.80"))
    before = _customer_count()

    response = client.post("/customers/create", data={"name": "德邦物流园区"})

    assert response.status_code == 409, f"重名应给人话 4xx，实际 {response.status_code}"
    assert response.status_code != 500
    html = _html(response)
    # 「发生了什么事 · 现在多少钱 · 能去哪儿」三件都要在页面上。
    assert "客户「德邦物流园区」已存在，当前余额 ¥6229.80。" in html
    assert "查看该客户" in html
    assert "返回改成别的名字" in html
    # 不许再出现通用错误页那句「服务器内部错误」。
    assert "服务器内部错误" not in html
    assert _customer_count() == before, "重名被拒时不该多出任何一行"


def test_duplicate_name_in_recycle_bin_points_to_restore():
    """同名记录在回收站 → 页面点名回收站并给「去回收站恢复」。"""
    client = _client()
    create_customer("测试户李四")
    client.post("/customers/1/delete", headers={"X-Requested-With": "fetch"})

    response = client.post("/customers/create", data={"name": "测试户李四"})

    assert response.status_code == 409
    html = _html(response)
    assert "「测试户李四」在回收站，恢复后可继续使用。" in html
    assert "去回收站恢复" in html
    assert "/recycle/" in html


# ---------------------------------------------------------------- 2. 空名 / 纯空格 / 超长


def test_blank_and_overlong_customer_names_are_rejected():
    """空串、纯空格、200 字都进不了库，且提示里带「客户名称」。"""
    client = _client()
    before = _customer_count()

    for name in ("", "   ", "长" * 200):
        response = client.post("/customers/create", data={"name": name})
        assert response.status_code == 400, f"name={name[:12]!r} 应被拒，实际 {response.status_code}"
        html = _html(response)
        assert "客户名称" in html, "错误文案要指名是哪一项"
        # 失败后新增面板必须还开着，且把用户填的内容留在框里（不清空）。
        panel = html.split('class="list-create-panel"', 1)[1].split(">", 1)[0]
        assert "open" in panel

    assert _customer_count() == before
    with get_db() as conn:
        blank = conn.execute("SELECT COUNT(*) AS c FROM customers WHERE TRIM(name)=''").fetchone()["c"]
    assert blank == 0, "空名客户绝不能落库"


def test_customer_name_length_limit_is_in_the_form_and_matches_the_service():
    """前端 maxlength 与服务端上限必须是同一个值（否则白填一遍才被拒）。"""
    from erp.services.accounting import CUSTOMER_NAME_MAX_LENGTH

    client = _client()
    html = _html(client.get("/customers/"))
    create_form = html.split('class="list-create"', 1)[1].split("</form>", 1)[0]
    assert f'maxlength="{CUSTOMER_NAME_MAX_LENGTH}"' in create_form
    assert CUSTOMER_NAME_MAX_LENGTH == 60


# ---------------------------------------------------------------- 3. 删除要确认、要回执


def test_customer_row_delete_asks_first_with_money_and_documents():
    """行内删除必须带「钱 + 单据数」的确认文案，并给一行 `role=status` 回执。"""
    client = _client()
    customer_id = create_customer("德邦物流园区", opening_balance_cents=yuan_to_cents("6229.80"))
    product_id = create_product("删除确认测试商品", "个")
    create_order_from_typed_rows(
        customer_id, "MD202606010001",
        [{"product_id": product_id, "product_name": "删除确认测试商品", "unit": "个",
          "unit_price_yuan": "10", "quantity": "1"}],
        status="saved", order_date="2026-06-01",
    )

    html = _html(client.get("/customers/"))
    form_tag = [part for part in html.split("<form class=\"ajax-delete-form\"")[1:]
                if 'data-delete-confirm="' in part][0]
    confirm = form_tag.split('data-delete-confirm="', 1)[1].split('"', 1)[0]

    assert "德邦物流园区 还有 1 张单据" in confirm, confirm
    # 余额是**当前欠款**（期初 6229.80 + 那张 10 元销售单），不是期初 —— 与列表「欠款」列同源。
    assert "当前余额 ¥6239.80" in confirm, confirm
    assert "删除后账款页将看不到" in confirm
    assert "可在回收站恢复" in confirm
    assert confirm.rstrip().endswith("确定删除？")

    # 回执区域与确认调用都在页面里（不再直接删）。
    assert 'id="customerDeleteReceipt"' in html
    assert 'role="status"' in html
    assert "window.confirm(" in html


# ---------------------------------------------------------------- 4. 商品只读详情页


def test_product_readonly_view_has_no_save_or_upload_controls():
    """/products/<id>/edit?readonly=1 → 标题「商品详情」，页面里没有任何可提交控件。"""
    client = _client()
    product_id = create_product("只读页测试商品", "个", brand="晨光")
    create_customer("只读页专属价客户")

    readonly = _html(client.get(f"/products/{product_id}/edit?readonly=1"))

    assert "<h2>商品详情</h2>" in readonly
    assert "<h2>编辑商品</h2>" not in readonly
    # 读 DOM：不该有保存按钮、不该有上传按钮、不该有改名输入框。
    assert ">保存<" not in readonly
    assert "上传/替换图片" not in readonly
    assert 'id="productImageFile"' not in readonly
    assert 'name="name"' not in readonly
    # 用户来的目的（看专属价）与唯一出口（去编辑）都要在。
    assert 'id="customerPrices"' in readonly
    assert f'href="/products/{product_id}/edit"' in readonly
    assert "编辑此商品" in readonly

    # 可写版仍然是「编辑商品」+ 保存按钮（只读不是把编辑能力删了）。
    editable = _html(client.get(f"/products/{product_id}/edit"))
    assert "<h2>编辑商品</h2>" in editable
    assert ">保存<" in editable


def test_product_list_view_links_go_to_the_readonly_page():
    """列表「查看 / 查看详情」都指向只读页，不再直接落在编辑表单里。"""
    client = _client()
    product_id = create_product("列表只读链接商品", "个")

    html = _html(client.get("/products/"))
    assert f'href="/products/{product_id}/edit?readonly=1#customerPrices"' in html
    assert f'href="/products/{product_id}/edit?readonly=1"' in html
    assert f'href="/products/{product_id}/edit#customerPrices"' not in html


# ---------------------------------------------------------------- 5. 重名商品保留已填内容


def test_duplicate_product_name_keeps_entered_values():
    """商品重名文案不变，但 name/brand/unit 必须填回表单（以前会被清空，得重打一遍）。"""
    client = _client()
    create_product("干粉灭火器4kg", "个", brand="消防")

    response = client.post("/products/create", data={"name": "干粉灭火器4kg", "brand": "消防", "unit": "具"})

    assert response.status_code == 400
    html = _html(response)
    assert "商品名称已存在" in html
    create_form = html.split('class="list-create"', 1)[1].split("</form>", 1)[0]
    assert 'name="name" placeholder="商品名" required' in create_form
    assert 'value="干粉灭火器4kg"' in create_form
    assert 'value="消防"' in create_form
    assert 'value="具"' in create_form


# ---------------------------------------------------------------- 6. 空表占位行（D-E4）


def test_empty_customer_and_product_tables_explain_the_next_step():
    """0 行时不能是空白表体：要给一行「下一步点哪里」。"""
    client = _client()

    customers = _html(client.get("/customers/"))
    assert "还没有客户 · 点右上「＋ 新建客户」，或用 Excel 批量导入（模板已备好）" in customers

    products = _html(client.get("/products/"))
    assert "还没有商品 · 点右上「＋ 新建商品」，或用 Excel 批量导入（模板已备好）" in products
