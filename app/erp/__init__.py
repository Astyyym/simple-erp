import os
import hashlib
from pathlib import Path
from datetime import date, datetime, timedelta, timezone
from urllib.parse import urlsplit

from flask import Flask, jsonify, render_template, request

from .auth import ensure_auth_defaults, current_username, is_desktop_shell
from .config import (
    SLIP_SIZE,
    SLIP_SIZE_CHOICES,
    ensure_data_location_initialized,
    load_config,
    bundled_root,
    first_run_prompt_due,
    missing_print_info_fields,
    runtime_root,
    slip_row_padding_mm,
    slip_size_from_config,
)
from .db import CURRENT_SCHEMA_VERSION, get_db, init_db, integrity_check
from .utils.money import cents_to_yuan, micro_to_yuan
from .utils.quantity import format_quantity, format_quantity_3dp
from .services.accounting import customer_balance_map
from .services.master_data_quality import (
    customer_completion_hint,
    customer_needs_completion,
    origin_label,
    product_completion_hint,
    product_missing_keys,
    product_missing_summary,
    product_needs_completion,
)
from .utils.errors import error_response, wants_json as _wants_json
from .routes.accounts import accounts_bp
from .routes.analytics import analytics_bp
from .routes.auth import auth_bp
from .routes.customers import customers_bp
from .routes.docs import docs_bp
from .routes.orders import orders_bp
from .routes.products import products_bp
from .routes.purchases import purchases_bp
from .routes.recycle import recycle_bp
from .routes.search import search_bp
from .routes.settings import settings_bp
from .utils.logging import setup_logging
from .utils.nav import nav_state


def app_version() -> str:
    env_version = os.environ.get("ERP_VERSION")
    if env_version:
        return env_version
    for root in (runtime_root(), bundled_root()):
        version_path = Path(root) / "VERSION"
        if version_path.exists():
            return version_path.read_text(encoding="utf-8").strip()
    return "v0.0.0"


def _normalized_origin(value: str | None) -> tuple[str, str, int] | None:
    if not value:
        return None
    try:
        parsed = urlsplit(value)
        if (
            parsed.scheme.lower() not in {"http", "https"}
            or not parsed.hostname
            or parsed.username is not None
            or parsed.password is not None
            or parsed.path not in {"", "/"}
            or parsed.query
            or parsed.fragment
        ):
            return None
        scheme = parsed.scheme.lower()
        port = parsed.port
    except ValueError:
        return None
    if port is None:
        port = 443 if scheme == "https" else 80
    return scheme, parsed.hostname.lower(), port


_STATIC_FINGERPRINTS: dict[str, str] = {}


def _static_url(filename: str) -> str:
    """带内容指纹的静态资源地址。

    为什么要指纹而不是直接手写版本串：手写串会忘、会撞（两个文件共用
    一个 v），而这里按文件**内容**算 sha1，改一个字节地址就变，没改就一直命中
    浏览器缓存。配合 SEND_FILE_MAX_AGE_DEFAULT（一年）才能真正省掉往返。
    """
    from flask import url_for

    stamp = _STATIC_FINGERPRINTS.get(filename)
    if stamp is None:
        path = Path(__file__).with_name("static").joinpath(*filename.split("/"))
        try:
            stamp = hashlib.sha1(path.read_bytes()).hexdigest()[:10]
        except OSError:
            # 文件不存在时退回时间戳 0：地址稳定、不抛错，页面照常渲染。
            stamp = "0"
        _STATIC_FINGERPRINTS[filename] = stamp
    return url_for("static", filename=filename, v=stamp)


def create_app() -> Flask:
    ensure_data_location_initialized()
    setup_logging()
    app = Flask(__name__)
    # 单联容量真源注入 Jinja：打印（4 个渲染点都渲染 orders/print_template.html）与
    # 三份录入页模板读同一个值，任一渲染点都不用各自写死数字。
    # P6（2026-10-14）起该值可在设置页选 6/8/10/12：这里注入的是**默认值**，
    # 请求内由 context processor 按当前配置覆盖（模板上下文优先于 jinja 全局）；
    # `utils/purchase_pdf.py` 绕过 context processor 直渲模板，由它显式传值。
    app.jinja_env.globals["slip_size"] = SLIP_SIZE
    app.jinja_env.globals["slip_row_padding_mm"] = slip_row_padding_mm(SLIP_SIZE)
    cfg = ensure_auth_defaults(load_config())
    app.config["ERP_CONFIG"] = cfg
    app.config["ERP_VERSION"] = app_version()
    app.config["SECRET_KEY"] = os.environ.get("ERP_SECRET_KEY", "local-fire-erp-dev-secret")
    app.config["PERMANENT_SESSION_LIFETIME"] = timedelta(days=7)
    # 静态资源长缓存：默认 Flask 发的是 Cache-Control: no-cache，
    # 手机端每次切页都要把 mobile.css(29KB) / mobile.js(22KB) 重新验证一遍，
    # 多两次往返 ≈ 多 300ms。这里给静态资源打长缓存 + 内容指纹（URL 里的 ?v=）。
    # 模板一律用 static_url() 生成地址，指纹变了地址就变，不会让老缓存挡住新样式。
    app.config["SEND_FILE_MAX_AGE_DEFAULT"] = 31536000
    init_db()

    @app.context_processor
    def inject_globals():
        cfg_now = load_config()
        app.config["ERP_CONFIG"] = cfg_now
        slip_size_now = slip_size_from_config(cfg_now)
        return {
            "app_version": app.config["ERP_VERSION"],
            # 备份与恢复面板要把「恢复后会升级到哪个版本」写出来，硬编码过 v15 已经过期。
            # 真源只有 db.CURRENT_SCHEMA_VERSION 一处。
            "schema_version": CURRENT_SCHEMA_VERSION,
            "erp_config": cfg_now,
            # P6：单联打印行数按当前配置下发（打印模板与三份录入页同源）。
            "slip_size": slip_size_now,
            "slip_size_choices": SLIP_SIZE_CHOICES,
            "slip_row_padding_mm": slip_row_padding_mm(slip_size_now),
            "shop_name": cfg_now.get("shop_name", ""),
            "ui_theme": cfg_now.get("ui_theme", "light"),
            "ui_scale": cfg_now.get("ui_scale", "100"),
            "ui_font_weight": cfg_now.get("ui_font_weight", "standard"),
            "ui_show_hints": bool(cfg_now.get("ui_show_hints", True)),
            "current_user": current_username(),
            "is_desktop": is_desktop_shell(),
            "static_url": _static_url,
            # Permanent no-login product default.
            "auth_enabled": False,
            "format_quantity": format_quantity,
            "format_quantity_3dp": format_quantity_3dp,
            "micro_to_yuan": micro_to_yuan,
            # G-0：档案来源标签与「待补全」判定，页面与筛选共用同一口径。
            # v14：商品侧旧口径「型号为空」随 spec 列删除；2026-10-14 按新口径
            # （开单自动建档 + 品牌为空）恢复商品侧待补全。
            "origin_label": origin_label,
            "customer_needs_completion": customer_needs_completion,
            "customer_completion_hint": customer_completion_hint,
            "product_needs_completion": product_needs_completion,
            "product_completion_hint": product_completion_hint,
            # 编辑页按具体字段打 ⚠：只暴露「缺哪个键 / 缺哪些短名」，判定仍走上面同一口径。
            "product_missing_keys": product_missing_keys,
            "product_missing_summary": product_missing_summary,
            # E-5：打印用店铺信息缺哪些（页面提示与路由判定共用同一口径）。
            "print_info_missing": missing_print_info_fields(cfg_now),
            # 2026-10-21：首次使用引导弹窗是否该弹（公司名仍是出厂默认值 / 未关提示 / 不在冷却期）。
            "first_run_prompt_due": first_run_prompt_due(cfg_now),
            # 侧栏高亮：按路由 owner 判定（见 utils/nav.py）。
            # nav_state 内部自取 request 并在无请求上下文时返回「无高亮」，
            # 因为打印模板也会经过 context processor 渲染。
            "nav": nav_state(),
        }

    @app.before_request
    def reject_cross_origin_mutations():
        if request.method in {"GET", "HEAD", "OPTIONS"}:
            return None
        fetch_site = request.headers.get("Sec-Fetch-Site", "").strip().lower()
        if fetch_site in {"cross-site", "same-site"}:
            return error_response("跨站写请求已拒绝。", 403, title="请求被拒绝")
        origin = request.headers.get("Origin")
        if origin is not None and _normalized_origin(origin) != _normalized_origin(request.host_url):
            return error_response("跨站写请求已拒绝。", 403, title="请求被拒绝")
        return None

    @app.errorhandler(404)
    def handle_not_found(error):
        """未匹配 URL / 记录不存在：给中文页面，不再是英文默认页。"""
        if _wants_json():
            return jsonify({"error": "请求的页面或记录不存在", "message": "请求的页面或记录不存在"}), 404
        return render_template(
            "error.html",
            error_message="你访问的页面或记录不存在，可能链接已失效、记录已被删除，或地址输入有误。",
            status_code=404,
            error_title="页面不存在",
            back_url="/",
            severity="error",
        ), 404

    @app.errorhandler(500)
    def handle_server_error(error):
        """未预期的服务器错误：中文页面，不暴露内部异常细节。"""
        if _wants_json():
            return jsonify({"error": "服务器内部错误，请重试或返回上一页", "message": "服务器内部错误，请重试或返回上一页"}), 500
        return render_template(
            "error.html",
            error_message="本地服务处理这次请求时出现异常，操作可能未生效。请返回重试；若持续出现，请检查数据目录与服务日志。",
            status_code=500,
            error_title="服务器内部错误",
            back_url="/",
            severity="error",
        ), 500

    @app.errorhandler(Exception)
    def handle_unexpected(error):
        # 保留 HTTPException（如 404/403）的原状态码，其余一律按 500 呈现，绝不外泄堆栈。
        from werkzeug.exceptions import HTTPException
        if isinstance(error, HTTPException):
            return error
        app.logger.exception("未处理异常: %s", error)
        return handle_server_error(error)

    # Login gate removed: permanent free access for local single-machine use.
    # is_authenticated() remains True for any residual callers.

    app.register_blueprint(auth_bp)
    app.register_blueprint(products_bp)
    app.register_blueprint(purchases_bp)
    app.register_blueprint(customers_bp)
    app.register_blueprint(orders_bp)
    app.register_blueprint(docs_bp)
    app.register_blueprint(accounts_bp)
    app.register_blueprint(analytics_bp)
    app.register_blueprint(recycle_bp)
    app.register_blueprint(search_bp)
    app.register_blueprint(settings_bp)

    @app.get("/")
    def index():
        today = date.today()
        today_iso = today.isoformat()
        with get_db() as conn:
            metrics = conn.execute(
                """
                SELECT
                    COALESCE(SUM(total_amount_cents), 0) AS net_amount_cents,
                    COUNT(CASE WHEN order_type='sale' THEN 1 END) AS sales_count,
                    COUNT(CASE WHEN order_type='return' THEN 1 END) AS returns_count
                FROM orders
                WHERE order_date=?
                  AND status IN ('saved', 'printed')
                  AND deleted_at IS NULL
                """,
                (today_iso,),
            ).fetchone()
            # 2026-10-24 用户要求：工作台指标卡补齐「拿货单 / 退拿货单」，与手机端
            # 今日概览的四类口径对齐（拿货/退拿货走 business_date + status='saved'，
            # 与 routes/purchases.py:_purchase_today_history 同源；四类不相加，
            # 所以这里只给笔数，金额仍只由「今日净业务额」（销售 − 退货）承担）。
            purchase_counts = conn.execute(
                """
                SELECT
                    (SELECT COUNT(*) FROM purchase_orders
                      WHERE business_date=? AND status='saved' AND deleted_at IS NULL) AS purchase_count,
                    (SELECT COUNT(*) FROM purchase_return_orders
                      WHERE business_date=? AND status='saved' AND deleted_at IS NULL) AS purchase_return_count
                """,
                (today_iso, today_iso),
            ).fetchone()
            recent_rows = conn.execute(
                """
                SELECT o.id, o.order_no, o.order_date, o.total_amount_cents,
                       o.order_type, o.status, o.created_at,
                       COALESCE(c.name, '（未知客户）') AS customer_name
                FROM orders AS o
                LEFT JOIN customers AS c ON c.id=o.customer_id
                WHERE o.order_type IN ('sale', 'return')
                  AND o.status IN ('saved', 'printed')
                  AND o.deleted_at IS NULL
                ORDER BY o.created_at DESC, o.id DESC
                LIMIT 5
                """
            ).fetchall()
            # 2026-12-08（B-账款 B9 / 首页缺口）：工作台补「应收合计」。
            # 余额口径**不在这里写 SQL**：直接复用账款页/客户页同一个服务层函数
            # `customer_balance_map()`（期初 + 销售/退货 + 调整 − 收款 − 拿货 + 退拿货），
            # 首页显示的数与点进去看到的数必然一致。
            balances = customer_balance_map(conn)
            customer_rows = conn.execute(
                "SELECT id, name FROM customers WHERE deleted_at IS NULL"
            ).fetchall()
            # 空库首启（D-首启 C1/C2/C3）：客户 / 商品 / 单据三者全空才认为「第一次用」，
            # 用的是与列表页同一套「未删除 + 正式单据」口径，回收站里的不算数。
            inventory = conn.execute(
                """
                SELECT
                    (SELECT COUNT(*) FROM customers WHERE deleted_at IS NULL) AS customer_count,
                    (SELECT COUNT(*) FROM products WHERE deleted_at IS NULL) AS product_count,
                    (SELECT COUNT(*) FROM orders
                      WHERE deleted_at IS NULL AND status IN ('saved','printed')) AS sale_return_count,
                    (SELECT COUNT(*) FROM purchase_orders
                      WHERE deleted_at IS NULL AND status='saved') AS purchase_count,
                    (SELECT COUNT(*) FROM purchase_return_orders
                      WHERE deleted_at IS NULL AND status='saved') AS purchase_return_count
                """
            ).fetchone()
        recent_orders = []
        for row in recent_rows:
            order = dict(row)
            created_at = datetime.fromisoformat(order["created_at"])
            if created_at.tzinfo is None:
                created_at = created_at.replace(tzinfo=timezone.utc)
            order["created_at_display"] = created_at.astimezone().strftime("%Y-%m-%d %H:%M")
            amount_cents = order["total_amount_cents"]
            amount_sign = "−" if amount_cents < 0 else ""
            order["amount_display"] = f"{amount_sign}¥{cents_to_yuan(abs(amount_cents))}"
            recent_orders.append(order)

        # 应收合计 = 正数余额求和（负数余额是「我欠对方」，不进应收），家数同一口径。
        debtor_rows = [
            (balances.get(int(row["id"]), 0), row["name"] or "")
            for row in customer_rows
            if balances.get(int(row["id"]), 0) > 0
        ]
        receivable_total_cents = sum(amount for amount, _ in debtor_rows)
        top_debtor = max(debtor_rows, key=lambda item: (item[0], item[1]), default=None)
        document_count = (
            int(inventory["sale_return_count"])
            + int(inventory["purchase_count"])
            + int(inventory["purchase_return_count"])
        )
        first_run_empty = (
            int(inventory["customer_count"]) == 0
            and int(inventory["product_count"]) == 0
            and document_count == 0
        )

        return render_template(
            "index.html",
            today_display=f"{today.year}年{today.month}月{today.day}日",
            today_net_amount_cents=metrics["net_amount_cents"],
            today_sales_count=metrics["sales_count"],
            today_returns_count=metrics["returns_count"],
            today_purchases_count=purchase_counts["purchase_count"],
            today_purchase_returns_count=purchase_counts["purchase_return_count"],
            recent_orders=recent_orders,
            receivable_total_cents=receivable_total_cents,
            receivable_debtor_count=len(debtor_rows),
            top_debtor_name=top_debtor[1] if top_debtor else "",
            top_debtor_cents=top_debtor[0] if top_debtor else 0,
            has_documents=document_count > 0,
            first_run_empty=first_run_empty,
            cents_to_yuan=cents_to_yuan,
        )

    @app.get("/health")
    def health():
        return {
            "status": "ok",
            "database": integrity_check(),
            "version": app.config["ERP_VERSION"],
            "data_root": load_config().get("data_root"),
            "auth": "disabled",
        }

    return app
