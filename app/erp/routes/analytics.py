from __future__ import annotations

from datetime import date, timedelta
import re

from flask import Blueprint, render_template, request, url_for

from erp.db import get_db
from erp.services.analytics import summarize_analytics
from erp.utils.filter_chips import analytics_filter_chips
from erp.utils.money import cents_to_yuan
from erp.utils.quantity import format_quantity_3dp

analytics_bp = Blueprint("analytics", __name__, url_prefix="/analytics")


def _month_start(today: date) -> str:
    return today.replace(day=1).isoformat()


def _month_end(year: int, month: int) -> date:
    if month == 12:
        return date(year, 12, 31)
    return date(year, month + 1, 1) - timedelta(days=1)


# 查询行的「常用区间」预设（2026-12-08）：四个区间一键切换，只带 start_date / end_date
# （沿用既有参数名），因此与「按日到日」模式同一条解析路径，其余筛选与展示态全部保留。
RANGE_PRESETS = (
    ("this_month", "本月"),
    ("last_month", "上月"),
    ("last_6_months", "近半年"),
    ("this_year", "今年"),
)


def _preset_scope(key: str, today: date) -> tuple[date, date]:
    """预设区间的起止日（两端都包含）。

    「本月」与页面默认区间同口径（1 日 → 今天，不含未来日期）：默认打开时它就是
    生效区间，所以高亮必须按同一天算出来才成立，否则一来页面就一个都不亮。
    其余三项结束日同样取今天，避免把未来日期画进热力图。
    """
    if key == "this_month":
        return today.replace(day=1), today
    if key == "last_month":
        last_day = today.replace(day=1) - timedelta(days=1)
        return last_day.replace(day=1), last_day
    if key == "last_6_months":
        # 含本月在内往前数 6 个月（本月 + 过去 5 个月）。
        year, month = today.year, today.month - 5
        while month < 1:
            month += 12
            year -= 1
        return date(year, month, 1), today
    return date(today.year, 1, 1), today


def _parse_year(value: str, default: int) -> int:
    try:
        year = int(str(value).strip())
        if 1 <= year <= 9999:
            return year
    except (TypeError, ValueError):
        pass
    return default


def _parse_month(value: str, default: int) -> int:
    try:
        month = int(str(value).strip())
        if 1 <= month <= 12:
            return month
    except (TypeError, ValueError):
        pass
    return default


def _parse_month_field(value: str, default_year: int, default_month: int) -> tuple[int, int]:
    """Parse a month field that may be YYYY-MM (<input type="month">) or a bare month."""
    text = (value or "").strip()
    if re.fullmatch(r"\d{4}-\d{2}", text):
        year, month = int(text[:4]), int(text[5:7])
        if 1 <= month <= 12:
            return year, month
    return default_year, _parse_month(text, default_month)


def _customer_name(customer_id: str) -> str:
    """客户 chip 展示用名称；找不到或未选时返回空串。"""
    if not customer_id:
        return ""
    try:
        key = int(customer_id)
    except (TypeError, ValueError):
        return ""
    with get_db() as conn:
        row = conn.execute(
            "SELECT name FROM customers WHERE id=? AND deleted_at IS NULL", (key,)
        ).fetchone()
    return row["name"] if row else ""


def _products():
    with get_db() as conn:
        return conn.execute(
            """
            SELECT id, name
            FROM products
            WHERE deleted_at IS NULL
            ORDER BY name COLLATE NOCASE, id
            """
        ).fetchall()


def _product_name_exists(name: str) -> bool:
    """商品筛选仍按完整名称精确匹配（`summarize_analytics` 用 `p.name = ?`）。

    筛选字段改联想输入后（2026-10-17），用户可能打了半截字却没点候选；
    那种名称必然查不到，直接给明确提示，避免「明明有销售却显示空」的假象。
    """
    with get_db() as conn:
        return conn.execute(
            "SELECT 1 FROM products WHERE deleted_at IS NULL AND name = ? LIMIT 1", (name,)
        ).fetchone() is not None


def _month_calendars(cells):
    """Group the in-scope days into Monday-first month calendars.

    Only the whole applied scope is rendered: the calendar never has its own
    year selector, so every month inside the filter range appears at once.
    """
    grouped: dict[str, list] = {}
    for cell in cells:
        grouped.setdefault(cell["date"][:7], []).append(cell)
    calendars = []
    for month in sorted(grouped):
        day_cells = sorted(grouped[month], key=lambda cell: cell["date"])
        first = date.fromisoformat(day_cells[0]["date"])
        calendars.append({
            "month": month,
            "label": f"{first.year} 年 {first.month} 月",
            "leading": first.weekday(),
            "cells": [dict(cell) | {"day": int(cell["date"][8:10])} for cell in day_cells],
        })
    return calendars


RANK_BAR_MAX_HEIGHT_PX = 190


def _rank_bar_rows(key, group_rows, size):
    """Turn one ranking group into bar-chart rows (value label + relative size).

    Bars are scaled to the largest absolute value inside the same chart so a
    chart never mixes scales; every row still carries its exact label, and
    quantity labels keep their unit because one chart now spans all products.
    v15（决策 ②/③）：毛利润榜与库存告急榜已随成本/库存下线删除，这里只剩数量榜。
    """
    shown = group_rows if size is None else group_rows[:size]

    def magnitude(row):
        return abs(int(row["net_sales_quantity_3dp"]))

    peak = max((magnitude(row) for row in shown), default=0)
    rows = []
    for row in shown:
        value = magnitude(row)
        # 全品类同一张榜，数量必须带单位，否则「1 米」和「1 个」无法区分。
        label = f'{format_quantity_3dp(row["net_sales_quantity_3dp"], row["unit"])} {row["unit"] or "未填写单位"}'
        rows.append({
            "product_id": row["product_id"],
            "label": row["product_name"],
            "value_text": label,
            "bar_percent": round(value * 100 / peak, 1) if peak else 0,
            # 柱高直接用像素：最高柱 = RANK_BAR_MAX_HEIGHT_PX，其余按同榜比例，标注贴在各自柱顶。
            "bar_height_px": round(value * RANK_BAR_MAX_HEIGHT_PX / peak, 1) if peak else 0,
            "is_negative": int(row["net_sales_quantity_3dp"]) < 0,
        })
    return rows


def _analysis_presentation(result):
    """Display state never changes the aggregation's historical filter scope."""
    sort = request.args.get("sort", "amount")
    tab = request.args.get("tab", "heat")
    # v15（决策 ②/③）：`profit` / `stock` 排序与 `health` 页签随成本/库存下线；
    # 排序白名单收窄为 `{amount}`，页签收窄为 `{heat, rank}`。
    if sort not in {"amount"} or tab not in {"heat", "rank"}:
        raise ValueError("分析展示条件不合法")
    rows = list(result["product_rows"])
    selected_day = request.args.get("day", "")
    detail = next((cell for cell in result["heatmap"] if cell["date"] == selected_day), None)
    if selected_day and detail is None:
        raise ValueError("所选日期不在当前筛选范围内")
    rank_key = request.args.get("rank_key", "hot_sales")
    raw_size = request.args.get("rank_size", "10")
    if rank_key not in result["ranking_groups"] or raw_size not in {"10", "20", "50", "all"}:
        raise ValueError("排行展示条件不合法")
    size = None if raw_size == "all" else int(raw_size)
    rank_groups = {}
    for key, source_groups in result["ranking_groups"].items():
        rank_groups[key] = []
        for group in source_groups:
            shown = group["rows"] if size is None else group["rows"][:size]
            rank_groups[key].append({
                "unit": group["unit"], "unit_key": group["unit"] or "",
                "rows": _rank_bar_rows(key, group["rows"], size),
                "total_count": len(group["rows"]), "shown_count": len(shown),
            })
    quantity_comparable = bool(result["summary"]["quantity_comparable"])
    quantity_unit = result["summary"].get("quantity_unit") or ""
    customer_bars = _customer_bar_rows(result.get("customer_rows", []), quantity_comparable, quantity_unit)
    monthly_bars = _monthly_bar_rows(result.get("monthly_trend", []), quantity_comparable, quantity_unit)
    return {"sort": sort, "tab": tab,
            "product_rows": rows, "heatmap": result["heatmap"],
            "calendars": _month_calendars(result["heatmap"]),
            "day": selected_day, "day_detail": detail, "rank_groups": rank_groups,
            "rank_key": rank_key, "rank_size": raw_size,
            "customer_bars": customer_bars, "customer_total": len(result.get("customer_rows", [])),
            "monthly_bars": monthly_bars, "monthly_count": len(result.get("monthly_trend", [])),
            "single_month_scope": _scope_is_single_month(result),
            "quantity_comparable": quantity_comparable, "quantity_unit": quantity_unit}


def _scope_is_single_month(result) -> bool:
    """当前区间是否只覆盖 1 个月：只有 1 根趋势柱时，趋势图看不出变化。

    判据取**实际生效**的范围（`heatmap` 逐日覆盖整个区间），而不是用户点了哪个按钮：
    按年模式下 1 月选「今年」也只是一段单月区间，同样该提示。
    """
    days = [cell["date"] for cell in result["heatmap"]]
    if days:
        return days[0][:7] == days[-1][:7]
    start_date, end_date = result["filters"]["start_date"], result["filters"]["end_date"]
    return bool(start_date and end_date and start_date[:7] == end_date[:7])



def _quantity_text(quantity_3dp, comparable: bool, unit: str) -> str:
    if not comparable:
        return ""
    return f"{format_quantity_3dp(quantity_3dp, unit)} {unit or ''}".strip()


def _customer_bar_rows(rows, comparable: bool, unit: str, limit: int = 20):
    """3-A 客户排行柱：同一张榜内按净销售额等比缩放（只到数量与金额）。"""
    shown = rows[:limit]
    peak = max((abs(int(row["net_sales_amount_cents"])) for row in shown), default=0)
    bars = []
    for row in shown:
        value = int(row["net_sales_amount_cents"])
        bars.append({
            "label": row["customer_name"],
            "value_text": f"¥{cents_to_yuan(value)}",
            "bar_height_px": round(abs(value) * RANK_BAR_MAX_HEIGHT_PX / peak, 1) if peak else 0,
            "is_negative": value < 0,
            "quantity_text": _quantity_text(row["net_sales_quantity_3dp"], comparable, unit),
            "net_sales_quantity_3dp": int(row["net_sales_quantity_3dp"]),
        })
    return bars


def _monthly_bar_rows(rows, comparable: bool, unit: str):
    """3-A 按月趋势柱：柱高按净销售额等比缩放；数量随附（同单位才展示）。"""
    peak = max((abs(int(row["net_sales_amount_cents"])) for row in rows), default=0)
    bars = []
    for row in rows:
        value = int(row["net_sales_amount_cents"])
        bars.append({
            "month": row["month"],
            "value_text": f"¥{cents_to_yuan(value)}",
            "bar_height_px": round(abs(value) * RANK_BAR_MAX_HEIGHT_PX / peak, 1) if peak else 0,
            "is_negative": value < 0,
            "quantity_text": _quantity_text(row["net_sales_quantity_3dp"], comparable, unit),
        })
    return bars


@analytics_bp.get("/")
def analytics_center():
    today = date.today()
    date_mode = request.args.get("date_mode", "range").strip()
    if date_mode not in {"year", "month", "range"}:
        date_mode = "range"
    document_types = [item for item in request.args.getlist("document_type") if item.strip()]
    product_name = request.args.get("product_name", "").strip()
    metric = request.args.get("metric", "amount").strip() or "amount"
    customer_raw = request.args.get("customer_id", "").strip()
    # 客户 / 商品字段 2026-10-17 由原生下拉改「输入即模糊匹配 + 候选点选」：
    # 可见输入框提交的是名称（用于回显与兜底提示），真正筛选仍按 customer_id 与完整商品名。
    customer_query = request.args.get("customer_name", "").strip()
    year_raw = request.args.get("year", "").strip()
    start_year_raw = request.args.get("start_year", "").strip()
    # 模板用 <input type="month" name="start_month_raw"> 提交 YYYY-MM；
    # 同时兼容 start_month 这个只带月份的旧参数。
    start_month_raw = (request.args.get("start_month_raw", "") or request.args.get("start_month", "")).strip()
    # 模板只提交 end_month_raw（YYYY-MM 一段就含年份），没有独立的 end_year 字段。
    end_month_raw = (request.args.get("end_month_raw", "") or request.args.get("end_month", "")).strip()
    raw_start = request.args.get("start_date", "").strip()
    raw_end = request.args.get("end_date", "").strip()
    # 缺省（参数缺失）才回落到本月；显式空日期表示不设边界。
    opened = "start_date" in request.args or "end_date" in request.args
    if not opened and not year_raw and not start_year_raw and date_mode == "range":
        requested_start, requested_end = _month_start(today), today.isoformat()
    else:
        requested_start, requested_end = raw_start, raw_end
    if date_mode == "year":
        year = _parse_year(year_raw, today.year)
        requested_start, requested_end = f"{year:04d}-01-01", f"{year:04d}-12-31"
    elif date_mode == "month":
        start_year, start_month = _parse_month_field(start_month_raw or year_raw, _parse_year(start_year_raw or year_raw, today.year), today.month)
        end_year, end_month = _parse_month_field(end_month_raw or start_month_raw or year_raw, start_year, start_month)
        start_day = date(start_year, start_month, 1)
        end_day = _month_end(end_year, end_month)
        if start_day > end_day:
            start_day, end_day = date(end_year, end_month, 1), _month_end(start_year, start_month)
            start_year, start_month, end_year, end_month = end_year, end_month, start_year, start_month
        requested_start, requested_end = start_day.isoformat(), end_day.isoformat()
    error = ""
    result = None
    view = None
    filters = dict(start_date=requested_start, end_date=requested_end,
                   customer_id=customer_raw, product_name=product_name, metric=metric,
                   document_types=document_types)
    # 联想输入后可能「打了字但没点候选」：不猜客户、也不把商品静默筛成空结果，直接给明确提示。
    filter_error = ""
    if not customer_raw and customer_query:
        filter_error = "客户名称未匹配到已建档客户，请从下拉候选里选择（清空表示全部客户）。"
    elif product_name and not _product_name_exists(product_name):
        filter_error = "商品名称未匹配到已建档商品，请从下拉候选里选择（清空表示全部商品）。"
    try:
        if filter_error:
            raise ValueError(filter_error)
        result = summarize_analytics(**filters)
        filters = result["filters"]
        view = _analysis_presentation(result)
    except (TypeError, ValueError) as exc:
        error = str(exc)
        result = None
    def view_url(**updates):
        state = {**filters, **({key: view[key] for key in ("sort", "tab", "day", "rank_key", "rank_size")} if view else {})}
        state.update(updates)
        return url_for("analytics.analytics_center", **state)

    def preset_url(start_text: str, end_text: str) -> str:
        """常用区间链接：只带 start_date / end_date，其余筛选与展示态原样保留。

        - 不带 `year` / `start_month_raw` / `end_month_raw`：预设一律走「按日到日」，
          留着按月/按年的旧值只会让 URL 和隐藏域自相矛盾。
        - 故意不带 `day`：换区间后旧日期必然越界，后端会判「所选日期不在当前筛选范围内」而 400。
        - 订单类型必须用路由真正读取的参数名 `document_type`（单数、多值）：`filters` 里
          叫 `document_types`，直接照搬会变成路由不认识的参数，筛选会被悄悄丢掉。
        """
        state = {key: value for key, value in filters.items()
                 if key not in {"start_date", "end_date", "document_types"}}
        state["document_type"] = list(filters.get("document_types") or [])
        state["date_mode"] = "range"
        state["start_date"] = start_text
        state["end_date"] = end_text
        if view:
            state.update({key: view[key] for key in ("sort", "tab", "rank_key", "rank_size")})
        return url_for("analytics.analytics_center", **state)

    range_presets = []
    for preset_key, preset_label in RANGE_PRESETS:
        preset_start, preset_end = _preset_scope(preset_key, today)
        start_text, end_text = preset_start.isoformat(), preset_end.isoformat()
        range_presets.append({
            "key": preset_key,
            "label": preset_label,
            "start_date": start_text,
            "end_date": end_text,
            # 高亮看「生效后的起止日」而不是用户点了哪个按钮：手输同样的日期也算命中。
            "active": (date_mode == "range"
                       and filters.get("start_date") == start_text
                       and filters.get("end_date") == end_text),
            "url": preset_url(start_text, end_text),
        })
    half_year_url = next(item["url"] for item in range_presets if item["key"] == "last_6_months")

    # 时间模式面板的回显值（按年/按月/按日各自一套）
    month_start_year, month_start_month = _parse_month_field(
        start_month_raw or year_raw,
        _parse_year(start_year_raw or year_raw, today.year),
        today.month,
    )
    month_end_year, month_end_month = _parse_month_field(
        end_month_raw or start_month_raw or year_raw, month_start_year, month_start_month
    )
    # 客户回显名称：优先用户输入（未命中也要回显，用户不必重打），否则按 id 反查。
    resolved_customer_name = customer_query or _customer_name(customer_raw)
    return render_template(
        "analytics/index.html",
        # customers / products 全量列表已随筛选字段改联想输入一起不再下发（2026-10-17）：
        # 客户回显用上面的名称，商品候选走 /products/api/suggestions。
        customer_name=resolved_customer_name,
        filters=filters,
        result=result,
        error=error,
        view=view,
        view_url=view_url,
        range_presets=range_presets,
        half_year_url=half_year_url,
        cents_to_yuan=cents_to_yuan,
        date_mode=date_mode,
        year_value=_parse_year(year_raw, today.year),
        start_year_value=month_start_year,
        start_month_value=month_start_month,
        end_year_value=month_end_year,
        end_month_value=month_end_month,
        selected_document_types=set(document_types),
        filter_chips=analytics_filter_chips(
            customer_id=customer_raw,
            customer_name=resolved_customer_name,
            product_name=product_name,
            document_types=document_types,
        ),
    ), (400 if error else 200)
