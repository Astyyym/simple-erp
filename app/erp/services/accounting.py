from __future__ import annotations

from datetime import date
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
import hashlib
import json
import sqlite3
from typing import Iterable

from erp.db import get_db
from erp.utils.audit import log_action
from erp.utils.money import cents_to_yuan, line_subtotal_cents, yuan_to_cents
from erp.utils.pinyin import normalize_name_for_store, pinyin_fields as build_pinyin_fields
from erp.utils.quantity import format_quantity_3dp
from erp.services.product_registry import find_product_row, resolve_existing_product


def _validate_quantity(value) -> str:
    try:
        quantity = Decimal(str(value).strip())
    except (InvalidOperation, TypeError, ValueError):
        raise ValueError("数量必须是有效数字")
    if not quantity.is_finite() or quantity <= 0:
        raise ValueError("数量必须大于 0")
    return str(value).strip()


def _quantity_3dp(value) -> int:
    """Parse a business quantity without going through binary float."""
    try:
        quantity = Decimal(str(value).strip())
    except (InvalidOperation, TypeError, ValueError):
        raise ValueError("数量必须是有效数字") from None
    if not quantity.is_finite() or quantity <= 0:
        raise ValueError("数量必须大于 0")
    scaled = quantity * Decimal("1000")
    if scaled != scaled.to_integral_value():
        raise ValueError("数量最多保留3位小数")
    return int(scaled)


def _proportional_amount(total: int, numerator: int, denominator: int) -> int:
    return int(
        (Decimal(total) * Decimal(numerator) / Decimal(denominator)).quantize(Decimal("1"), rounding=ROUND_HALF_UP)
    )


def _payload_hash(payload: dict) -> str:
    body = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(body.encode("utf-8")).hexdigest()


def _submission_key(request_key: str | None, order_no: str) -> str:
    return (request_key or "").strip() or f"order:{order_no}"


def _existing_order_submission(conn, request_key: str, payload_hash: str) -> int | None:
    existing = conn.execute(
        "SELECT id, payload_hash FROM orders WHERE request_key=?",
        (request_key,),
    ).fetchone()
    if existing is None:
        return None
    if existing["payload_hash"] != payload_hash:
        raise ValueError("幂等键内容不一致")
    return int(existing["id"])


def _typed_order_payload(
    customer_id: int,
    order_no: str,
    rows: list[dict],
    status: str,
    order_date: str,
    notes: str,
    order_type: str,
    source_order_id: int | None = None,
) -> dict:
    canonical_rows = []
    for row in rows:
        name = normalize_product_name(row.get("product_name", ""))
        quantity_3dp = _quantity_3dp(row.get("quantity", ""))
        unit = str(row.get("unit", "")).strip() or "个"
        unit_price_cents = yuan_to_cents(row.get("unit_price_yuan", "0"))
        product_id = int(row["product_id"]) if row.get("product_id") else None
        canonical_rows.append({
            "product_id": product_id,
            "product_name": "" if product_id is not None else name,
            "unit": unit,
            "quantity_3dp": quantity_3dp,
            "unit_price_cents": unit_price_cents,
        })
    return {
        # 退货单可带「原销售单」作为**参考/追溯**（不约束明细行），所以必须进幂等摘要。
        "source_order_id": int(source_order_id) if source_order_id else None,
        "customer_id": int(customer_id),
        "order_date": order_date,
        "status": status,
        "order_type": order_type,
        "notes": notes,
        "rows": canonical_rows,
    }


# 名称长度上限：服务端校验与模板 `maxlength` 共用同一组常量（路由把它们传给模板，
# 见 `routes/customers.py` / `routes/products.py`）。否则「浏览器放过、服务端拒收」
# 会让用户白填一遍。D-E1 实测：没有上限时 200 个字的客户名能直接进库。
CUSTOMER_NAME_MAX_LENGTH = 60
PRODUCT_NAME_MAX_LENGTH = 80


class CustomerNameConflict(ValueError):
    """同名客户已存在 —— 这是**业务冲突**，不是程序错误，必须给用户两个出口。

    背景（D-P1 / B-B4 实测 5/5 稳定复现）：`customers.name` 上的 `UNIQUE` 索引
    与软删除残留一起，让「新建一个同名客户」整页变成 HTTP 500「服务器内部错误」，
    用户会以为软件坏了；同期商品重名却能好好提示「商品名称已存在」。
    本异常把「为什么建不了 + 去哪儿解决」一次说清：

    - 同名**活客户**在 → 带上 `customer_id` 与 `balance_cents`（视图层给「查看该客户」）；
    - 同名记录在**回收站** → `recycled=True`（视图层给「去回收站恢复」）。
    """

    def __init__(self, name: str, *, recycled: bool = False,
                 customer_id: int | None = None, balance_cents: int | None = None):
        self.name = name
        self.recycled = bool(recycled)
        self.customer_id = int(customer_id) if customer_id is not None else None
        self.balance_cents = int(balance_cents or 0)
        super().__init__(self.message)

    @property
    def message(self) -> str:
        """给用户看的那一句话（不含出口按钮，按钮由视图层按字段决定）。"""
        if self.recycled:
            return f"「{self.name}」在回收站，恢复后可继续使用。"
        return f"客户「{self.name}」已存在，当前余额 ¥{cents_to_yuan(self.balance_cents)}。"


def normalize_customer_name(name) -> str:
    """客户名称规范化：去首尾空白 + 非空 + 长度上限 1..60。

    D-P2/E1 实测：`create_customer` 此前把表单原文直接 INSERT，
    空串（`name=''`）与三个空格（`name='   '`）都能落库，列表里就是两行没有名字的客户。
    """
    text = str(name or "").strip()
    if not text:
        raise ValueError("客户名称不能为空")
    if len(text) > CUSTOMER_NAME_MAX_LENGTH:
        raise ValueError(
            f"客户名称最多 {CUSTOMER_NAME_MAX_LENGTH} 个字（当前 {len(text)} 个字），请删掉多余的字后重试"
        )
    return text


def customer_name_conflict(conn, name: str, *, exclude_customer_id: int | None = None) -> CustomerNameConflict | None:
    """查同名客户占用：返回冲突对象，None = 这个名字可以用。

    两个调用方共用它（新建 / 改名），保证「能不能用这个名字」只有一处判断。
    `TRIM(name)` 匹配：老库里可能存着带首尾空格的名称（早期版本没规范化），
    对用户来说「李」和「李 」是同一个客户，不能让它们共存成两行。
    命中多条时**活的优先**（已有活客户就直接说活客户，别先让人白跑一趟回收站）。
    `exclude_customer_id` 给改名用：改自己的电话/地址不该跟自己撞名。
    """
    sql = "SELECT id, deleted_at FROM customers WHERE TRIM(name)=?"
    params: list = [name]
    if exclude_customer_id is not None:
        sql += " AND id<>?"
        params.append(int(exclude_customer_id))
    sql += " ORDER BY (deleted_at IS NOT NULL) ASC, id ASC LIMIT 1"
    row = conn.execute(sql, params).fetchone()
    if row is None:
        return None
    if row["deleted_at"]:
        return CustomerNameConflict(name, recycled=True)
    # 余额口径直接复用 `customer_balance_map()`（账款页/列表页同一套加减法），
    # 不在这里另写一份，否则「已存在，当前余额」会和账款页给出两个数。
    balances = customer_balance_map(conn)
    return CustomerNameConflict(
        name,
        customer_id=int(row["id"]),
        balance_cents=balances.get(int(row["id"]), 0),
    )


def create_customer(name: str, phone: str = "", address: str = "", opening_balance_cents: int = 0) -> int:
    """新增客户档案。

    校验顺序：名称规范化（非空 + 长度）→ 同名占用检查 → 落库。
    最后仍兜一次 `sqlite3.IntegrityError`：唯一索引是权威，并发或 `TRIM` 漏网的名字
    也只能转成同一句人话（`CustomerNameConflict`），绝不再冒出 500 页面。
    """
    name = normalize_customer_name(name)
    initials, full = build_pinyin_fields(name)
    with get_db() as conn:
        conflict = customer_name_conflict(conn, name)
        if conflict is not None:
            raise conflict
        try:
            cur = conn.execute(
                "INSERT INTO customers(name, phone, address, opening_balance_cents, pinyin_initials, pinyin_full, name_norm, origin) VALUES (?, ?, ?, ?, ?, ?, ?, 'manual')",
                (name, phone, address, opening_balance_cents, initials, full, normalize_name_for_store(name)),
            )
        except sqlite3.IntegrityError as exc:
            conflict = customer_name_conflict(conn, name)
            raise (conflict or CustomerNameConflict(name)) from exc
        customer_id = cur.lastrowid
    log_action("create_customer", "customer", customer_id, f"新增客户: {name}")
    return int(customer_id)


def normalize_product_name(name: str) -> str:
    """商品身份 = 名称本身（v14 起型号已并进名称），去首尾空白 + 长度上限 1..80。"""
    normalized_name = str(name or "").strip()
    if not normalized_name:
        raise ValueError("商品名称不能为空")
    if len(normalized_name) > PRODUCT_NAME_MAX_LENGTH:
        raise ValueError(
            f"商品名称最多 {PRODUCT_NAME_MAX_LENGTH} 个字（当前 {len(normalized_name)} 个字），请删掉多余的字后重试"
        )
    return normalized_name


def normalize_product_brand(brand) -> str | None:
    """E-2：品牌是可选的自由文本；空白一律归一成 NULL，避免「空串」和「没填」两种假状态。"""
    text = "" if brand is None else str(brand).strip()
    return text or None


def create_product(name: str, unit: str, pinyin_initials: str = "", *, pinyin_full: str = "", brand=None) -> int:
    """新增商品档案。

    2026-10-15 起档案不再有「默认价」：售价唯一来源是开单学习出的客户专属价。
    2026-10-16（决策 ⑦/③）：安全库存字段与 `safety_stock_3dp` 列已随库存系统删除；
    `default_price_cents` 列同样已删，建档不再写它。
    """
    name = normalize_product_name(name)
    # 两列都从名称派生：调用方只给一列时，另一列也补齐（否则该列搜索永远不命中）。
    built_initials, built_full = build_pinyin_fields(name)
    pinyin_initials = pinyin_initials or built_initials
    pinyin_full = pinyin_full or built_full
    with get_db() as conn:
        try:
            cur = conn.execute(
                "INSERT INTO products(name, unit, pinyin_initials, pinyin_full, name_norm, origin, brand) VALUES (?, ?, ?, ?, ?, 'manual', ?)",
                (name, unit, pinyin_initials, pinyin_full, normalize_name_for_store(name), normalize_product_brand(brand)),
            )
        except sqlite3.IntegrityError as exc:
            if "idx_products_business_identity" in str(exc) or "UNIQUE constraint failed: index" in str(exc):
                raise ValueError("商品名称已存在") from exc
            raise
        product_id = cur.lastrowid
    log_action("create_product", "product", product_id, f"新增商品: {name}")
    return int(product_id)


_BRAND_UNSET = object()


def update_product_record(product_id: int, name: str, unit: str, *, brand=_BRAND_UNSET) -> None:
    """更新商品档案（不含售价与安全库存：两者都已下线）。

    2026-10-16：库存已删除 → 原先「库存已启用则单位锁定」的检查随库存系统一并取消；
    安全库存参数与写库同样移除（决策 ⑦）。
    """
    name = normalize_product_name(name)
    with get_db() as conn:
        current = conn.execute("SELECT unit FROM products WHERE id=? AND deleted_at IS NULL", (product_id,)).fetchone()
        if current is None:
            raise ValueError("商品不存在")
        try:
            initials, full = build_pinyin_fields(name)
            if brand is _BRAND_UNSET:
                # 调用方没提供品牌 → 保持原值（旧调用点/局部更新不误清品牌）。
                cursor = conn.execute(
                    """
                    UPDATE products
                    SET name=?, unit=?, pinyin_initials=?, pinyin_full=?, name_norm=?, updated_at=CURRENT_TIMESTAMP
                    WHERE id=? AND deleted_at IS NULL
                    """,
                    (name, unit, initials, full, normalize_name_for_store(name), product_id),
                )
            else:
                cursor = conn.execute(
                    """
                    UPDATE products
                    SET name=?, unit=?, pinyin_initials=?, pinyin_full=?, name_norm=?, brand=?, updated_at=CURRENT_TIMESTAMP
                    WHERE id=? AND deleted_at IS NULL
                    """,
                    (name, unit, initials, full, normalize_name_for_store(name), normalize_product_brand(brand), product_id),
                )
        except sqlite3.IntegrityError as exc:
            if "idx_products_business_identity" in str(exc) or "UNIQUE constraint failed: index" in str(exc):
                raise ValueError("商品名称已存在") from exc
            raise
        if cursor.rowcount == 0:
            raise ValueError("商品不存在")


def set_customer_price(customer_id: int, product_id: int, price_cents: int) -> None:
    with get_db() as conn:
        conn.execute(
            """
            INSERT INTO customer_prices(customer_id, product_id, price_cents)
            VALUES (?, ?, ?)
            ON CONFLICT(customer_id, product_id) DO UPDATE SET price_cents=excluded.price_cents, updated_at=CURRENT_TIMESTAMP
            """,
            (customer_id, product_id, price_cents),
        )
    log_action("edit_customer_price", "customer_price", f"{customer_id}:{product_id}", f"设置客户专属价格 {price_cents} 分")


def price_for_customer(customer_id: int, product_id: int) -> int | None:
    """该客户对该商品的**专属价**（分）；没有专属价返回 `None`。

    2026-10-15 起档案不再有「默认价」可回落：售价唯一来源 = 开单学习出的客户专属价。
    商品不存在仍然报错（调用方按「商品不存在」处理），但「商品存在、该客户没价」是**正常的无价**，
    不是错误 —— 由调用方决定是留空手输还是拒单。
    """
    with get_db() as conn:
        row = conn.execute(
            "SELECT price_cents FROM customer_prices WHERE customer_id=? AND product_id=?",
            (customer_id, product_id),
        ).fetchone()
        if row:
            return int(row["price_cents"])
        product = conn.execute("SELECT id FROM products WHERE id=?", (product_id,)).fetchone()
        if product is None:
            raise ValueError(f"商品不存在: {product_id}")
        return None


def create_order(customer_id: int, order_no: str, items: Iterable[dict], status: str = "draft", order_date: str | None = None, notes: str = "") -> int:
    if status not in {"draft", "saved"}:
        raise ValueError("新建订单只能是 draft 或 saved")
    order_date = order_date or date.today().isoformat()
    prepared = []
    total = 0
    with get_db() as conn:
        for item in items:
            product = conn.execute("SELECT * FROM products WHERE id=?", (item["product_id"],)).fetchone()
            if product is None:
                raise ValueError(f"商品不存在: {item['product_id']}")
            # 取价（2026-10-15 定案）：行内已给单价就用行内值；行内没给时只认该客户的专属价，
            # 没有专属价**明确报错**（不静默落 0，也不回落档案价——档案已无售价字段）。
            unit_price_cents = item.get("unit_price_cents")
            if unit_price_cents is None:
                unit_price_cents = price_for_customer(customer_id, int(item["product_id"]))
                if unit_price_cents is None:
                    raise ValueError("该客户对此商品暂无专属价，请在导入文件中填写单价")
            unit_price_cents = int(unit_price_cents)
            quantity = _validate_quantity(item["quantity"])
            subtotal = line_subtotal_cents(quantity, unit_price_cents)
            total += subtotal
            prepared.append((item["product_id"], product["name"], product["unit"], quantity, unit_price_cents, subtotal))
        cur = conn.execute(
            "INSERT INTO orders(order_no, customer_id, order_date, total_amount_cents, status, notes) VALUES (?, ?, ?, ?, ?, ?)",
            (order_no, customer_id, order_date, total, status, notes),
        )
        order_id = int(cur.lastrowid)
        conn.executemany(
            "INSERT INTO order_items(order_id, product_id, product_name, unit, quantity, unit_price_cents, subtotal_cents) VALUES (?, ?, ?, ?, ?, ?, ?)",
            [(order_id, *row) for row in prepared],
        )
    log_action("create_order", "order", order_id, f"新增订单 {order_no}，状态 {status}，金额 {total} 分")
    return order_id


def _upsert_product_and_customer_price(conn, customer_id: int, product_name: str, unit: str, unit_price_cents: int, *, order_no: str = "", learn_price: bool = True) -> int:
    product_name = normalize_product_name(product_name)
    # 2026-11-05：按名称查库改走容错查找（全/半角、空格差异也能命中），
    # 避免商品管理里刚加的同名商品因写法差异被当成「全新商品」重复建档。
    product = find_product_row(conn, product_name)
    if product is None:
        initials, full = build_pinyin_fields(product_name)
        cur_product = conn.execute(
            # 2026-10-16 v15：`default_price_cents` 列已随库存系统删除，建档不再写它。
            "INSERT INTO products(name, unit, pinyin_initials, pinyin_full, name_norm, usage_count, origin) VALUES (?, ?, ?, ?, ?, 1, 'order')",
            (product_name, unit, initials, full, normalize_name_for_store(product_name)),
        )
        new_id = int(cur_product.lastrowid)
        # G-0b：自动建档必须留痕，否则事后无法追溯是谁/哪张单建出来的。
        log_action(
            "auto_create_product",
            "product",
            new_id,
            f"开单自动建档商品：{product_name}，来源 {order_no}".strip() if order_no else f"开单自动建档商品：{product_name}".strip(),
            conn=conn,
        )
        # 新建档案也要学习（2026-10-15）：售价唯一来源 = 客户专属价，建档不再写档案价，
        # 若这里不学，第一次成交的价就丢了，下一单还是空的。
        # 2026-11-05：只有销售路径学价；退货/退拿货不写客户专属价。
        if learn_price:
            _learn_customer_price(conn, customer_id, new_id, unit_price_cents)
        return new_id
    product_id = int(product["id"])
    if product["deleted_at"] is not None:
        # G-9：命中回收站档案 → 复用并恢复可见性（不再报错），并留痕便于用户察觉。
        conn.execute(
            "UPDATE products SET deleted_at=NULL, delete_reason='', unit=?, usage_count=usage_count+1, updated_at=CURRENT_TIMESTAMP WHERE id=?",
            (unit, product_id),
        )
        log_action(
            "restore_product_on_order",
            "product",
            product_id,
            f"开单复用回收站商品档案并恢复可见性：{product_name}".strip(),
            conn=conn,
        )
        if learn_price:
            _learn_customer_price(conn, customer_id, product_id, unit_price_cents)
        return product_id
    conn.execute(
        "UPDATE products SET unit=?, usage_count=usage_count+1, updated_at=CURRENT_TIMESTAMP WHERE id=?",
        (unit, product_id),
    )
    if learn_price:
        _learn_customer_price(conn, customer_id, product_id, unit_price_cents)
    return product_id


def _learn_customer_price(conn, customer_id: int, product_id: int, unit_price_cents: int) -> None:
    """手输价 **> 0** 就写客户专属价（2026-10-15 新口径：0 元不学，也不再拿档案价比对）。"""
    if unit_price_cents > 0:
        conn.execute(
            """
            INSERT INTO customer_prices(customer_id, product_id, price_cents)
            VALUES (?, ?, ?)
            ON CONFLICT(customer_id, product_id) DO UPDATE SET price_cents=excluded.price_cents, updated_at=CURRENT_TIMESTAMP
            """,
            (customer_id, product_id, unit_price_cents),
        )


def _select_existing_product(conn, customer_id: int, product_id, unit_price_cents: int, unit: str = "", *, learn_price: bool = True) -> tuple[int, str, str]:
    """选中已有商品：以**提交的单位**为准（空则回落档案单位），并同步商品档案单位。

    决策（2026-10-12 §4.1 / §六 #14）：门店实际动作是「输入商品名 → 命中 → 改单位」，
    历史上这里直接返回 `product["unit"]`，把用户输入的单位整条丢弃且无提示。
    现在与手输路径 `_upsert_product_and_customer_price` 行为统一：都以提交值为准，
    同时写明细 + 同步 `products.unit`。
    """
    try:
        product_id = int(product_id)
    except (TypeError, ValueError):
        raise ValueError("必须选择具体商品") from None
    product = conn.execute(
        "SELECT id, name, unit, deleted_at FROM products WHERE id=?",
        (product_id,),
    ).fetchone()
    if product is None or product["deleted_at"] is not None:
        raise ValueError("商品不存在或已删除")
    effective_unit = str(unit or "").strip() or str(product["unit"] or "")
    conn.execute(
        "UPDATE products SET unit=?, usage_count=usage_count+1, updated_at=CURRENT_TIMESTAMP WHERE id=?",
        (effective_unit, product_id),
    )
    # 学习口径与手输路径共用同一个函数（> 0 才写），避免两处漂移。
    # 2026-11-05：退货/退拿货不学客户专属价（退货按原销售单价退、退拿货按原拿货单价退），
    # 只有销售路径（learn_price=True）才写客户专属价。
    if learn_price:
        _learn_customer_price(conn, customer_id, product_id, unit_price_cents)
    return int(product["id"]), product["name"], effective_unit


def create_order_from_typed_rows(
    customer_id: int,
    order_no: str,
    rows: Iterable[dict],
    status: str = "draft",
    order_date: str | None = None,
    notes: str = "",
    order_type: str = "sale",
    request_key: str | None = None,
    source_order_id: int | None = None,
    enforce_existing_products: bool = False,
) -> int:
    """Create an order from Excel-like typed rows.

    Each row may contain product_name, unit, unit_price_yuan and quantity.
    Unknown products are saved into products as the operator's product dictionary.
    Existing products with the same name are updated with the latest typed unit/price,
    while each order item keeps its own historical snapshot.

    `source_order_id`（2026-10-13）：退货单可带一个**只作参考 / 追溯**的原销售单 ——
    明细行不必逐行关联（允许手输），此时不走来源分摊路径，但单据上仍记住原单号。
    """
    if status not in {"draft", "saved"}:
        raise ValueError("新建订单只能是 draft 或 saved")
    if order_type not in {"sale", "return"}:
        raise ValueError("单据类型不合法")
    sign = -1 if order_type == "return" else 1
    order_date = order_date or date.today().isoformat()
    rows = list(rows)
    if source_order_id and order_type != "return":
        source_order_id = None
    if source_order_id:
        with get_db() as conn:
            source = conn.execute(
                "SELECT id, order_date, customer_id FROM orders "
                "WHERE id=? AND order_type='sale' AND status IN ('saved','printed') AND deleted_at IS NULL",
                (source_order_id,),
            ).fetchone()
        if source is None:
            raise ValueError("退货来源必须是有效销售单")
        if int(source["customer_id"]) != int(customer_id):
            raise ValueError("退货来源必须是同一客户的销售单")
        if order_date < source["order_date"]:
            raise ValueError("退货日期不能早于原销售日期")
    request_key = _submission_key(request_key, order_no)
    payload = _typed_order_payload(customer_id, order_no, rows, status, order_date, notes or "", order_type, source_order_id)
    payload_hash = _payload_hash(payload)
    prepared = []
    total = 0
    with get_db() as conn:
        conn.execute("BEGIN IMMEDIATE")
        existing_id = _existing_order_submission(conn, request_key, payload_hash)
        if existing_id is not None:
            return existing_id
        if status == "saved" and order_type == "sale":
            pass
        for row in rows:
            raw_product_name = str(row.get("product_name", ""))
            if not raw_product_name.strip():
                continue
            product_name = normalize_product_name(raw_product_name)
            quantity = _validate_quantity(row.get("quantity", ""))
            raw_unit = str(row.get("unit", "")).strip()
            unit = raw_unit or "个"
            unit_price_cents = yuan_to_cents(row.get("unit_price_yuan", "0"))
            if row.get("product_id"):
                # 选中路径：提交空单位时回落**商品档案**单位（而非硬编码「个」）
                product_id, product_name, unit = _select_existing_product(
                    conn, customer_id, row["product_id"], unit_price_cents, raw_unit,
                    learn_price=(order_type == "sale"),
                )
            elif order_type == "return" and enforce_existing_products:
                # 2026-11-05 用户口径：退货单**不自动建档**，只能选已建档商品。
                # 路由层对退货单传 enforce_existing_products=True 打开本分支：
                # 仍按名称实时查库（容错），让「商品管理里刚加的同名商品」保存时能命中；
                # 查不到就拒单，绝不偷建档案。
                existing = resolve_existing_product(conn, product_name)
                if existing is None:
                    raise ValueError("退货单只能选择已建档商品，请先到「商品管理」建档")
                product_id = int(existing["id"])
                product_name = existing["name"]
                unit = raw_unit or str(existing["unit"] or "") or "个"
            else:
                product_id = _upsert_product_and_customer_price(conn, customer_id, product_name, unit, unit_price_cents, order_no=order_no, learn_price=(order_type == "sale"))
            subtotal = line_subtotal_cents(quantity, unit_price_cents)
            total += subtotal * sign
            # 元组顺序：product_id, product_name, unit, quantity, unit_price_cents, subtotal
            prepared.append((product_id, product_name, unit, quantity, unit_price_cents, subtotal))
        cur = conn.execute(
            """
            INSERT INTO orders(
                order_no, customer_id, order_date, total_amount_cents, status, order_type,
                notes, request_key, payload_hash, source_order_id
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (order_no, customer_id, order_date, total, status, order_type, notes, request_key, payload_hash, source_order_id),
        )
        order_id = int(cur.lastrowid)
        # v15（决策 ②/③）：销售/退货都不再过账库存、不再写成本快照列。
        conn.executemany(
            """
            INSERT INTO order_items(
                order_id, product_id, product_name, unit, quantity,
                unit_price_cents, subtotal_cents
            ) VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            [(order_id, *item) for item in prepared],
        )
    log_action("create_order", "order", order_id, f"录入式新增订单 {order_no}，状态 {status}，金额 {total} 分")
    return order_id


def _prepare_return_items(
    conn,
    source_order_id: int,
    rows: list[dict],
    customer_id: int,
    order_date: str,
    *,
    exclude_order_id: int | None = None,
) -> list[dict]:
    """整备「来源绑定」退货明细。

    `exclude_order_id`：正在被重编辑的那张退货单本身要从「已退数量」里排除，
    否则它的既有数量会占掉自己的可退额度，正式单重编辑必然报「超过可退数量」
    （决策 ④ 放开正式单编辑后必须显式排除自己）。
    """
    source = conn.execute(
        """
        SELECT * FROM orders
        WHERE id=? AND order_type='sale' AND customer_id=? AND deleted_at IS NULL
          AND status IN ('saved', 'printed')
        """,
        (source_order_id, customer_id),
    ).fetchone()
    if source is None:
        other_source = conn.execute("SELECT customer_id, order_type, status FROM orders WHERE id=? AND deleted_at IS NULL", (source_order_id,)).fetchone()
        if other_source is not None and other_source["customer_id"] != customer_id:
            raise ValueError("退货来源必须是同一客户的销售单")
        raise ValueError("退货来源必须是有效销售单")
    if order_date < source["order_date"]:
        raise ValueError("退货日期不能早于原销售日期")
    if order_date > date.today().isoformat():
        raise ValueError("退货日期不能晚于今天")
    if not rows:
        raise ValueError("退货单至少需要一行原销售商品")

    source_ids = []
    for raw in rows:
        try:
            source_ids.append(int(raw.get("source_item_id")))
        except (TypeError, ValueError):
            raise ValueError("退货必须选择原销售明细") from None
    if len(source_ids) != len(set(source_ids)):
        raise ValueError("同一退货单不能重复选择原销售明细")
    placeholders = ",".join("?" for _ in source_ids)
    source_items = conn.execute(
        f"SELECT * FROM order_items WHERE order_id=? AND id IN ({placeholders}) ORDER BY id",
        [source_order_id, *source_ids],
    ).fetchall()
    by_id = {int(item["id"]): item for item in source_items}
    if len(by_id) != len(source_ids):
        raise ValueError("原销售明细不存在")

    prepared = []
    for raw in rows:
        source_item_id = int(raw["source_item_id"])
        source_item = by_id[source_item_id]
        original_quantity = _quantity_3dp(source_item["quantity"])
        requested_quantity = _quantity_3dp(raw.get("quantity"))
        previous_rows = conn.execute(
            """
            SELECT oi.quantity, oi.subtotal_cents
            FROM order_items oi
            JOIN orders r ON r.id=oi.order_id
            WHERE r.source_order_id=? AND r.order_type='return'
              AND r.status IN ('saved', 'printed') AND r.deleted_at IS NULL
              AND oi.source_item_id=?
              AND (? IS NULL OR r.id != ?)
            """,
            (source_order_id, source_item_id, exclude_order_id, exclude_order_id),
        ).fetchall()
        previous_quantity = sum(_quantity_3dp(row["quantity"]) for row in previous_rows)
        available = original_quantity - previous_quantity
        if requested_quantity > available:
            raise ValueError("退货数量超过可退数量")
        cumulative_quantity = previous_quantity + requested_quantity
        original_amount = int(source_item["subtotal_cents"])
        previous_amount = sum(int(row["subtotal_cents"]) for row in previous_rows)
        if cumulative_quantity == original_quantity:
            cumulative_amount = original_amount
        else:
            cumulative_amount = _proportional_amount(original_amount, cumulative_quantity, original_quantity)
        submitted_unit = str(raw.get("unit") or "").strip()
        prepared.append({
            "source_item_id": source_item_id,
            "product_id": int(source_item["product_id"]),
            "product_name": source_item["product_name"],
            # §4.3 / #20：来源带入默认沿用源销售单快照单位；表单提交了不同值则以提交值为准。
            "unit": submitted_unit or source_item["unit"],
            "quantity": str(raw.get("quantity")).strip(),
            "quantity_3dp": requested_quantity,
            "unit_price_cents": int(source_item["unit_price_cents"]),
            "subtotal_cents": cumulative_amount - previous_amount,
        })
    return prepared


def create_return_order_from_source(
    customer_id: int,
    order_no: str,
    source_order_id: int,
    rows: list[dict],
    *,
    status: str = "saved",
    order_date: str | None = None,
    notes: str = "",
    request_key: str | None = None,
) -> int:
    """Create a return tied to one sale（v15 起不再回冲库存，决策 ②/③）。"""
    if status not in {"draft", "saved"}:
        raise ValueError("新建退货单只能是草稿或正式保存")
    order_date = (order_date or date.today().isoformat()).strip()
    try:
        date.fromisoformat(order_date)
    except ValueError:
        raise ValueError("退货日期格式无效") from None
    request_key = _submission_key(request_key, order_no)
    payload = {
        "customer_id": int(customer_id),
        "source_order_id": int(source_order_id),
        "status": status,
        "order_date": order_date,
        "notes": notes or "",
        "rows": [
            {"source_item_id": int(row["source_item_id"]), "quantity_3dp": _quantity_3dp(row.get("quantity")),
             "unit": str(row.get("unit") or "").strip()}
            for row in rows
        ],
    }
    payload_hash = _payload_hash(payload)
    with get_db() as conn:
        conn.execute("BEGIN IMMEDIATE")
        existing_id = _existing_order_submission(conn, request_key, payload_hash)
        if existing_id is not None:
            return existing_id
        prepared = _prepare_return_items(conn, int(source_order_id), rows, int(customer_id), order_date)
        total_amount = sum(item["subtotal_cents"] for item in prepared)
        cur = conn.execute(
            """
            INSERT INTO orders(
                order_no, customer_id, order_date, total_amount_cents, status, order_type, notes,
                source_order_id, request_key, payload_hash
            ) VALUES (?, ?, ?, ?, ?, 'return', ?, ?, ?, ?)
            """,
            (order_no, customer_id, order_date, -total_amount, status, notes, source_order_id, request_key, payload_hash),
        )
        order_id = int(cur.lastrowid)
        conn.executemany(
            """
            INSERT INTO order_items(
                order_id, product_id, product_name, unit, quantity,
                unit_price_cents, subtotal_cents, source_item_id
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            [
                (
                    order_id, item["product_id"], item["product_name"], item["unit"], item["quantity"],
                    item["unit_price_cents"], item["subtotal_cents"], item["source_item_id"],
                )
                for item in prepared
            ],
        )
        log_action("create_return_order", "order", order_id, f"新增退货单 {order_no}", conn=conn)
        return order_id


def update_return_draft_from_source(
    order_id: int,
    rows: list[dict],
    *,
    status: str,
    order_date: str,
    notes: str = "",
    expected_version: int | None = None,
) -> None:
    """Edit a source-linked return, whatever its current status.

    2026-10-16（决策 ④）：正式退货单编辑锁已撤（原先只有草稿可改）；
    v15 起编辑不再过账/回冲库存（决策 ②/③）。
    """
    if status not in {"draft", "saved"}:
        raise ValueError("退货单只能保存为草稿或正式保存")
    with get_db() as conn:
        conn.execute("BEGIN IMMEDIATE")
        order = conn.execute(
            "SELECT * FROM orders WHERE id=? AND order_type='return' AND deleted_at IS NULL",
            (order_id,),
        ).fetchone()
        if order is None:
            raise ValueError("退货单不存在")
        if expected_version is not None and int(order["version"]) != int(expected_version):
            raise ValueError("版本冲突，请刷新后重试")
        prepared = _prepare_return_items(
            conn, int(order["source_order_id"]), rows, int(order["customer_id"]), order_date,
            exclude_order_id=order_id,
        )
        total_amount = sum(item["subtotal_cents"] for item in prepared)
        conn.execute(
            "UPDATE orders SET order_date=?, total_amount_cents=?, status=?, notes=?, version=version+1, updated_at=CURRENT_TIMESTAMP WHERE id=?",
            (order_date, -total_amount, status, notes, order_id),
        )
        conn.execute("DELETE FROM order_items WHERE order_id=?", (order_id,))
        conn.executemany(
            """
            INSERT INTO order_items(
                order_id, product_id, product_name, unit, quantity,
                unit_price_cents, subtotal_cents, source_item_id
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            [
                (
                    order_id, item["product_id"], item["product_name"], item["unit"], item["quantity"],
                    item["unit_price_cents"], item["subtotal_cents"], item["source_item_id"],
                )
                for item in prepared
            ],
        )
        log_action("edit_return_order", "order", order_id, f"编辑退货单 {order['order_no']}", conn=conn)


def update_order_from_typed_rows(
    order_id: int,
    customer_id: int,
    order_no: str,
    rows: Iterable[dict],
    status: str,
    order_date: str,
    notes: str = "",
    order_type: str | None = None,
    expected_version: int | None = None,
    enforce_existing_products: bool = False,
) -> None:
    """Replace an existing order's header/items using the same editable table rows."""
    if status not in {"draft", "saved", "printed"}:
        raise ValueError("订单状态不合法")
    prepared = []
    total = 0
    with get_db() as conn:
        conn.execute("BEGIN IMMEDIATE")
        existing = conn.execute("SELECT order_type, status, version FROM orders WHERE id=? AND deleted_at IS NULL", (order_id,)).fetchone()
        if existing is None:
            raise ValueError("订单不存在")
        if expected_version is not None and int(existing["version"]) != int(expected_version):
            raise ValueError("版本冲突，请刷新后重试")
        order_type = order_type or existing["order_type"]
        if order_type not in {"sale", "return"}:
            raise ValueError("单据类型不合法")
        # 2026-10-16（决策 ④）：原先的「库存已过账 → 经济字段不能重编辑」检查已撤——
        # 库存系统删除后不再有过账概念，所有单据（含正式单）都可重编辑。
        sign = -1 if order_type == "return" else 1
        for row in rows:
            raw_product_name = str(row.get("product_name", ""))
            if not raw_product_name.strip():
                continue
            product_name = normalize_product_name(raw_product_name)
            quantity = _validate_quantity(row.get("quantity", ""))
            raw_unit = str(row.get("unit", "")).strip()
            unit = raw_unit or "个"
            unit_price_cents = yuan_to_cents(row.get("unit_price_yuan", "0"))
            if row.get("product_id"):
                # 选中路径：提交空单位时回落**商品档案**单位（而非硬编码「个」）
                product_id, product_name, unit = _select_existing_product(
                    conn, customer_id, row["product_id"], unit_price_cents, raw_unit,
                    learn_price=(order_type == "sale"),
                )
            elif order_type == "return" and enforce_existing_products:
                # 2026-11-05：退货重编辑同样不自动建档、不学客户价。
                existing = resolve_existing_product(conn, product_name)
                if existing is None:
                    raise ValueError("退货单只能选择已建档商品，请先到「商品管理」建档")
                product_id = int(existing["id"])
                product_name = existing["name"]
                unit = raw_unit or str(existing["unit"] or "") or "个"
            else:
                product_id = _upsert_product_and_customer_price(conn, customer_id, product_name, unit, unit_price_cents, order_no=order_no, learn_price=(order_type == "sale"))
            subtotal = line_subtotal_cents(quantity, unit_price_cents)
            total += subtotal * sign
            # 元组顺序：order_id, product_id, product_name, unit, quantity, unit_price_cents, subtotal
            prepared.append((order_id, product_id, product_name, unit, quantity, unit_price_cents, subtotal))
        conn.execute(
            "UPDATE orders SET order_no=?, customer_id=?, order_date=?, total_amount_cents=?, status=?, order_type=?, notes=?, version=version+1, updated_at=CURRENT_TIMESTAMP WHERE id=?",
            (order_no, customer_id, order_date, total, status, order_type, notes, order_id),
        )
        conn.execute("DELETE FROM order_items WHERE order_id=?", (order_id,))
        conn.executemany(
            "INSERT INTO order_items(order_id, product_id, product_name, unit, quantity, unit_price_cents, subtotal_cents) VALUES (?, ?, ?, ?, ?, ?, ?)",
            prepared,
        )
    log_action("edit_order", "order", order_id, f"重编辑订单 {order_no}，状态 {status}，金额 {total} 分")


def mark_order_printed(order_id: int) -> None:
    with get_db() as conn:
        conn.execute("UPDATE orders SET status='printed', print_count=print_count+1, version=version+1, updated_at=CURRENT_TIMESTAMP WHERE id=? AND status IN ('saved','printed')", (order_id,))
    log_action("print_order", "order", order_id, "用户确认打印/补打订单")


def void_order(order_id: int, reason: str, expected_version: int | None = None) -> None:
    reason = reason.strip()
    if not reason:
        raise ValueError("作废原因不能为空")
    with get_db() as conn:
        conn.execute("BEGIN IMMEDIATE")
        order = conn.execute("SELECT * FROM orders WHERE id=? AND deleted_at IS NULL", (order_id,)).fetchone()
        if order is None:
            raise ValueError("订单不存在")
        if expected_version is not None and int(order["version"]) != int(expected_version):
            raise ValueError("版本冲突，请刷新后重试")
        if order["status"] not in {"saved", "printed"}:
            raise ValueError("只有已保存或已打印订单可以作废")

        # 「销售单存在有效退货，不能作废」的旧限制已按用户决策移除（2026-10-07）：
        # 引用它的退货单本身继续有效（退货的金额照常保留），只是失去「原销售单」
        # 这个追溯指向。用户确认不需要保留该追溯。
        # 2026-10-16（决策 ②/③）：库存系统已删除，作废不再反向过账库存、不再有
        # 「作废后库存不能为负数」的守恒校验——作废只剩状态与原因。
        conn.execute("UPDATE orders SET status='void', void_reason=?, version=version+1, updated_at=CURRENT_TIMESTAMP WHERE id=?", (reason, order_id))
        log_action("void_order", "order", order_id, f"作废订单: {reason}", conn=conn)


def delete_order(order_id: int, reason: str = "用户删除", expected_version: int | None = None) -> None:
    """Move a draft or already-void order to recycle bin without changing business effects."""
    reason = (reason or "用户删除").strip()
    with get_db() as conn:
        conn.execute("BEGIN IMMEDIATE")
        order = conn.execute("SELECT status, deleted_at, version FROM orders WHERE id=?", (order_id,)).fetchone()
        if order is None:
            raise ValueError("订单不存在")
        if order["deleted_at"] is not None:
            raise ValueError("订单已在回收站")
        if expected_version is not None and int(order["version"]) != int(expected_version):
            raise ValueError("版本冲突，请刷新后重试")
        if order["status"] in {"saved", "printed"}:
            raise ValueError("正式单据必须先作废后再删除")
        if order["status"] not in {"draft", "void"}:
            raise ValueError("当前订单状态不能删除")
        conn.execute(
            "UPDATE orders SET deleted_at=CURRENT_TIMESTAMP, delete_reason=?, version=version+1, updated_at=CURRENT_TIMESTAMP WHERE id=?",
            (reason, order_id),
        )
        log_action("delete_order", "order", order_id, "订单移入回收站", conn=conn)


# 列表/行内删除正式单据时自动写入的冲回原因（界面不再让用户填写）。
AUTO_REVERSE_REASON = "列表删除（自动冲回）"


def void_then_delete_order(order_id: int, reason: str = AUTO_REVERSE_REASON) -> None:
    """Delete any order from the list, voiding it first when it is a live document.

    A live (saved/printed) document must be voided before it can leave the ledger.
    Drafts go straight to the recycle bin. v15 起作废不再反向过账库存（库存系统已删除），
    这条路径只剩状态机要求；``void_order`` 的错误照常抛出，不吞掉，
    这样批量删除永远不会静默跳过一张单据。
    """
    with get_db() as conn:
        row = conn.execute("SELECT status, version FROM orders WHERE id=? AND deleted_at IS NULL", (order_id,)).fetchone()
    if row is None:
        raise ValueError("订单不存在或已在回收站")
    if row["status"] in {"saved", "printed"}:
        void_order(order_id, reason, int(row["version"]))
        with get_db() as conn:
            row = conn.execute("SELECT version FROM orders WHERE id=?", (order_id,)).fetchone()
        delete_order(order_id, reason, int(row["version"]))
        return
    delete_order(order_id, reason, int(row["version"]))


def restore_order(order_id: int, expected_version: int | None = None) -> None:
    """Restore visibility only; a void order never becomes active again."""
    with get_db() as conn:
        conn.execute("BEGIN IMMEDIATE")
        order = conn.execute("SELECT deleted_at, version FROM orders WHERE id=?", (order_id,)).fetchone()
        if order is None:
            raise ValueError("订单不存在")
        if order["deleted_at"] is None:
            raise ValueError("订单不在回收站")
        if expected_version is not None and int(order["version"]) != int(expected_version):
            raise ValueError("版本冲突，请刷新后重试")
        conn.execute(
            "UPDATE orders SET deleted_at=NULL, delete_reason='', version=version+1, updated_at=CURRENT_TIMESTAMP WHERE id=?",
            (order_id,),
        )
        log_action("restore_order", "order", order_id, "订单从回收站恢复可见性", conn=conn)


def add_payment(customer_id: int, amount_cents: int, payment_date: str | None = None, method: str = "现金", notes: str = "") -> int:
    payment_date = payment_date or date.today().isoformat()
    with get_db() as conn:
        cur = conn.execute(
            "INSERT INTO payments(customer_id, amount_cents, payment_date, method, notes) VALUES (?, ?, ?, ?, ?)",
            (customer_id, amount_cents, payment_date, method, notes),
        )
        payment_id = int(cur.lastrowid)
    log_action("add_payment", "payment", payment_id, f"收款 {amount_cents} 分")
    return payment_id


# 收款方式（2026-12-09）：门店真实收款是「现金 500 + 微信 200」这种混付，而 payments
# 一行就是一笔收款、没有方式拆分列。**不加表、不改 schema**：一次提交填多行
# 「方式 + 金额」，每行建一条 payments 记录 —— 台账里就是多行，客户/日期/备注相同，
# 方式各写各的，金额相加 = 本次合计；作废仍然按条走（只恢复那一条）。
PAYMENT_METHOD_DEFAULT = "现金"
# 方式是可自由输入的文本（门店会冒出「微信-老板娘」「赊销转结」这类自造词），
# 但口袋一样长的输入不做限制就会在台账「单号 / 方式」列里撑爆版面。
PAYMENT_METHOD_MAX_LENGTH = 20
# 一次收款合计的硬上限，与开单侧 `MAX_LINE_AMOUNT_CENTS`（1e11 分）同一口径：
# 门店一次收款不可能到十亿，多按几个 9 却会直接改写应收账款余额。
MAX_PAYMENT_TOTAL_CENTS = 100_000_000_000


def normalize_payment_method(method: str | None) -> str:
    """方式空白 → 默认「现金」（旧表单/旧脚本可能根本不传 method）。"""
    return (method or "").strip() or PAYMENT_METHOD_DEFAULT


def add_payments(
    customer_id: int,
    entries: Iterable[tuple[str | None, int]],
    payment_date: str | None = None,
    notes: str = "",
) -> list[int]:
    """一次收款可拆多种方式：每行一条 payments 记录，共用客户/日期/备注。

    `entries` 是 `(方式, 金额分)` 序列，顺序即表单行序（报错按 1 起的行号说话）。
    整批在**一个事务**里落库：任何一行不合法都不会留下半批脏数据。
    单行调用与老的 `add_payment` 落库结果一致（老接口保留，手机端/脚本仍在用）。
    """
    payment_date = payment_date or date.today().isoformat()
    notes = (notes or "").strip()
    prepared: list[tuple[str, int]] = []
    for index, entry in enumerate(entries, start=1):
        method, amount_cents = entry
        method_text = normalize_payment_method(method)
        if len(method_text) > PAYMENT_METHOD_MAX_LENGTH:
            raise ValueError(
                f"第 {index} 行收款方式最多 {PAYMENT_METHOD_MAX_LENGTH} 个字"
                f"（当前 {len(method_text)} 个字），请删掉多余的字后重试"
            )
        if isinstance(amount_cents, bool) or not isinstance(amount_cents, int):
            raise ValueError(f"第 {index} 行收款金额不是有效数字，请填写例如 500.00 的金额。")
        if amount_cents <= 0:
            raise ValueError(f"第 {index} 行收款金额必须大于 0（当前 {cents_to_yuan(amount_cents)} 元）。")
        prepared.append((method_text, amount_cents))
    if not prepared:
        raise ValueError("请至少填写一行收款方式与金额。")
    total_cents = sum(amount_cents for _, amount_cents in prepared)
    if total_cents > MAX_PAYMENT_TOTAL_CENTS:
        raise ValueError(
            f"本次收款合计最多 {cents_to_yuan(MAX_PAYMENT_TOTAL_CENTS)} 元，"
            "请拆成几笔分别登记。"
        )
    single = len(prepared) == 1
    payment_ids: list[int] = []
    with get_db() as conn:
        for method_text, amount_cents in prepared:
            cur = conn.execute(
                "INSERT INTO payments(customer_id, amount_cents, payment_date, method, notes) VALUES (?, ?, ?, ?, ?)",
                (customer_id, amount_cents, payment_date, method_text, notes),
            )
            payment_id = int(cur.lastrowid)
            payment_ids.append(payment_id)
            # 单行沿用旧摘要，多行补上各自方式：审计里能看出这 700 元是怎么拆的。
            summary = f"收款 {amount_cents} 分" if single else f"收款 {amount_cents} 分（{method_text}）"
            log_action("add_payment", "payment", payment_id, summary, conn=conn)
    return payment_ids


def void_payment(payment_id: int, reason: str) -> None:
    reason = (reason or "").strip()
    if not reason:
        raise ValueError("作废原因不能为空")
    with get_db() as conn:
        payment = conn.execute(
            "SELECT status FROM payments WHERE id=?",
            (payment_id,),
        ).fetchone()
        if payment is None:
            raise ValueError("收款记录不存在")
        if payment["status"] != "active":
            raise ValueError("收款记录已作废")
        conn.execute(
            "UPDATE payments SET status='void', void_reason=? WHERE id=?",
            (reason, payment_id),
        )
        log_action("void_payment", "payment", payment_id, f"作废收款: {reason}", conn=conn)


def add_adjustment(customer_id: int, amount_cents: int, reason: str, adjustment_type: str = "other") -> int:
    with get_db() as conn:
        cur = conn.execute(
            "INSERT INTO adjustments(customer_id, amount_cents, adjustment_type, reason) VALUES (?, ?, ?, ?)",
            (customer_id, amount_cents, adjustment_type, reason),
        )
        adjustment_id = int(cur.lastrowid)
    log_action("add_adjustment", "adjustment", adjustment_id, f"账务调整 {amount_cents} 分: {reason}")
    return adjustment_id


def void_adjustment(adjustment_id: int, reason: str) -> None:
    reason = (reason or "").strip()
    if not reason:
        raise ValueError("作废原因不能为空")
    with get_db() as conn:
        adjustment = conn.execute(
            "SELECT status FROM adjustments WHERE id=?",
            (adjustment_id,),
        ).fetchone()
        if adjustment is None:
            raise ValueError("账务调整记录不存在")
        if adjustment["status"] != "active":
            raise ValueError("账务调整已作废")
        conn.execute(
            "UPDATE adjustments SET status='void', void_reason=?, voided_at=CURRENT_TIMESTAMP WHERE id=?",
            (reason, adjustment_id),
        )
        log_action("void_adjustment", "adjustment", adjustment_id, f"作废账务调整: {reason}", conn=conn)


# 客户往来流水里「有商品明细」的三类单据（收款/调整没有明细）。
LEDGER_ITEM_SOURCES = ("order", "purchase", "purchase_return")


def get_ledger_document_items(source: str, document_id: int) -> dict:
    """流水行展开用：某一条单据的**商品明细**（2026-10-14 用户要求）。

    只回商品维度：名称 / 单位 / 数量 / 单价 / 金额 —— 单号、往来对象、日期在流水行上已经有了，
    不重复。金额沿用流水行的符号口径（销售、退拿货正向；退货、拿货负向），
    便于和上面那一行的「发生金额」对齐核对；作废单据的余额影响为 0，但明细仍按原方向显示。

    收款 / 调整没有商品明细，直接抛 ValueError（路由转成 400，不是静默空列表）。
    """
    if source not in LEDGER_ITEM_SOURCES:
        raise ValueError("该类型没有商品明细")
    with get_db() as conn:
        if source == "order":
            order = conn.execute("SELECT order_type FROM orders WHERE id=?", (document_id,)).fetchone()
            if order is None:
                raise ValueError("单据不存在")
            sign = -1 if order["order_type"] == "return" else 1
            rows = conn.execute(
                "SELECT product_name, unit, quantity AS quantity_text, NULL AS quantity_3dp,"
                " unit_price_cents, subtotal_cents FROM order_items WHERE order_id=? ORDER BY id",
                (document_id,),
            ).fetchall()
        elif source == "purchase":
            # 拿货单的「单价」就是拿货单价（unit_cost_cents），与拿货单详情页同一口径。
            sign = -1
            rows = conn.execute(
                "SELECT product_name, unit, NULL AS quantity_text, quantity_3dp,"
                " unit_cost_cents AS unit_price_cents, subtotal_cents"
                " FROM purchase_order_items WHERE purchase_order_id=? ORDER BY id",
                (document_id,),
            ).fetchall()
        else:
            sign = 1
            rows = conn.execute(
                "SELECT product_name, unit, NULL AS quantity_text, quantity_3dp,"
                " unit_price_cents, subtotal_cents"
                " FROM purchase_return_items WHERE purchase_return_id=? ORDER BY id",
                (document_id,),
            ).fetchall()
    items = []
    for row in rows:
        quantity = row["quantity_text"]
        if quantity is None:
            quantity = format_quantity_3dp(row["quantity_3dp"], row["unit"])
        items.append({
            "product_name": row["product_name"],
            "unit": row["unit"],
            "quantity": quantity,
            "unit_price": cents_to_yuan(row["unit_price_cents"]),
            "amount": cents_to_yuan(sign * int(row["subtotal_cents"] or 0)),
        })
    return {"source": source, "id": int(document_id), "items": items}


def customer_balance_map(conn=None) -> dict[int, int]:
    """一次算出**全部未删除客户**的当前欠款（分）：正数 = 客户欠我。

    加减项与 `get_customer_account_ledger()` 的 `current_balance_cents` 逐项同源：
    期初 + 销售/退货（saved/printed 且未删） + 调整（active）
    − 收款（active） − 拿货（saved 且未删） + 退拿货（saved 且未删）。

    为什么不是「逐客户调 ledger」：账款页首屏要一次算全部客户（实测 28 家，
    上千家时更慢），ledger 是逐笔 UNION 的大查询；这里用一次聚合查询给出同一套
    加减法，两边对数由 `test_accounts_bulk_balance_query_matches_individual_balance_calculation`
    钉住。收/付/调整的 status 口径与 ledger 一致（作废的行不参与）。
    """
    if conn is None:
        with get_db() as owned:
            return customer_balance_map(owned)
    rows = conn.execute(
        """
        SELECT c.id AS customer_id,
               COALESCE(c.opening_balance_cents, 0)
             + COALESCE((SELECT SUM(o.total_amount_cents) FROM orders o
                          WHERE o.customer_id = c.id AND o.status IN ('saved','printed')
                            AND o.deleted_at IS NULL), 0)
             + COALESCE((SELECT SUM(a.amount_cents) FROM adjustments a
                          WHERE a.customer_id = c.id AND a.status='active'), 0)
             - COALESCE((SELECT SUM(p.amount_cents) FROM payments p
                          WHERE p.customer_id = c.id AND p.status='active'), 0)
             - COALESCE((SELECT SUM(po.total_amount_cents) FROM purchase_orders po
                          WHERE po.customer_id = c.id AND po.status='saved'
                            AND po.deleted_at IS NULL), 0)
             + COALESCE((SELECT SUM(pr.total_amount_cents) FROM purchase_return_orders pr
                          WHERE pr.customer_id = c.id AND pr.status='saved'
                            AND pr.deleted_at IS NULL), 0) AS balance_cents
        FROM customers c
        WHERE c.deleted_at IS NULL
        """
    ).fetchall()
    return {int(row["customer_id"]): int(row["balance_cents"] or 0) for row in rows}


def customer_balance_cents(customer_id: int) -> int:
    """**不要在功能代码里调用**：`app/` 内零调用者（只有 `tests/` 在调）。

    余额的权威实现是 `get_customer_account_ledger()`（桌面端在用、有测试覆盖），
    手机端也只走它。本函数保留只是为了不破坏既有测试引用。
    """
    with get_db() as conn:
        customer = conn.execute("SELECT opening_balance_cents FROM customers WHERE id=?", (customer_id,)).fetchone()
        if customer is None:
            raise ValueError(f"客户不存在: {customer_id}")
        orders = conn.execute("SELECT COALESCE(SUM(total_amount_cents), 0) AS v FROM orders WHERE customer_id=? AND status IN ('saved','printed') AND deleted_at IS NULL", (customer_id,)).fetchone()["v"]
        payments = conn.execute("SELECT COALESCE(SUM(amount_cents), 0) AS v FROM payments WHERE customer_id=? AND status='active'", (customer_id,)).fetchone()["v"]
        adjustments = conn.execute("SELECT COALESCE(SUM(amount_cents), 0) AS v FROM adjustments WHERE customer_id=? AND status='active'", (customer_id,)).fetchone()["v"]
        purchases = conn.execute("SELECT COALESCE(SUM(total_amount_cents), 0) AS v FROM purchase_orders WHERE customer_id=? AND status='saved' AND deleted_at IS NULL", (customer_id,)).fetchone()["v"]
        purchase_returns = conn.execute("SELECT COALESCE(SUM(total_amount_cents), 0) AS v FROM purchase_return_orders WHERE customer_id=? AND status='saved' AND deleted_at IS NULL", (customer_id,)).fetchone()["v"]
        return (int(customer["opening_balance_cents"] or 0) + int(orders or 0) + int(adjustments or 0)
                - int(payments or 0) - int(purchases or 0) + int(purchase_returns or 0))


def get_customer_account_ledger(
    customer_id: int,
    start_date: str = "",
    end_date: str = "",
    type_filter: list[str] | None = None,
    *,
    conn=None,
) -> dict:
    """客户当前欠款与逐笔流水（桌面端与手机端共用的唯一余额口径）。

    `conn` 是给只读调用方留的接缝：传入后不再自开连接、不 commit；
    不传时行为与以前完全一致（自开 `get_db()`）。
    """
    if conn is None:
        with get_db() as owned:
            return _ledger_with_connection(owned, customer_id, start_date, end_date, type_filter)
    return _ledger_with_connection(conn, customer_id, start_date, end_date, type_filter)


def _ledger_with_connection(
    conn,
    customer_id: int,
    start_date: str = "",
    end_date: str = "",
    type_filter: list[str] | None = None,
) -> dict:
    start_date = (start_date or "").strip()
    end_date = (end_date or "").strip()
    customer = conn.execute(
        "SELECT * FROM customers WHERE id=? AND deleted_at IS NULL",
        (customer_id,),
    ).fetchone()
    if customer is None:
        raise ValueError(f"客户不存在: {customer_id}")

    rows = conn.execute(
        """
        WITH ledger AS (
            SELECT
                'order' AS source,
                o.id AS source_id,
                o.order_type AS type,
                o.order_date AS date,
                o.created_at AS sort_at,
                o.order_no AS reference,
                COALESCE((
                    SELECT group_concat(
                        trim(oi.product_name),
                        '、'
                    )
                    FROM order_items oi WHERE oi.order_id=o.id
                ), '订单') AS description,
                o.total_amount_cents AS amount_cents,
                CASE WHEN o.status='void' THEN 0 ELSE o.total_amount_cents END AS balance_delta_cents,
                CASE WHEN o.status='void' THEN 'void' ELSE 'active' END AS status,
                COALESCE(o.void_reason, '') AS void_reason
            FROM orders o
            WHERE o.customer_id=? AND o.deleted_at IS NULL
              AND o.status IN ('saved','printed','void')

            UNION ALL

            SELECT
                'payment' AS source,
                p.id AS source_id,
                'payment' AS type,
                p.payment_date AS date,
                p.created_at AS sort_at,
                p.method AS reference,
                CASE WHEN COALESCE(p.notes, '')='' THEN '客户收款' ELSE p.notes END AS description,
                p.amount_cents AS amount_cents,
                CASE WHEN p.status='void' THEN 0 ELSE -p.amount_cents END AS balance_delta_cents,
                p.status AS status,
                COALESCE(p.void_reason, '') AS void_reason
            FROM payments p
            WHERE p.customer_id=?

            UNION ALL

            SELECT
                'adjustment' AS source,
                a.id AS source_id,
                'adjustment' AS type,
                date(a.created_at, 'localtime') AS date,
                datetime(a.created_at, 'localtime') AS sort_at,
                '账务调整' AS reference,
                a.reason AS description,
                a.amount_cents AS amount_cents,
                CASE WHEN a.status='void' THEN 0 ELSE a.amount_cents END AS balance_delta_cents,
                a.status AS status,
                COALESCE(a.void_reason, '') AS void_reason
            FROM adjustments a
            WHERE a.customer_id=?

            UNION ALL

            SELECT
                'purchase' AS source,
                po.id AS source_id,
                'purchase' AS type,
                po.business_date AS date,
                po.created_at AS sort_at,
                po.order_no AS reference,
                COALESCE((SELECT group_concat(trim(pi.product_name), '、') FROM purchase_order_items pi WHERE pi.purchase_order_id=po.id), '拿货') AS description,
                po.total_amount_cents AS amount_cents,
                CASE WHEN po.status='void' THEN 0 ELSE -po.total_amount_cents END AS balance_delta_cents,
                CASE WHEN po.status='void' THEN 'void' ELSE 'active' END AS status,
                '' AS void_reason
            FROM purchase_orders po
            WHERE po.customer_id=? AND po.deleted_at IS NULL AND po.status IN ('saved','void')

            UNION ALL

            SELECT
                'purchase_return' AS source,
                pr.id AS source_id,
                'purchase_return' AS type,
                pr.business_date AS date,
                pr.created_at AS sort_at,
                pr.order_no AS reference,
                COALESCE((SELECT group_concat(trim(pri.product_name), '、') FROM purchase_return_items pri WHERE pri.purchase_return_id=pr.id), '退拿货') AS description,
                pr.total_amount_cents AS amount_cents,
                CASE WHEN pr.status='void' THEN 0 ELSE pr.total_amount_cents END AS balance_delta_cents,
                CASE WHEN pr.status='void' THEN 'void' ELSE 'active' END AS status,
                '' AS void_reason
            FROM purchase_return_orders pr
            WHERE pr.customer_id=? AND pr.deleted_at IS NULL AND pr.status IN ('saved','void')
        )
        SELECT source, source_id, type, date, sort_at, reference, description,
               amount_cents, balance_delta_cents, status, void_reason
        FROM ledger
        ORDER BY date DESC, sort_at DESC, source ASC, source_id DESC
        """,
        (customer_id, customer_id, customer_id, customer_id, customer_id),
    ).fetchall()

    all_entries = [dict(row) for row in rows]
    active_entries = [entry for entry in all_entries if entry["status"] == "active"]
    visible_entries = [
    entry for entry in all_entries
    if (not start_date or entry["date"] >= start_date)
    and (not end_date or entry["date"] <= end_date)
    ]
    active_period_entries = [entry for entry in visible_entries if entry["status"] == "active"]

    document_net_cents = sum(
    entry["balance_delta_cents"] for entry in active_entries
    if entry["type"] in {"sale", "return"}
    )
    purchase_net_cents = sum(
    entry["balance_delta_cents"] for entry in active_entries
    if entry["type"] in {"purchase", "purchase_return"}
    )
    adjustment_cents = sum(
    entry["balance_delta_cents"] for entry in active_entries
    if entry["type"] == "adjustment"
    )
    payment_cents = sum(
    entry["amount_cents"] for entry in active_entries
    if entry["type"] == "payment"
    )
    opening_balance_cents = int(customer["opening_balance_cents"] or 0)
    current_balance_cents = opening_balance_cents + sum(
    entry["balance_delta_cents"] for entry in active_entries
    )

    # D-1：区间两端余额。
    #   起始欠款 = 期初 + 区间首日**之前**已生效流水；
    #   截止欠款 = 起始欠款 + 区间净变动。
    #   因此当 end_date 为空或=今天（且所有流水都不晚于今天）时，截止欠款 == 当前余额。
    period_start_balance_cents = opening_balance_cents + sum(
    entry["balance_delta_cents"] for entry in active_entries
    if start_date and entry["date"] < start_date
    )

    period = {
    "start_date": start_date,
    "end_date": end_date,
    "sales_cents": sum(entry["balance_delta_cents"] for entry in active_period_entries if entry["type"] == "sale"),
    "returns_cents": sum(entry["balance_delta_cents"] for entry in active_period_entries if entry["type"] == "return"),
    "purchases_cents": sum(entry["balance_delta_cents"] for entry in active_period_entries if entry["type"] == "purchase"),
    "purchase_returns_cents": sum(entry["balance_delta_cents"] for entry in active_period_entries if entry["type"] == "purchase_return"),
    "payments_cents": sum(entry["balance_delta_cents"] for entry in active_period_entries if entry["type"] == "payment"),
    "adjustments_cents": sum(entry["balance_delta_cents"] for entry in active_period_entries if entry["type"] == "adjustment"),
    }
    period["net_change_cents"] = sum(
    period[key] for key in ("sales_cents", "returns_cents", "purchases_cents",
                            "purchase_returns_cents", "payments_cents", "adjustments_cents")
    )
    period["start_balance_cents"] = period_start_balance_cents
    period["end_balance_cents"] = period_start_balance_cents + period["net_change_cents"]

    allowed_types = {t for t in (type_filter or []) if t in {
    "sale", "return", "purchase", "purchase_return", "payment", "adjustment"}}
    displayed_entries = [
    entry for entry in visible_entries
    if not allowed_types or entry["type"] in allowed_types
    ]

    return {
    "customer": dict(customer),
    "opening_balance_cents": opening_balance_cents,
    "document_net_cents": document_net_cents,
    "purchase_net_cents": purchase_net_cents,
    "adjustment_cents": adjustment_cents,
    "payment_cents": payment_cents,
    "current_balance_cents": current_balance_cents,
    "period": period,
    "entries": displayed_entries,
    }
