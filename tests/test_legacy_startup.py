"""Real pre-inventory schema must upgrade without losing historical business rows."""
import sqlite3
from pathlib import Path

import pytest

from erp import create_app
from erp import db

LEGACY_SCHEMA = Path(__file__).parent / "fixtures" / "legacy_schema_v2.sql"
LEGACY_TABLES = (
    "products", "customers", "customer_prices", "orders", "order_items",
    "payments", "adjustments", "audit_logs",
)

# 决策变更（v14）：商品身份 = 单一名称。迁移会把 `spec` 并进名称
#（products.name / order_items.product_name，直接拼接、中间不加字符）并删除 `spec` 列。
# 合并公式必须与 erp.db.MERGED_PRODUCT_NAME_SQL 逐字一致。
MERGED_SPEC_NAME_COLUMNS = {"products": "name", "order_items": "product_name"}

# 决策变更（v15，2026-10-16）：库存系统整体删除。三张库存表 + 九列物理删除；
# 本文件只断言「老库升上来以后确实没有这些表与列」，迁移本身的测试在
# tests/test_drop_inventory_migration.py。
DROPPED_TABLES = ("inventory_postings", "inventory_initializations", "product_inventory_state")
DROPPED_COLUMNS = {
    "products": ("safety_stock_3dp", "default_price_cents"),
    "order_items": ("unit_cost_micro", "cost_total_micro", "cost_source"),
    "purchase_return_items": ("unit_cost_micro", "cost_total_micro", "posting_seq"),
    "purchase_return_orders": ("posted_once",),
}


def seed_legacy_database(conn):
    """Only fictional records; do not copy or read a user's business database."""
    conn.executescript(LEGACY_SCHEMA.read_text(encoding="utf-8"))
    conn.execute("INSERT INTO schema_version(version, notes) VALUES (2, 'synthetic legacy')")
    conn.execute("INSERT INTO products(id,name,spec,unit,default_price_cents) VALUES (7,'旧结构测试商品','测试型号','个',1000)")
    conn.execute("INSERT INTO customers(id,name,opening_balance_cents) VALUES (9,'旧结构测试对象',4321)")
    conn.execute("INSERT INTO customer_prices(customer_id,product_id,price_cents) VALUES (9,7,900)")
    for oid, kind, amount in ((11, "sale", 5678), (12, "return", -678)):
        conn.execute(
            "INSERT INTO orders(id,order_no,customer_id,order_date,total_amount_cents,status,order_type) VALUES (?,?,9,'2026-09-29',?,'saved',?)",
            (oid, f"MD20260929{oid:04d}", amount, kind),
        )
        conn.execute(
            "INSERT INTO order_items(order_id,product_id,product_name,spec,unit,quantity,unit_price_cents,subtotal_cents) VALUES (?,7,'旧结构测试商品','测试型号','个',?,678,678)",
            (oid, "1.250" if kind == "sale" else "1"),
        )
    conn.execute("INSERT INTO payments(customer_id,amount_cents,payment_date) VALUES (9,789,'2026-09-29')")
    conn.execute("INSERT INTO adjustments(customer_id,amount_cents,reason) VALUES (9,-200,'虚构测试调整')")
    conn.execute("INSERT INTO audit_logs(action,target_type,target_id,summary) VALUES ('test','order','11','虚构历史审计')")
    return legacy_snapshot(conn)


def legacy_snapshot(conn):
    return {table: [dict(row) for row in conn.execute(f"SELECT * FROM {table} ORDER BY id")] for table in LEGACY_TABLES}


def assert_legacy_rows_unchanged(conn, before):
    # pinyin_initials / pinyin_full 是纯派生字段：init_db 会按名称幂等回填空值（Batch E7、
    # 2026-10-14 全拼列），因此与历史业务列分开比较——业务列必须逐字节不变，派生列（回填）另行断言。
    # 决策变更（v14）：spec 已并入名称并删列；迁移完成后待比较列按合并结果取，
    # 迁移前（spec 仍在）按原样比较，两个调用点都能用。
    # 决策变更（v15）：升级链有意删掉的列（库存/成本/安全库存）不参与守恒比较，
    # 但**具体删了哪几列由本文件显式断言钉住**（见 assert_inventory_columns_gone），
    # 不靠这里的 skip 静默放过——否则列被误删也测不出来。
    derived_columns = {"products": {"pinyin_initials", "pinyin_full"}}
    for table, rows in before.items():
        current_columns = {col[1] for col in conn.execute(f"PRAGMA table_info({table})")}
        merged_name_column = MERGED_SPEC_NAME_COLUMNS.get(table)
        spec_merged = merged_name_column is not None and "spec" not in current_columns
        skip = set(derived_columns.get(table, set()))
        if rows:
            skip |= {key for key in rows[0] if key not in current_columns}
        if spec_merged:
            skip.add("spec")
        current = [dict(row) for row in conn.execute(f"SELECT * FROM {table} ORDER BY id")]
        assert len(current) == len(rows), table
        expected = []
        for original in rows:
            row = {key: value for key, value in original.items() if key not in skip}
            if spec_merged:
                row[merged_name_column] = f"{original[merged_name_column]}{original['spec']}"
            expected.append(row)
        assert [
            {key: row[key] for key in original if key not in skip}
            for row, original in zip(current, rows)
        ] == expected, table


def assert_inventory_system_gone(conn):
    """v15：三张库存表与九列必须不存在（允许清单之外不得残留）。"""
    tables = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    for table in DROPPED_TABLES:
        assert table not in tables, table
    for table, columns in DROPPED_COLUMNS.items():
        present = {col[1] for col in conn.execute(f"PRAGMA table_info({table})")}
        for column in columns:
            assert column not in present, f"{table}.{column}"
    assert conn.execute("PRAGMA foreign_key_check").fetchall() == []


def test_schema2_application_startup_preserves_legacy_business_rows():
    with db.get_db() as conn:
        before = seed_legacy_database(conn)
        assert "request_key" not in db._columns(conn, "orders")
    for _ in range(2):
        app = create_app()
        client = app.test_client()
        assert client.get("/health").get_json()["status"] == "ok"
        for path in ("/", "/orders/new", "/products/", "/customers/", "/accounts/", "/analytics/", "/settings/"):
            assert client.get(path).status_code == 200, path
    with db.get_db() as conn:
        assert_legacy_rows_unchanged(conn, before)
        assert conn.execute("SELECT MAX(version) FROM schema_version").fetchone()[0] == db.CURRENT_SCHEMA_VERSION
        assert conn.execute("SELECT COUNT(*) FROM schema_version WHERE version=?", (db.CURRENT_SCHEMA_VERSION,)).fetchone()[0] == 1
        assert {"request_key", "payload_hash", "version"} <= db._columns(conn, "orders")
        assert any(row[1] == "idx_orders_request_key" and row[2] for row in conn.execute("PRAGMA index_list(orders)"))
        # v15 决策变更：成本快照列已删，只剩追溯用的 source_item_id。
        assert [tuple(row) for row in conn.execute("SELECT source_item_id FROM order_items")] == [(None,), (None,)]
        assert_inventory_system_gone(conn)
        assert conn.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
        # E7：升级后派生字段 pinyin_initials 已按名称回填（旧值 '' 被补齐；纯派生、无业务影响）。
        assert conn.execute("SELECT COUNT(*) FROM products WHERE COALESCE(pinyin_initials,'') = ''").fetchone()[0] == 0
        # 2026-10-14：全拼列同样在升级时补齐（旧库没有该列 → 幂等加列 + 只补空值回填）。
        assert conn.execute("SELECT COUNT(*) FROM products WHERE COALESCE(pinyin_full,'') = ''").fetchone()[0] == 0
        assert conn.execute("SELECT COUNT(*) FROM customers WHERE COALESCE(pinyin_full,'') = ''").fetchone()[0] == 0


def test_schema2_failed_index_creation_rolls_back_and_can_retry():
    with db.get_db() as conn:
        before = seed_legacy_database(conn)
    with db.get_db() as conn:
        def authorize(action, arg1, arg2, database, trigger):
            if action == sqlite3.SQLITE_CREATE_INDEX and arg1 == "idx_orders_request_key":
                return sqlite3.SQLITE_DENY
            return sqlite3.SQLITE_OK

        conn.set_authorizer(authorize)
        with pytest.raises(sqlite3.DatabaseError, match="not authorized"):
            with conn:
                db.apply_schema(conn)
        conn.set_authorizer(None)
        assert "request_key" not in db._columns(conn, "orders")
        assert conn.execute("SELECT MAX(version) FROM schema_version").fetchone()[0] == 2
        assert conn.execute("SELECT 1 FROM sqlite_master WHERE name='purchase_orders'").fetchone() is None
        assert_legacy_rows_unchanged(conn, before)
    db.init_db()
    with db.get_db() as conn:
        assert conn.execute("SELECT MAX(version) FROM schema_version").fetchone()[0] == db.CURRENT_SCHEMA_VERSION
        assert_inventory_system_gone(conn)
        assert_legacy_rows_unchanged(conn, before)
