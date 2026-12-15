"""对账台账（2026-12-08）：迁移、冻结、默认区间、之后已收、状态筛选与三处页面。

对应 `开发短计划/2026-12-08_对账台账_需求与执行计划.md`：
1. 幂等加列（不升 schema 版本），升级不丢数据、旧快照仍是草稿；
2. 出单冻结期初 / 本期净变动 / 本期末应收 —— 之后改单，台账与重打都不变；
3. 默认区间 = 上次已出单 end_date + 1 → 上一自然月末（跨年同样成立）；
4. 「之后已收」= 该单截止日之后的有效收款（客户级，截止日当天不算）；
5. 台账页状态筛选 + 客户列表「上次对账」列与「超过 30 天没对账」筛选 + 详情最近 3 次。
"""
from __future__ import annotations

import re
from datetime import date, timedelta

import pytest

from erp import create_app
from erp.db import get_db, init_db
from erp.services import accounting, reconciliation as service

ISSUE_COLUMNS = (
    "issued_at",
    "confirmed_at",
    "issued_start_balance_cents",
    "issued_net_change_cents",
    "issued_end_balance_cents",
    "issue_note",
)

_NO_SEQ = {"value": 0}


# ── 造数 ────────────────────────────────────────────────────────────────────

def _next_order_no(when: str) -> str:
    _NO_SEQ["value"] += 1
    return f"MD{when.replace('-', '')}{_NO_SEQ['value']:04d}"


def _seed_customer(name: str, prices: dict[str, str], opening_balance_cents: int = 0) -> int:
    """建客户 + 在指定日期各开一张销售单：`{"2026-11-21": "1000"}`（元）。"""
    init_db()
    customer_id = accounting.create_customer(name, opening_balance_cents=opening_balance_cents)
    product_id = accounting.create_product(f"台账商品-{name}", "个")
    for when, yuan in prices.items():
        accounting.create_order_from_typed_rows(
            customer_id,
            _next_order_no(when),
            [{"product_id": product_id, "product_name": "台账商品", "unit": "个",
              "unit_price_yuan": yuan, "quantity": "1"}],
            status="saved",
            order_date=when,
        )
    return customer_id


def _issue(customer_id: int, start: str = "", end: str = "", note: str = "") -> int:
    snapshot_id = service.create_reconciliation_snapshot(customer_id, start, end, "all")
    service.issue_snapshot(snapshot_id, note=note)
    return snapshot_id


def _row(snapshot_id: int) -> dict:
    with get_db() as conn:
        return dict(conn.execute("SELECT * FROM reconciliation_snapshots WHERE id=?", (snapshot_id,)).fetchone())


# ── 1. 迁移 ─────────────────────────────────────────────────────────────────

# v2 结构但**没有**台账六列：模拟「上一个版本建的库」。
PRE_LEDGER_TABLE_SQL = """
DROP TABLE reconciliation_snapshots;
CREATE TABLE reconciliation_snapshots (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    customer_id INTEGER NOT NULL REFERENCES customers(id),
    start_date TEXT NOT NULL DEFAULT '',
    end_date TEXT NOT NULL DEFAULT '',
    order_type_filter TEXT NOT NULL DEFAULT 'all'
        CHECK(order_type_filter IN ('all','sale','return','customer_return','purchase','purchase' || '_return')),
    scope_json TEXT NOT NULL,
    selected_json TEXT NOT NULL,
    scope_hash TEXT NOT NULL,
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    scope_version INTEGER NOT NULL DEFAULT 1 CHECK(scope_version IN (1,2))
);
"""


def test_migration_adds_issue_columns_without_touching_rows_and_is_idempotent():
    """幂等加列：旧库（v2 结构、没有台账六列）升级后列齐、旧行一字不动、可重复执行。"""
    from erp import db as db_module

    customer_id = _seed_customer("迁移客户", {"2026-11-21": "100"})
    with get_db() as conn:
        conn.executescript(PRE_LEDGER_TABLE_SQL)
        conn.execute(
            "INSERT INTO reconciliation_snapshots(id, customer_id, start_date, end_date, order_type_filter,"
            " scope_json, selected_json, scope_hash, created_at, updated_at, scope_version)"
            " VALUES (41, ?, '2026-11-01', '2026-11-30', 'all', '[]', '[]', 'legacy-hash',"
            " '2026-11-30 08:00:00', '2026-11-30 09:00:00', 2)",
            (customer_id,),
        )
        before = tuple(conn.execute("SELECT * FROM reconciliation_snapshots").fetchone())

    init_db()  # 升级
    with get_db() as conn:
        columns = {row["name"] for row in conn.execute("PRAGMA table_info(reconciliation_snapshots)")}
        after = tuple(conn.execute("SELECT * FROM reconciliation_snapshots WHERE id=41").fetchone())
        version = conn.execute("SELECT MAX(version) FROM schema_version").fetchone()[0]
    # 旧行原值保留（前 11 列逐字相同），新 6 列是「从未出单」的默认值。
    assert after[: len(before)] == before
    assert set(ISSUE_COLUMNS).issubset(columns)
    assert after[len(before):] == (None, None, None, None, None, "")
    # 加列不升版本：台账六列与当前 schema 结构兼容（旧版程序只是忽略这六列）。
    assert version == db_module.CURRENT_SCHEMA_VERSION

    init_db()  # 幂等：再跑两次不得重复加列 / 改数据
    init_db()
    with get_db() as conn:
        columns_again = [row["name"] for row in conn.execute("PRAGMA table_info(reconciliation_snapshots)")]
        assert tuple(conn.execute("SELECT * FROM reconciliation_snapshots WHERE id=41").fetchone()) == after
        assert conn.execute("SELECT MAX(version) FROM schema_version").fetchone()[0] == db_module.CURRENT_SCHEMA_VERSION
    assert [name for name in columns_again if name in ISSUE_COLUMNS] == list(ISSUE_COLUMNS)


def test_fresh_database_ships_the_issue_columns():
    """新库的建表语句里就有这六列（不是靠迁移补出来的）。"""
    init_db()
    with get_db() as conn:
        columns = [row["name"] for row in conn.execute("PRAGMA table_info(reconciliation_snapshots)")]
    assert [name for name in columns if name in ISSUE_COLUMNS] == list(ISSUE_COLUMNS)


# ── 2. 冻结 ─────────────────────────────────────────────────────────────────

def test_issue_freezes_the_three_balances_and_survives_a_later_order_edit():
    """出单冻结三数；之后改单：台账与重打仍是纸面值，页面算得出差额。"""
    customer_id = _seed_customer("冻结客户", {"2026-11-21": "1000"})
    snapshot_id = _issue(customer_id, "2026-11-01", "2026-11-30", note="11 月")

    frozen = _row(snapshot_id)
    assert frozen["issued_at"]
    assert frozen["confirmed_at"] is None
    assert frozen["issued_start_balance_cents"] == 0
    assert frozen["issued_net_change_cents"] == 100000
    assert frozen["issued_end_balance_cents"] == 100000
    assert frozen["issue_note"] == "11 月"
    # 冻结值与「按当前数据重算」此刻一致（同一套 ledger，不是另一套加减法）
    funds = service.snapshot_funds(snapshot_id)
    assert funds["frozen"] is True and funds["changed"] is False
    assert (funds["start_cents"], funds["net_cents"], funds["end_cents"]) == (0, 100000, 100000)

    # 改单：整单金额减 100 元（真实场景就是「改过那张单」）
    with get_db() as conn:
        order_id = conn.execute("SELECT id FROM orders ORDER BY id LIMIT 1").fetchone()["id"]
        conn.execute("UPDATE orders SET total_amount_cents = total_amount_cents - 10000 WHERE id=?", (order_id,))

    funds = service.snapshot_funds(snapshot_id)
    assert (funds["start_cents"], funds["net_cents"], funds["end_cents"]) == (0, 100000, 100000)  # 冻结值不动
    assert funds["current_end_cents"] == 90000
    assert funds["diff_end_cents"] == -10000
    assert funds["changed"] is True
    # 打印 / 重打同样用冻结值（纸面数是出单那一刻的）
    context = service.get_reconciliation_print_context(snapshot_id)
    assert context["snapshot"]["funds"]["end_balance_cents"] == 100000
    assert context["snapshot"]["funds"]["frozen"] is True
    assert context["snapshot"]["funds"]["scope_changed"] is True
    assert context["snapshot"]["issued_at"] == frozen["issued_at"]
    # 已出单的快照不因「查询结果已变化」拒绝打开（否则冻结值根本看不到）
    public = service.get_reconciliation_snapshot(snapshot_id)
    assert public["scope_changed"] is True
    assert public["issue"]["is_issued"] is True


def test_reprinted_paper_prints_the_frozen_three_lines():
    """重打的纸面三行 = 冻结值（出单后改单也不变），并注明「原于 … 出单」。"""
    from erp.utils import pdf as pdf_module
    from erp.utils.money import cents_to_yuan

    customer_id = _seed_customer("重打客户", {"2026-11-21": "1000"})
    snapshot_id = _issue(customer_id, "2026-11-01", "2026-11-30")
    with get_db() as conn:
        conn.execute("UPDATE orders SET total_amount_cents = total_amount_cents - 13766")
    app = create_app()
    with app.app_context():
        context = service.get_reconciliation_print_context(snapshot_id)
        html = pdf_module._render_reconciliation_template(
            "accounts/reconciliation_pdf.html",
            **context,
            config={"shop_name": "验收店", "print_order_phone": ""},
            cents_to_yuan=cents_to_yuan,
            format_quantity=lambda value, unit: str(value),
        )
    assert "本期末应收" in html and "¥1000.00" in html
    assert "本期净变动" in html and "+¥1000.00" in html
    assert "1000.00" in html
    assert f"原于 {_row(snapshot_id)['issued_at'][:16]} 出单" in html
    assert "此后区间内有单据被修改" in html


def test_issue_page_shows_frozen_values_recalc_and_diff():
    """页面级：出单后改单，三数卡显示冻结值 + 红字「按当前重算」+ 顶部红条差额。"""
    customer_id = _seed_customer("页面冻结客户", {"2026-11-21": "1000"})
    snapshot_id = _issue(customer_id, "2026-11-01", "2026-11-30")
    with get_db() as conn:
        conn.execute("UPDATE orders SET total_amount_cents = total_amount_cents - 13766")
    html = create_app().test_client().get(f"/accounts/reconciliation?snapshot_id={snapshot_id}").get_data(as_text=True)
    cards = [re.sub(r"<[^>]+>", "", value).replace(" ", "").strip() for value in
             re.findall(r'class="sum-value">(.*?)</div>', html, re.S)]
    assert cards == ["¥0.00", "+¥1000.00", "¥1000.00"], cards
    # 1000.00 − 137.66 = 862.34
    assert "按当前重算 ¥862.34" in html
    assert 'id="reconDiffWarn"' in html and "−¥137.66" in html
    assert 'id="reconIssueBar"' in html and "已出单" in html
    # 已出单：勾选与全选/取消全选都禁用，并给出「撤销出单」
    assert re.search(r'name="selected_ids"[^>]*checked disabled', html)
    assert re.search(r'id="selectAll"[^>]*disabled', html)
    assert re.search(r'id="clearAll"[^>]*disabled', html)
    assert 'id="reconUnissueButton"' in html


def test_issue_and_confirm_are_idempotent_and_unissue_clears_with_audit():
    customer_id = _seed_customer("出单状态客户", {"2026-11-21": "1000"})
    snapshot_id = _issue(customer_id, "2026-11-01", "2026-11-30")
    with pytest.raises(ValueError, match="已经出过单"):
        service.issue_snapshot(snapshot_id)

    service.confirm_snapshot(snapshot_id)
    confirmed = _row(snapshot_id)
    assert confirmed["confirmed_at"]
    assert service.issue_status(confirmed["issued_at"], confirmed["confirmed_at"]) == "confirmed"
    # 重复确认不改变时间（幂等）
    assert service.confirm_snapshot(snapshot_id)["already"] is True
    assert _row(snapshot_id)["confirmed_at"] == confirmed["confirmed_at"]

    service.unissue_snapshot(snapshot_id, reason="打错了")
    cleared = _row(snapshot_id)
    assert cleared["issued_at"] is None and cleared["confirmed_at"] is None
    assert cleared["issued_start_balance_cents"] is None
    assert cleared["issued_net_change_cents"] is None
    assert cleared["issued_end_balance_cents"] is None
    assert cleared["issue_note"] == ""
    with get_db() as conn:
        audit = conn.execute(
            "SELECT action, summary FROM audit_logs WHERE action='unissue_reconciliation' AND target_id=?",
            (str(snapshot_id),),
        ).fetchall()
    assert len(audit) == 1
    assert "打错了" in audit[0]["summary"]
    with pytest.raises(ValueError, match="还没有出单"):
        service.unissue_snapshot(snapshot_id)


def test_issued_snapshot_locks_selection_and_requires_unchanged_scope_to_issue():
    customer_id = _seed_customer("锁定客户", {"2026-11-21": "100", "2026-11-22": "200"})
    snapshot_id = _issue(customer_id, "2026-11-01", "2026-11-30")
    with pytest.raises(ValueError, match="撤销出单"):
        service.update_reconciliation_selection(snapshot_id, mode="all")
    with pytest.raises(ValueError, match="撤销出单"):
        service.toggle_reconciliation_selection(snapshot_id, "order:1", False)

    # 撤销后可以改；改单之后出单会被「查询结果已变化」拦下（与打印同一道校验）
    service.unissue_snapshot(snapshot_id)
    draft = service.create_reconciliation_snapshot(customer_id, "2026-11-01", "2026-11-30", "all")
    with get_db() as conn:
        conn.execute("UPDATE orders SET total_amount_cents = total_amount_cents + 1 WHERE id=1")
    with pytest.raises(ValueError, match="查询结果已变化"):
        service.issue_snapshot(draft)
    assert _row(draft)["issued_at"] is None


# ── 3. 默认区间 ─────────────────────────────────────────────────────────────

def test_default_range_follows_last_issued_cutoff():
    """上次对到 10-31（今天 12-08）→ 11-01 → 上一自然月末 11-30。"""
    customer_id = _seed_customer("默认区间客户", {"2026-10-15": "100", "2026-11-21": "100"})
    assert service.default_reconciliation_range(customer_id, today=date(2026, 12, 8)) == ("", "")
    _issue(customer_id, "2026-09-01", "2026-10-31")
    assert service.default_reconciliation_range(customer_id, today=date(2026, 12, 8)) == (
        "2026-11-01", "2026-11-30")


def test_default_range_crosses_the_year_boundary():
    """跨年：上次对到 2025-12-15 → 2025-12-16 → 2026-01-31（上一自然月末）。"""
    customer_id = _seed_customer("跨年客户", {"2025-12-10": "100"})
    _issue(customer_id, "2025-12-01", "2025-12-15")
    assert service.default_reconciliation_range(customer_id, today=date(2026, 2, 10)) == (
        "2025-12-16", "2026-01-31")
    # 上次已对到月底 → 结束日取今天（2026-01-05：01-01 → 01-05）
    other = _seed_customer("跨年客户2", {"2025-12-31": "100"})
    _issue(other, "2025-12-01", "2025-12-31")
    assert service.default_reconciliation_range(other, today=date(2026, 1, 5)) == (
        "2026-01-01", "2026-01-05")


def test_default_range_never_produces_start_after_end():
    """上次截止日就是今天（或更晚）时收成单日 —— 绝不给出非法区间。"""
    customer_id = _seed_customer("边界客户", {"2026-12-08": "100"})
    _issue(customer_id, "2026-12-01", "2026-12-08")
    start, end = service.default_reconciliation_range(customer_id, today=date(2026, 12, 8))
    assert start == "2026-12-09" and end == start
    # 这个区间能被 create_reconciliation_snapshot 接受（不会 400）
    assert service.create_reconciliation_snapshot(customer_id, start, end, "all")


def test_default_range_uses_latest_cutoff_even_if_older_paper_is_reissued():
    """补打一张更早区间的单，不该把「对到哪天」倒退。"""
    customer_id = _seed_customer(
        "补打客户", {"2026-09-20": "100", "2026-10-20": "100", "2026-11-21": "100"})
    _issue(customer_id, "2026-09-01", "2026-09-30")
    _issue(customer_id, "2026-10-01", "2026-10-31")
    _issue(customer_id, "2026-11-01", "2026-11-30")
    _issue(customer_id, "2026-09-05", "2026-09-30")  # 事后补一张更早的（不同区间 → 新快照）
    assert service.last_issued_for_customer(customer_id)["end_date"] == "2026-11-30"
    assert service.default_reconciliation_range(customer_id, today=date(2026, 12, 8)) == (
        "2026-12-01", "2026-12-08")


def test_reconcile_page_applies_default_range_only_when_dates_are_absent():
    """只给客户 → 用默认区间；显式传（哪怕两个都空）就尊重。"""
    customer_id = _seed_customer("页面默认区间客户", {"2026-10-20": "100"})
    _issue(customer_id, "2026-09-01", "2026-10-31")
    client = create_app().test_client()
    html = client.get(f"/accounts/reconciliation?customer_id={customer_id}").get_data(as_text=True)
    assert re.search(r'id="reconStart"[^>]*value="\d{4}-\d{2}-01"', html)
    blank = client.get(
        f"/accounts/reconciliation?customer_id={customer_id}&start_date=&end_date="
    ).get_data(as_text=True)
    assert re.search(r'id="reconStart"[^>]*value=""', blank)


# ── 4. 之后已收 ─────────────────────────────────────────────────────────────

def test_post_issue_payments_counts_only_payments_after_the_cutoff():
    customer_id = _seed_customer("之后已收客户", {"2026-11-21": "1000"})
    snapshot_id = _issue(customer_id, "2026-11-01", "2026-11-30")
    assert service.post_issue_payments(customer_id, "2026-11-30") == 0
    # 截止日当天不算「之后」
    accounting.add_payment(customer_id, 10000, payment_date="2026-11-30", method="现金")
    assert service.post_issue_payments(customer_id, "2026-11-30") == 0
    accounting.add_payment(customer_id, 50000, payment_date="2026-12-05", method="现金")
    assert service.post_issue_payments(customer_id, "2026-11-30") == 50000
    # 作废的收款不参与
    voided = accounting.add_payment(customer_id, 20000, payment_date="2026-12-06", method="现金")
    accounting.void_payment(voided, "验收作废")
    assert service.post_issue_payments(customer_id, "2026-11-30") == 50000
    # 台账与客户详情同步显示
    listing = service.list_issued_snapshots("", "issued")
    row = next(item for item in listing["rows"] if item["id"] == snapshot_id)
    assert row["post_issue_payment_cents"] == 50000
    assert row["end_balance_cents"] == 100000        # 纸面冻结值
    assert row["current_balance_cents"] == 40000     # 1000 − 100（11/30）− 500（12/05）
    assert service.customer_recent_reconciliations(customer_id)[0]["post_issue_payment_cents"] == 50000
    # 全历史快照（end_date 为空）没有「之后」，不重复计算
    all_time = _issue(customer_id)
    assert service.post_issue_payments(customer_id, "") == 0
    row = next(item for item in service.list_issued_snapshots("", "issued")["rows"] if item["id"] == all_time)
    assert row["post_issue_payment_cents"] == 0


# ── 5. 状态筛选 / 排序 / 台账页 ─────────────────────────────────────────────

def test_ledger_list_defaults_to_all_issued_and_filters_by_status():
    """默认「全部出单」= 出过单的都列（含已确认），草稿只在显式切换时出现。

    2026-12-08 修正：原来默认只列「未确认」，确认完一张它就从列表里消失，
    用户会以为刚确认的单没了。这里用测试把新语义钉住。
    """
    customer_id = _seed_customer("状态筛选客户", {"2026-11-21": "100"})
    draft_id = service.create_reconciliation_snapshot(customer_id, "2026-11-01", "2026-11-20", "all")
    issued_id = _issue(customer_id, "2026-11-01", "2026-11-30")
    confirmed_id = _issue(customer_id, "2026-11-01", "2026-11-29")
    service.confirm_snapshot(confirmed_id)

    # 默认调用（不传 status）必须同时看到未确认和已确认
    default_ids = [row["id"] for row in service.list_issued_snapshots("")["rows"]]
    assert issued_id in default_ids and confirmed_id in default_ids and draft_id not in default_ids

    issued_ids = [row["id"] for row in service.list_issued_snapshots("", "issued")["rows"]]
    assert issued_id in issued_ids and confirmed_id not in issued_ids and draft_id not in issued_ids
    assert [row["id"] for row in service.list_issued_snapshots("", "confirmed")["rows"]] == [confirmed_id]
    draft_ids = [row["id"] for row in service.list_issued_snapshots("", "draft")["rows"]]
    assert draft_id in draft_ids and issued_id not in draft_ids
    all_ids = [row["id"] for row in service.list_issued_snapshots("", "all")["rows"]]
    assert {issued_id, confirmed_id}.issubset(set(all_ids)) and draft_id not in all_ids
    assert all_ids[0] == confirmed_id  # 出单时间倒序
    labels = {row["id"]: row["status_label"] for row in service.list_issued_snapshots("", "all")["rows"]}
    assert labels[confirmed_id] == "对方已确认"
    assert labels[issued_id] == "已出单"
    # 客户名筛选（与客户页同一套 名称 / 拼音 口径）
    assert service.list_issued_snapshots("状态筛选", "issued")["rows"]
    assert service.list_issued_snapshots("不存在客户", "issued")["total"] == 0


def test_range_short_drops_the_year_unless_it_crosses():
    assert service.short_range("2026-11-01", "2026-11-30") == ("11-01 → 11-30", "2026-11-01 → 2026-11-30")
    assert service.short_range("2025-12-16", "2026-01-31") == (
        "2025-12-16 → 2026-01-31", "2025-12-16 → 2026-01-31")
    assert service.short_range("", "") == ("最早 → 最新", "最早 → 最新")


def test_ledger_page_renders_eight_columns_and_hides_drafts_by_default():
    customer_id = _seed_customer("台账页客户", {"2026-11-21": "1000"})
    snapshot_id = _issue(customer_id, "2026-11-01", "2026-11-30")
    service.create_reconciliation_snapshot(customer_id, "2026-11-01", "2026-11-20", "all")  # 草稿
    client = create_app().test_client()
    html = client.get("/accounts/reconciliations").get_data(as_text=True)
    thead = re.search(r"<thead>(.*?)</thead>", html, re.S).group(1)
    headers = [re.sub(r"<[^>]+>", "", cell).strip() for cell in re.findall(r"<th[^>]*>(.*?)</th>", thead, re.S)]
    assert headers == ["出单时间", "客户", "对账区间", "本期末应收", "之后已收", "当前余额", "状态", "操作"]
    colgroup = re.search(r"<colgroup>(.*?)</colgroup>", html, re.S).group(1)
    assert colgroup.count("<col") == 8
    assert f"snapshot_id={snapshot_id}" in html                    # 查看
    assert f"/accounts/reconciliation/pdf/{snapshot_id}" in html   # 重打
    assert f"/accounts/reconciliation/{snapshot_id}/unissue" in html  # 撤销
    assert "共 1 条" in html                                        # 草稿默认不列
    drafts = client.get("/accounts/reconciliations?status=draft").get_data(as_text=True)
    assert "共 1 条" in drafts and "草稿" in drafts
    # 归属：侧栏高亮仍是「账款管理」，不新增侧栏项
    assert re.search(r'class="active" href="/accounts/">', html)


# ── 6. 客户列表 / 客户详情 ──────────────────────────────────────────────────

def test_customer_list_shows_days_since_last_reconciliation_and_stale_filter():
    """上次对账列 +「欠款待对账」：有欠款且（从未对账 或 截止日 > 30 天）。

    2026-12-08 用户决定：从未对账但**有欠款**的客户也要进这个筛选（新装第一天
    全店都该出单）；余额 ≤ 0 的客户不进（该收的钱都没有，先要钱不是先对账）。
    """
    today = date.today()
    recent_cutoff = (today - timedelta(days=8)).isoformat()
    old_cutoff = (today - timedelta(days=60)).isoformat()
    recent_customer = _seed_customer("近期对账客户", {recent_cutoff: "100"})
    old_customer = _seed_customer("久未对账客户", {old_cutoff: "100"})
    # 这三家只靠「建了就有」参与页面筛选，用例后续按名字断言，不回查 id。
    _seed_customer("从未对账客户", {recent_cutoff: "100"})
    _seed_customer("零欠款客户", {})                       # 余额 0
    _seed_customer("多付客户", {}, opening_balance_cents=-10000)  # 余额 -100
    _issue(recent_customer, recent_cutoff, recent_cutoff)
    _issue(old_customer, old_cutoff, old_cutoff)

    client = create_app().test_client()
    html = client.get("/customers/").get_data(as_text=True)
    assert "<th>来源</th>" not in html and "<th>上次对账</th>" in html
    assert re.search(r"<colgroup>(.*?)</colgroup>", html, re.S).group(1).count("<col") == 7
    recent_row = re.search(r"近期对账客户(.*?)</tr>", html, re.S).group(1)
    assert re.search(rf"{recent_cutoff[5:]}\s*<span class=\"days\">\s*8\s*天", recent_row)
    assert f"上次对账截止 {recent_cutoff}" in recent_row
    old_row = re.search(r"久未对账客户(.*?)</tr>", html, re.S).group(1)
    assert "is-stale" in old_row and "60 天" in old_row
    never_row = re.search(r"从未对账客户(.*?)</tr>", html, re.S).group(1)
    # 从未对账 + 有欠款：两个类都要有 → 模板/CSS 才会给整格警示色（2026-12-08 用户要求）
    assert "从未对账" in never_row and "is-stale" in never_row and "is-never" in never_row
    zero_row = re.search(r"零欠款客户(.*?)</tr>", html, re.S).group(1)
    assert "is-never" in zero_row and "is-stale" not in zero_row, "零欠款不该被标成警示色"
    # 从未对账 + 有欠款 + 60 天 = 2 家；零欠款 / 多付即使从未对账也不算
    assert "欠款待对账（2）" in html

    stale = client.get("/customers/?quality=stale").get_data(as_text=True)
    assert "久未对账客户" in stale
    assert "从未对账客户" in stale
    assert "近期对账客户" not in stale
    assert "零欠款客户" not in stale
    assert "多付客户" not in stale


def test_customer_detail_lists_the_three_most_recent_reconciliations():
    today = date.today()
    order_date = (today - timedelta(days=70)).isoformat()
    customer_id = _seed_customer("详情对账客户", {order_date: "100"})
    start = (today - timedelta(days=75)).isoformat()
    created = []
    for offset in (40, 30, 20, 10):
        cutoff = (today - timedelta(days=offset)).isoformat()
        created.append(_issue(customer_id, start, cutoff))
    client = create_app().test_client()
    html = client.get(f"/customers/{customer_id}").get_data(as_text=True)
    assert "最近对账" in html
    rendered = re.findall(r'id="customerReconciliation(\d+)"', html)
    # 最近 3 次（出单时间倒序）＝ 最后出单的三张；最早那张（40 天前截止）不出现
    assert rendered == [str(item) for item in reversed(created[1:])], rendered
    assert "100.00" in html and "已出单" in html
    assert 'href="/accounts/reconciliations"' in html                                  # 查看全部台账
    assert f'href="/accounts/reconciliation?customer_id={customer_id}"' in html        # 去对账


def test_detail_page_shows_empty_state_when_never_reconciled():
    customer_id = _seed_customer("详情无对账客户", {"2026-11-21": "100"})
    html = create_app().test_client().get(f"/customers/{customer_id}").get_data(as_text=True)
    assert 'id="customerReconciliationsEmpty"' in html
    assert 'id="customerReconciliationLedgerLink"' in html


# ── 7. 老快照兼容 ───────────────────────────────────────────────────────────

def test_legacy_snapshots_without_issued_at_are_drafts_but_still_printable():
    """演示库那种「有快照、但从未出单」的旧数据：不进台账默认列表，仍可打开打印。"""
    customer_id = _seed_customer("旧快照客户", {"2026-11-21": "1000"})
    legacy_id = service.create_reconciliation_snapshot(customer_id, "2026-11-01", "2026-11-30", "all")
    assert service.list_issued_snapshots("", "issued")["total"] == 0
    assert [row["id"] for row in service.list_issued_snapshots("", "draft")["rows"]] == [legacy_id]
    public = service.get_reconciliation_snapshot(legacy_id)
    assert public["issue"]["is_issued"] is False and public["issue"]["status"] == "draft"
    assert service.validate_reconciliation_snapshot(legacy_id) is None
    client = create_app().test_client()
    assert client.get(f"/accounts/reconciliation/pdf/{legacy_id}").status_code == 200
    assert client.get(f"/accounts/reconciliation?snapshot_id={legacy_id}").status_code == 200
