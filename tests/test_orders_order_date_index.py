"""v17 数据层：`orders` 的 `(order_date, status, customer_id)` 索引迁移。

这一版**只加索引**，不动任何表 / 列 / 数据，所以本文件的重点不是「数据守恒」，
而是三件容易出错的事：

1. 老库（v16）启动时索引会被补上，版本推进到 v17，**且只推进一次**；
2. 幂等——`init_db()` 连跑三次不报错、索引只有一个；
3. 列顺序有真实依据，不是随手排的。`customer_id` 必须在索引里，否则
   `WHERE customer_id=? AND order_date BETWEEN ? AND ?` 会被 SQLite 改走日期范围
   扫描再逐行回表核对客户，单客户两年范围几乎命中全表。这条用「索引是否覆盖
   `customer_id`」钉住。

索引带来的性能收益（SCAN → SEARCH、毫秒数）见交付报告，这里只锁结构与行为。
"""
import sqlite3
from pathlib import Path

from erp import db as db_module
from erp.db import CURRENT_SCHEMA_VERSION, get_db, init_db

FIXTURES = Path(__file__).parent / "fixtures"
# v14 完整夹具：能一路升到 v17，是「老库」的现成来源。
V14_FIXTURE = FIXTURES / "schema_v14_full.sql"

INDEX_NAME = "idx_orders_order_date_status"
EXPECTED_COLUMNS = ("order_date", "status", "customer_id")


def _index_columns(conn: sqlite3.Connection, name: str) -> tuple[str, ...] | None:
    if conn.execute("SELECT 1 FROM sqlite_master WHERE type='index' AND name=?", (name,)).fetchone() is None:
        return None
    return tuple(r[2] for r in conn.execute(f"PRAGMA index_info({name})"))


def _build_v16_without_index(fixture: Path = V14_FIXTURE) -> None:
    """把夹具灌成「v16 形态但还没有 v17 索引」的库——也就是升级前的真实状态。"""
    init_db()
    with get_db() as conn:
        conn.executescript(fixture.read_text(encoding="utf-8"))
        conn.execute("DELETE FROM schema_version")
        conn.execute("INSERT INTO schema_version(version, notes) VALUES (16, 'simulated v16')")
        conn.execute(f"DROP INDEX IF EXISTS {INDEX_NAME}")


def _plan(conn: sqlite3.Connection, sql: str, params: tuple = ()) -> str:
    return " ".join(r[3] for r in conn.execute("EXPLAIN QUERY PLAN " + sql, params))


def test_current_version_is_17():
    """只加索引也是 schema 变更：版本必须推进，否则老库不会走迁移。"""
    assert CURRENT_SCHEMA_VERSION == 17


def test_fresh_database_ships_the_index():
    """全新库：`SCHEMA_SQL` 建库即带索引，列顺序与常量一致。"""
    init_db()
    with get_db() as conn:
        assert _index_columns(conn, INDEX_NAME) == EXPECTED_COLUMNS
        assert conn.execute("SELECT MAX(version) FROM schema_version").fetchone()[0] == CURRENT_SCHEMA_VERSION


def test_v16_database_gets_the_index_and_bumps_to_v17():
    """老库（v16 形态、无索引）：启动后索引出现、版本推进到 17、只推进一次。"""
    _build_v16_without_index()
    with get_db() as conn:
        assert _index_columns(conn, INDEX_NAME) is None

    init_db()

    with get_db() as conn:
        assert _index_columns(conn, INDEX_NAME) == EXPECTED_COLUMNS
        assert conn.execute("SELECT MAX(version) FROM schema_version").fetchone()[0] == 17
        # 版本表是 append-only：17 只出现一次，16 那次历史仍在。
        assert conn.execute("SELECT COUNT(*) FROM schema_version WHERE version=17").fetchone()[0] == 1
        assert conn.execute("SELECT COUNT(*) FROM schema_version WHERE version=16").fetchone()[0] == 1
        assert conn.execute("PRAGMA integrity_check").fetchone()[0] == "ok"


def test_migration_is_idempotent():
    """连跑三次：不报错、索引只有一个、版本行不重复堆叠。"""
    _build_v16_without_index()

    for _ in range(3):
        init_db()

    with get_db() as conn:
        assert _index_columns(conn, INDEX_NAME) == EXPECTED_COLUMNS
        assert conn.execute(
            "SELECT COUNT(*) FROM sqlite_master WHERE type='index' AND name=?", (INDEX_NAME,)
        ).fetchone()[0] == 1, "索引不得重复创建"
        assert conn.execute("SELECT COUNT(*) FROM schema_version WHERE version=17").fetchone()[0] == 1


def test_migration_does_not_touch_data():
    """只加索引：升级前后所有业务行逐字相同。"""
    _build_v16_without_index()
    with get_db() as conn:
        before = {t: [tuple(r) for r in conn.execute(f"SELECT * FROM {t} ORDER BY id")]
                  for t in ("orders", "order_items", "customers", "products")}

    init_db()

    with get_db() as conn:
        for table, rows in before.items():
            after = [tuple(r) for r in conn.execute(f"SELECT * FROM {table} ORDER BY id")]
            assert after == rows, f"{table} 的行被改动了"


def test_migration_skips_newer_databases():
    """版本门：程序比库旧时不得对别人的库动 DDL（与既有迁移同一规矩）。"""
    init_db()
    with get_db() as conn:
        conn.execute(f"DROP INDEX IF EXISTS {INDEX_NAME}")
        conn.execute("DELETE FROM schema_version")
        conn.execute(
            "INSERT INTO schema_version(version, notes) VALUES (?, 'from a newer program')",
            (CURRENT_SCHEMA_VERSION + 1,),
        )

    db_module.migrate_add_orders_order_date_index()

    with get_db() as conn:
        assert _index_columns(conn, INDEX_NAME) is None, "不得给更新版本的库加索引"


def test_migration_returns_early_for_brand_new_database(tmp_path, monkeypatch):
    """全新库（文件不存在）：迁移直接返回，不建库也不报错——交给 apply_schema。"""
    fresh = tmp_path / "fresh" / "erp.db"
    fresh.parent.mkdir(parents=True)
    monkeypatch.setattr(db_module, "db_path", lambda: fresh)

    db_module.migrate_add_orders_order_date_index()

    assert not fresh.exists(), "全新库不该由迁移函数创建"


def test_index_is_used_for_the_today_queries():
    """索引真的被用上：今日历史 / 工作台指标从 SCAN 变成 SEARCH USING INDEX。"""
    init_db()
    with get_db() as conn:
        conn.execute("INSERT INTO customers(id,name) VALUES (1,'虚构客户甲')")
        conn.execute(
            "INSERT INTO orders(order_no,customer_id,order_date,total_amount_cents,status,order_type)"
            " VALUES ('MD202612150001',1,'2026-12-15',10000,'saved','sale')"
        )
        conn.execute("INSERT INTO products(id,name,unit) VALUES (1,'虚构闸阀','个')")
        conn.execute(
            "INSERT INTO order_items(order_id,product_id,product_name,unit,quantity,"
            "unit_price_cents,subtotal_cents) VALUES (1,1,'虚构闸阀','个','1',10000,10000)"
        )

        cases = {
            "today_history": (
                "SELECT o.id FROM orders o WHERE o.order_date=? AND o.deleted_at IS NULL"
                " AND o.status IN ('saved','printed') AND o.order_type IN ('sale','return')"
                " ORDER BY o.id DESC",
                ("2026-12-15",),
            ),
            "dashboard": (
                "SELECT COALESCE(SUM(total_amount_cents),0) FROM orders"
                " WHERE order_date=? AND status IN ('saved','printed') AND deleted_at IS NULL",
                ("2026-12-15",),
            ),
        }
        for label, (sql, params) in cases.items():
            detail = _plan(conn, sql, params)
            assert "SCAN" not in detail, f"{label} 仍在全表扫描：{detail}"
            assert INDEX_NAME in detail, f"{label} 没用上新索引：{detail}"


def test_index_covers_customer_id_so_reconciliation_does_not_regress():
    """`customer_id` 必须是索引列 —— 少了它对账查询会明显退化。

    `WHERE customer_id=? AND order_date BETWEEN ? AND ?` 在 `(order_date, status)`
    上只能做日期范围扫描再逐行回表核对客户；`customer_id` 进索引后该查询的
    SELECT 列全被覆盖，不用回表。这条把「索引列」钉死，避免以后有人把它删掉。
    """
    assert EXPECTED_COLUMNS == ("order_date", "status", "customer_id")
    normalized = " ".join(db_module.ORDERS_ORDER_DATE_INDEX_SQL.split())
    assert "order_date, status, customer_id" in normalized, (
        f"索引列顺序被改动了，对账查询会退化：{normalized}"
    )


def test_schema_sql_and_migration_constant_agree():
    """两处 DDL 必须逐字一致：SCHEMA_SQL（新库）与迁移常量（老库）不能漂移。"""
    normalized_schema = " ".join(db_module.SCHEMA_SQL.split())
    normalized_const = " ".join(db_module.ORDERS_ORDER_DATE_INDEX_SQL.split())
    assert normalized_const in normalized_schema, (
        "SCHEMA_SQL 里的索引语句与 ORDERS_ORDER_DATE_INDEX_SQL 不一致，"
        "新库与升级库会长出两种索引定义"
    )
