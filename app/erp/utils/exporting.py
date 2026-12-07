from __future__ import annotations

import io
from copy import copy
from datetime import date
from typing import Iterable, Sequence

from flask import send_file

from erp.utils.money import cents_to_yuan
from erp.utils.quantity import format_quantity_3dp

# Deferred openpyxl seam: resolved on the first Excel export so app boot does not
# pay openpyxl's import cost. Kept as a module-level name (None) so existing
# callers/tests can still override `exporting.Workbook`.
Workbook = None


def _workbook():
    global Workbook
    if Workbook is None:
        from openpyxl import Workbook as _Workbook
        Workbook = _Workbook
    return Workbook

ORDER_TYPE_LABELS = {
    "sale": "销售单",
    "return": "退货单",
}

ORDER_STATUS_LABELS = {
    "draft": "草稿",
    "saved": "已保存",
    "printed": "已打印",
    "void": "作废",
}

# 拿货/退拿货单据类型与流水类型的中文名（导出表头与页面口径一致）。
PURCHASE_TYPE_LABELS = {"purchase": "拿货单", "purchase_return": "退拿货单"}
LEDGER_TYPE_LABELS = {
    "sale": "销售单",
    "return": "退货单",
    "purchase": "拿货单",
    "purchase_return": "退拿货单",
    "payment": "收款",
    "adjustment": "账务调整",
}


def export_filename(prefix: str, day: date | None = None) -> str:
    stamp = (day or date.today()).strftime("%Y%m%d")
    return f"{prefix}_{stamp}.xlsx"


def workbook_download(
    headers: Sequence[str],
    rows: Iterable[Sequence[object]],
    *,
    sheet_title: str,
    filename: str,
):
    workbook = _workbook()()
    sheet = workbook.active
    sheet.title = sheet_title[:31] or "导出"
    sheet.append(list(headers))
    for cell in sheet[1]:
        font = copy(cell.font)
        font.bold = True
        cell.font = font
    for row in rows:
        sheet.append(list(row))
    output = io.BytesIO()
    workbook.save(output)
    output.seek(0)
    return send_file(
        output,
        as_attachment=True,
        download_name=filename,
        mimetype="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        max_age=0,
    )


def customer_export_headers() -> list[str]:
    # 2026-12-07（C5）：导出客户表拿去催款时，纸上只有「期初」没有「当前欠款」，
    # 照着收钱会收错数（实测万象购物中心期初 896.00、账款页余额 325.42）。
    # 新列紧跟「备注」，排在时间戳之前 —— 前面 5 列位置不动，读表的人不用重新找列。
    return ["客户名称", "电话", "地址", "期初余额（元）", "备注", "当前欠款（元）", "创建时间", "更新时间"]


def customer_export_rows(customers: Iterable, balances: dict[int, int] | None = None) -> list[list[object]]:
    """客户导出行。`当前欠款（元）` 与账款页同口径：正数 = 客户欠我。

    余额来源优先级：调用方显式传入的 `balances`（id → 分）> 行里自带的
    `balance_cents`（客户列表页已按 `customer_balance_map()` 算好）> 期初兜底。
    三条路都是**同一套加减法**，不在这里另写口径；兜底只为防「上游没给余额」时
    整列崩掉（导出页的调用方总会给）。
    """
    rows: list[list[object]] = []
    for customer in customers:
        keys = customer.keys() if hasattr(customer, "keys") else customer
        customer_id = int(customer["id"]) if "id" in keys else None
        if balances is not None and customer_id in balances:
            balance_cents = int(balances[customer_id] or 0)
        elif "balance_cents" in keys:
            balance_cents = int(customer["balance_cents"] or 0)
        else:
            balance_cents = int(customer["opening_balance_cents"] or 0)
        rows.append(
            [
                customer["name"] or "",
                customer["phone"] or "",
                customer["address"] or "",
                cents_to_yuan(int(customer["opening_balance_cents"] or 0)),
                customer["notes"] or "",
                cents_to_yuan(balance_cents),
                customer["created_at"] or "",
                customer["updated_at"] or "",
            ]
        )
    return rows


def product_export_headers() -> list[str]:
    return ["商品名称", "品牌", "单位", "备注", "使用次数", "创建时间", "更新时间"]


def product_export_rows(products: Iterable) -> list[list[object]]:
    rows: list[list[object]] = []
    for product in products:
        rows.append(
            [
                product["name"] or "",
                (product["brand"] if "brand" in product.keys() else "") or "",
                product["unit"] or "",
                product["notes"] or "",
                int(product["usage_count"] or 0),
                product["created_at"] or "",
                product["updated_at"] or "",
            ]
        )
    return rows


def order_line_export_headers() -> list[str]:
    return [
        "单号",
        "日期",
        "客户",
        "单据类型",
        "状态",
        "品名",
        "单位",
        "数量",
        "单价（元）",
        "金额（元）",
        "单据备注",
        "单据合计（元）",
    ]


def order_line_export_rows(lines: Iterable) -> list[list[object]]:
    """One Excel row per order_item; header/total fields repeat on each detail line."""
    rows: list[list[object]] = []
    for line in lines:
        order_type = line["order_type"] if "order_type" in line.keys() else "sale"
        status = line["status"] if "status" in line.keys() else ""
        rows.append(
            [
                line["order_no"] or "",
                line["order_date"] or "",
                line["customer_name"] or "",
                ORDER_TYPE_LABELS.get(order_type, order_type or ""),
                ORDER_STATUS_LABELS.get(status, status or ""),
                line["product_name"] or "",
                line["unit"] or "",
                line["quantity"] or "",
                cents_to_yuan(int(line["unit_price_cents"] or 0)),
                cents_to_yuan(int(line["subtotal_cents"] or 0)),
                line["notes"] or "",
                cents_to_yuan(int(line["total_amount_cents"] or 0)),
            ]
        )
    return rows


def purchase_line_export_headers() -> list[str]:
    """拿货 / 退拿货单据导出（一明细行一 Excel 行，列与单据管理列表口径一致）。"""
    return [
        "单号",
        "日期",
        "往来对象",
        "单据类型",
        "状态",
        "品名",
        "单位",
        "数量",
        "单价（元）",
        "金额（元）",
        "备注",
        "单据合计（元）",
    ]


def purchase_line_export_rows(lines: Iterable) -> list[list[object]]:
    rows: list[list[object]] = []
    for line in lines:
        order_type = line["order_type"] if "order_type" in line.keys() else "purchase"
        status = line["status"] if "status" in line.keys() else ""
        unit = line["unit"] or ""
        rows.append(
            [
                line["order_no"] or "",
                line["business_date"] or "",
                line["customer_name"] or "",
                PURCHASE_TYPE_LABELS.get(order_type, order_type or ""),
                ORDER_STATUS_LABELS.get(status, status or ""),
                line["product_name"] or "",
                unit,
                format_quantity_3dp(int(line["quantity_3dp"] or 0), unit),
                cents_to_yuan(int(line["unit_price_cents"] or 0)),
                cents_to_yuan(int(line["subtotal_cents"] or 0)),
                line["notes"] or "",
                cents_to_yuan(int(line["total_amount_cents"] or 0)),
            ]
        )
    return rows


def ledger_export_headers() -> list[str]:
    """客户往来流水（账款管理）导出，列与页面流水表 + 摘要一致。"""
    return ["日期", "类型", "摘要", "单号 / 方式", "发生金额（元）", "余额影响（元）", "状态"]


def ledger_export_rows(entries: Iterable) -> list[list[object]]:
    rows: list[list[object]] = []
    for entry in entries:
        rows.append(
            [
                entry["date"] or "",
                LEDGER_TYPE_LABELS.get(entry["type"], entry["type"] or ""),
                entry["description"] or "",
                entry["reference"] or "",
                cents_to_yuan(int(entry["amount_cents"] or 0)),
                cents_to_yuan(int(entry["balance_delta_cents"] or 0)),
                "已作废" if entry["status"] == "void" else "生效",
            ]
        )
    return rows
