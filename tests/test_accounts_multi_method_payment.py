"""多方式收款（2026-12-09）：一笔收款可以「现金 500 + 微信 200」混付。

`payments` 一行 = 一笔收款，没有「方式拆分」列，也**不加表、不改 schema**。
实现方式是表单可填多行「方式 + 金额」，服务端每行建一条 payments 记录，
共用客户 / 收款日期 / 备注，方式各写各的 —— 台账里就是几行，金额相加 = 本次合计。

本文件钉住四条真实约束：
1. 多行提交 → 落 N 行，余额按合计减少；
2. 老表单（只有单个 `amount`，没有 `method`）仍然能收钱；
3. 合计 0 或负数被拒绝，且**一行都不落库**（不能留半批）；
4. 作废按条走：只恢复被作废那一笔，同批次的其它条照旧生效。
"""
from __future__ import annotations

import pytest

from erp import create_app
from erp.db import get_db, init_db
from erp.services.accounting import (
    add_payment,
    add_payments,
    create_customer,
    customer_balance_cents,
    get_customer_account_ledger,
)
from erp.utils.money import yuan_to_cents


def _seed(name="多方式收款客户", opening="1000.00"):
    init_db()
    return create_customer(name, opening_balance_cents=yuan_to_cents(opening))


def _payments(customer_id):
    with get_db() as conn:
        return [
            dict(row)
            for row in conn.execute(
                "SELECT id, amount_cents, method, payment_date, notes, status FROM payments WHERE customer_id=? ORDER BY id",
                (customer_id,),
            )
        ]


def test_multi_method_payment_writes_one_row_per_method_sharing_date_and_notes():
    """现金 500 + 微信 200 → payments 两行，客户/日期/备注相同，余额减 700。"""
    customer_id = _seed()
    balance_before = customer_balance_cents(customer_id)
    response = create_app().test_client().post(
        "/accounts/payment",
        data={
            "customer_id": str(customer_id),
            "method": ["现金", "微信"],
            "amount": ["500.00", "200.00"],
            "payment_date": "2026-10-20",
            "notes": "现金 + 微信混付",
        },
        follow_redirects=True,
    )

    assert response.status_code == 200
    rows = _payments(customer_id)
    assert len(rows) == 2
    assert [(row["method"], row["amount_cents"]) for row in rows] == [("现金", 50000), ("微信", 20000)]
    assert {row["payment_date"] for row in rows} == {"2026-10-20"}
    assert {row["notes"] for row in rows} == {"现金 + 微信混付"}
    assert customer_balance_cents(customer_id) == balance_before - 70000

    # 回执说清「分几条记的 + 合计」，否则「已登记 ¥700.00」会让人以为只多了一条。
    page = response.get_data(as_text=True)
    assert "已登记 2 笔收款，合计 ¥700.00（2026-10-20）" in page

    # 台账里两行各自一行：方式不同、日期与备注相同。
    ledger = get_customer_account_ledger(customer_id)
    payment_entries = [entry for entry in ledger["entries"] if entry["source"] == "payment"]
    assert len(payment_entries) == 2
    assert sorted(entry["reference"] for entry in payment_entries) == ["微信", "现金"]
    assert {entry["date"] for entry in payment_entries} == {"2026-10-20"}
    assert {entry["description"] for entry in payment_entries} == {"现金 + 微信混付"}
    assert sum(entry["amount_cents"] for entry in payment_entries) == 70000
    assert ledger["payment_cents"] == 70000


def test_single_row_payment_still_works_without_method_field():
    """兼容：老表单/旧书签/旧脚本只提交一个 `amount`，照样收款，方式落默认「现金」。"""
    customer_id = _seed()
    balance_before = customer_balance_cents(customer_id)
    response = create_app().test_client().post(
        "/accounts/payment",
        data={"customer_id": str(customer_id), "amount": "120.50", "payment_date": "2026-10-21"},
        follow_redirects=True,
    )

    assert response.status_code == 200
    rows = _payments(customer_id)
    assert len(rows) == 1
    assert (rows[0]["method"], rows[0]["amount_cents"], rows[0]["payment_date"]) == ("现金", 12050, "2026-10-21")
    assert customer_balance_cents(customer_id) == balance_before - 12050
    # 单条通道的回执文案保持原样（老用例按这句断言）。
    assert "已登记 ¥120.50 收款（2026-10-21）" in response.get_data(as_text=True)


def test_single_row_payment_keeps_filled_method_and_blank_method_falls_back_to_cash():
    """单行也能指定方式；方式留空 → 服务端补「现金」，不落一个空方式。"""
    customer_id = _seed()
    client = create_app().test_client()
    client.post(
        "/accounts/payment",
        data={"customer_id": str(customer_id), "method": "微信", "amount": "10.00", "payment_date": "2026-10-22"},
    )
    client.post(
        "/accounts/payment",
        data={"customer_id": str(customer_id), "method": "   ", "amount": "20.00", "payment_date": "2026-10-22"},
    )

    rows = _payments(customer_id)
    assert [row["method"] for row in rows] == ["微信", "现金"]


@pytest.mark.parametrize(
    ("amounts", "expected_row"),
    [
        (["0"], "第 1 行"),
        (["-5"], "第 1 行"),
        (["500.00", "0.00"], "第 2 行"),
        (["500.00", "-200.00"], "第 2 行"),
    ],
)
def test_zero_or_negative_total_is_rejected_without_writing_any_row(amounts, expected_row):
    """合计 0 / 负数 → 400，指明是哪一行，且 payments 一行都不多。"""
    customer_id = _seed()
    balance_before = customer_balance_cents(customer_id)
    response = create_app().test_client().post(
        "/accounts/payment",
        data={
            "customer_id": str(customer_id),
            "method": ["现金"] * len(amounts),
            "amount": amounts,
            "payment_date": "2026-10-23",
        },
    )

    assert response.status_code == 400
    body = response.get_data(as_text=True)
    assert "必须大于 0" in body
    # 多行时要点名行号：第 1 行 500 是合法的，错在第 2 行 —— 不能让人回表里猜。
    assert expected_row in body
    assert _payments(customer_id) == []
    assert customer_balance_cents(customer_id) == balance_before


def test_voiding_one_row_restores_only_that_rows_amount():
    """作废按条走：只恢复被作废那一笔（微信 200），现金 500 仍然生效。"""
    customer_id = _seed()
    balance_before = customer_balance_cents(customer_id)
    client = create_app().test_client()
    client.post(
        "/accounts/payment",
        data={
            "customer_id": str(customer_id),
            "method": ["现金", "微信"],
            "amount": ["500.00", "200.00"],
            "payment_date": "2026-10-24",
            "notes": "混付后微信那笔记错",
        },
    )
    cash_row, wechat_row = _payments(customer_id)
    assert customer_balance_cents(customer_id) == balance_before - 70000

    response = client.post(
        f"/accounts/payment/{wechat_row['id']}/void",
        data={"reason": "微信那笔记错了", "customer_id": str(customer_id)},
        follow_redirects=True,
    )

    assert response.status_code == 200
    rows = {row["id"]: row for row in _payments(customer_id)}
    assert rows[cash_row["id"]]["status"] == "active"
    assert rows[wechat_row["id"]]["status"] == "void"
    # 只恢复 200，不是 700：余额停在「收到 500 现金」的位置。
    assert customer_balance_cents(customer_id) == balance_before - 50000
    ledger = get_customer_account_ledger(customer_id)
    active_entries = [entry for entry in ledger["entries"] if entry["status"] == "active" and entry["source"] == "payment"]
    assert [entry["amount_cents"] for entry in active_entries] == [50000]
    assert "已作废，余额恢复为" in response.get_data(as_text=True)


def test_payment_card_renders_splittable_rows_method_suggestions_and_total():
    """收款卡：默认 1 行「方式 + 金额」、可加行、只剩 1 行时删除禁用、方式候选来自历史、底部合计。"""
    customer_id = _seed()
    add_payment(customer_id, 100, payment_date="2026-10-01", method="微信")
    add_payment(customer_id, 100, payment_date="2026-10-01", method="转账")

    html = create_app().test_client().get(f"/accounts/?customer_id={customer_id}").get_data(as_text=True)

    assert 'id="paymentLines"' in html
    # 默认恰好 1 行，且这一行的删除按钮是禁用的（卡片不能被删空）。
    assert html.count("data-payment-line>") == 1
    # 只数收款表单里的金额行（页面上还有调整表单等其它 amount 字段）。
    payment_form = html.split('id="paymentForm"', 1)[1].split("</form>", 1)[0]
    assert payment_form.count('name="amount"') == 1
    assert 'data-payment-remove disabled' in payment_form
    assert 'id="paymentAddLine"' in html and "+ 再加一种方式" in html
    assert 'id="paymentTotalValue"' in html and "合计" in html
    # 方式：默认「现金」+ 可自由输入（input），候选来自历史真实用过的值。
    assert 'name="method" list="paymentMethodOptions" value="现金"' in html
    assert '<datalist id="paymentMethodOptions">' in html
    assert '<option value="微信"></option>' in html
    assert '<option value="转账"></option>' in html


def test_add_payments_is_all_or_nothing_and_normalizes_methods():
    """服务层同样拒绝整批：一行不合法 → 一行都不落库（一个事务）。"""
    customer_id = _seed()
    with get_db() as conn:
        payment_date = conn.execute("SELECT date('now') AS d").fetchone()["d"]
    balance_before = customer_balance_cents(customer_id)

    with pytest.raises(ValueError) as error:
        add_payments(customer_id, [("现金", 50000), ("微信", 0)], payment_date=payment_date, notes="半批不该落库")
    assert "第 2 行" in str(error.value)
    assert _payments(customer_id) == []
    assert customer_balance_cents(customer_id) == balance_before

    # 空白方式 → 默认「现金」；整批成功后才有多行。
    payment_ids = add_payments(
        customer_id,
        [("  ", 50000), ("微信", 20000)],
        payment_date=payment_date,
        notes="混付",
    )
    assert len(payment_ids) == 2
    assert [row["method"] for row in _payments(customer_id)] == ["现金", "微信"]
    assert customer_balance_cents(customer_id) == balance_before - 70000
