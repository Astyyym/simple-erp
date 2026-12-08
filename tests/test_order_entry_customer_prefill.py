"""客户详情页「去开单」→ /orders/new?customer_id=N 要把客户带进来。

2026-12-08 加：客户只读详情页落地后，「去开单」如果只是跳到一个空表单，
等于把"再选一次人"这一步又还给用户。这里钉住三件事：
1. 带 ?customer_id=N 时，客户名框与隐藏 customer_id 都已填好；
2. 不认识的 id / 已删除的客户 / 非数字，一律按没传处理（不报错、不填错人）；
3. 退货开单页同样支持（两个入口共用同一套上下文）。
"""
from erp import create_app
from erp.db import get_db, init_db
from erp.services.accounting import create_customer


def _client():
    init_db()
    app = create_app()
    app.config.update(TESTING=True)
    return app.test_client()


def _html(client, path: str) -> str:
    response = client.get(path)
    assert response.status_code == 200
    return response.get_data(as_text=True)


def test_new_order_prefills_customer_name_and_hidden_id():
    client = _client()
    customer_id = create_customer("预填客户", phone="13800000000")

    html = _html(client, f"/orders/new?customer_id={customer_id}")

    assert f'id="customer_id" value="{customer_id}"' in html
    assert 'placeholder="输入一个字即可匹配客户" value="预填客户"' in html


def test_return_entry_also_prefills_customer():
    client = _client()
    customer_id = create_customer("退货预填客户")

    html = _html(client, f"/orders/return/new?customer_id={customer_id}")

    assert f'id="customer_id" value="{customer_id}"' in html
    assert 'value="退货预填客户"' in html


def test_unknown_or_deleted_customer_is_ignored_instead_of_erroring():
    client = _client()
    customer_id = create_customer("会被删掉的客户")
    with get_db() as conn:
        conn.execute("UPDATE customers SET deleted_at='2026-12-08 00:00:00' WHERE id=?", (customer_id,))

    for query in (f"?customer_id={customer_id}", "?customer_id=999999", "?customer_id=abc", "?customer_id=-5"):
        html = _html(client, "/orders/new" + query)
        assert 'id="customer_id" value=""' in html, query
        assert 'value="会被删掉的客户"' not in html, query
