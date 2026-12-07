"""手机只读端蓝图 `/m/*`：浏览器直连，只 GET。

=========================== 不可动约束（写代码前先读） ===========================
1. **不调 `customer_balance_cents()`**：它在 `app/` 内零调用（只有测试在调），
   余额只用 `get_customer_account_ledger()`。
2. **`mobile_bp` 外一律 404，不是 403**：403 会告诉扫描者「这里有个东西」。
   天然 404 由「第二监听是独立 app、只挂本蓝图」保证（见 `mobile_app.py`）。
3. **只允许 GET；唯一例外是配对提交本身 `POST /m/pair`。**
   它只写 `data/mobile_devices.json`，绝不写 `erp.db`；也不经过主应用的
   `reject_cross_origin_mutations`（那正是第二监听必须独立成 app 的原因）。
   设置页同样**没有写端**：主题只是本地 `data-theme`，「重新配对」只是跳转；
   彻底断开只能在桌面端撤销设备。
4. 第二监听端口固定 `5001`，不自动漂移（端口是配对 base_url 的一部分）。
5. 主应用 `5000` 永绑 `127.0.0.1`。
6. 阶段一移动端**不落本地数据**：撤销设备即彻底失联。将来有人加缓存就悄悄破掉这条。
7. 「只读」由测试保证（`tests/test_mobile_readonly.py`），不能只靠这里的 `if`。
9. 所有查询走 `services/readonly_queries.py` 的 `mode=ro` 连接。
================================================================================
"""
from __future__ import annotations

from datetime import date
from urllib.parse import urlparse

from flask import (
    Blueprint,
    current_app,
    g,
    jsonify,
    make_response,
    redirect,
    render_template,
    request,
    url_for,
)

from erp.routes.mobile_api import API_SCHEMA
from erp.services import mobile_pairing, readonly_queries
from erp.utils.filter_chips import ORDER_TYPE_LABELS
from erp.utils.mobile_format import (
    month_day_label,
    quantity_text,
    short_date,
    timestamp_label,
    weekday_label,
)

mobile_bp = Blueprint("mobile", __name__, url_prefix="/m")

PAIR_FORM_FIELD = "code"

# 首屏「应收合计」扫的客户上限：与 `readonly_queries.list_customers()` 的默认上限一致。
# 上千家客户时首屏这个数字会偏小（列表本身也截断了并显示提示），不做分页求和 ——
# 手机端首屏只允许一次批量查询，宁可保守也不为一个数字多开连接。
RECEIVABLE_SCAN_LIMIT = 1000

# 配对失败的两句话必须能分开（`.alma/ux-review` C12）：原来「从没生成过码」和
# 「码真的过期了」返回同一句「配对码已过期」，用户不知道自己错在哪。
# 判定「有没有生成过码」要读设备登记文件，所以这条判断只能在路由层做
# （`services/mobile_pairing.verify_pair_code()` 只认整体 hash，不区分这两种情况）。
PAIR_NO_CODE_NOTICE = "电脑上还没有生成配对码：打开电脑端『设置 → 手机访问 → 生成配对码』"
PAIR_EXPIRED_NOTICE = "这个码已过期（有效期 2 分钟），请在电脑上重新生成"
# 码本身输错时 `verify_pair_code()` 返回「配对码不正确，还可以再试 N 次。」——
# 只有这一种失败值得保留前 5 位让用户改一个数字（C13）；锁定/过期/位数不对都重填。
PAIR_WRONG_CODE_PREFIX = "配对码不正确"
# 6 位码的长度只在服务层定义一份，路由层切「前 5 位」时引用它。
PAIR_CODE_LENGTH = mobile_pairing.PAIR_CODE_LENGTH


def _plain(body: str, status: int, *, title: str = "") -> "object":
    """最小响应：只用 media type，不渲染任何模板（拒非 GET 时用它）。"""
    response = make_response(body, status)
    response.headers["Content-Type"] = "text/plain; charset=utf-8"
    if title:
        response.headers["X-Mobile-Error"] = title
    return response


def _safe_next(value: str | None) -> str:
    """配对后跳转只接受站内相对路径（防开放重定向）。"""
    candidate = (value or "").strip()
    if not candidate.startswith("/") or candidate.startswith("//"):
        return url_for("mobile.today")
    parsed = urlparse(candidate)
    if parsed.scheme or parsed.netloc:
        return url_for("mobile.today")
    return candidate


def _safe_back(value: str | None, fallback: str) -> str:
    """详情页「返回」的落点：只接受手机端站内相对路径（`/m/...`），否则退回 `fallback`。

    为什么要这个参数（`.alma/ux-review` C8）：详情页的返回原来写死 `/m/orders`
    与 `/m/customers`，从「某客户的全部单据」点进一张单再返回，客户筛选就丢了。
    列表页把自己的 `request.full_path` 交给详情页带回去，返回时筛选条件还在。
    白名单只放 `/m/` 前缀：手机端没有第二个蓝图，任何站外 URL 一律丢掉。
    """
    candidate = (value or "").strip()
    if candidate != "/m" and not candidate.startswith("/m/"):
        return fallback
    parsed = urlparse(candidate)
    if parsed.scheme or parsed.netloc:
        return fallback
    return candidate


def _receivable_summary() -> dict:
    """首屏「应收合计 + 欠款家数」：正数余额求和（负数余额 = 我欠对方，不计入应收）。

    口径与桌面端两处完全一致，不新造算式：
    - `routes/accounts.py:81` 页头应收合计 = `sum(v for v in balances.values() if v > 0)`；
    - 余额本身来自 `readonly_queries.list_customers()` → `customer_balances()` 的批量 SQL，
      与 `accounting.customer_balance_map()` 同一套加减法（`tests/test_mobile_queries.py` 对拍）。
    """
    customers = readonly_queries.list_customers(limit=RECEIVABLE_SCAN_LIMIT)["customers"]
    owed = [item["balance_cents"] for item in customers if item["balance_cents"] > 0]
    return {"total_cents": sum(owed), "debtor_count": len(owed)}


@mobile_bp.before_request
def guard_readonly_and_pairing():
    """设备门 + 拒非 GET。`POST /m/pair` 是唯一例外。"""
    # 配对页自己的 GET / POST 都不过设备门：未配对时唯一可达的页面。
    if request.endpoint in {"mobile.pair", "mobile.pair_submit"}:
        return None
    if request.method not in {"GET", "HEAD", "OPTIONS"}:
        return _plain("手机端是只读页面，不支持这个操作。", 405)
    device = mobile_pairing.device_from_cookie(request.cookies.get(mobile_pairing.COOKIE_NAME))
    if device is None:
        return redirect(url_for("mobile.pair", next=request.path))
    g.mobile_device = device
    mobile_pairing.remember_success(device, request.remote_addr or "")
    return None


# ---------------------------------------------------------------------------
# 今日概览（新首屏）
# ---------------------------------------------------------------------------

@mobile_bp.get("/")
def today():
    overview = readonly_queries.today_overview()
    today_iso = overview["date"]
    for entry in overview["types"]:
        entry["label"] = ORDER_TYPE_LABELS[entry["type"]]
    return render_template(
        "mobile/today.html",
        nav_key="today",
        overview=overview,
        receivable=_receivable_summary(),
        today_iso=today_iso,
        date_label=month_day_label(today_iso),
        weekday=weekday_label(today_iso),
    )


# ---------------------------------------------------------------------------
# 客户
# ---------------------------------------------------------------------------

@mobile_bp.get("/customers")
def customers():
    q = (request.args.get("q") or "").strip()
    only_debt = (request.args.get("filter") or "") == "debt"
    # 排序：默认拼音（用户 2026-10-18 定稿），另一个选项是按欠款。
    # 只认这两个值，别的任何输入都退回默认，避免被拼错的 query 弄出空列表。
    sort = (request.args.get("sort") or "").strip()
    if sort not in {"pinyin", "debt"}:
        sort = "pinyin"
    result = readonly_queries.list_customers(q, only_debt=only_debt, sort=sort)
    return render_template(
        "mobile/customers/list.html",
        nav_key="customers",
        customers=result["customers"],
        truncated=result["truncated"],
        query=q,
        only_debt=only_debt,
        sort=sort,
    )


@mobile_bp.get("/customers/<int:customer_id>")
def customer_detail(customer_id: int):
    detail = readonly_queries.customer_detail(customer_id)
    if detail is None:
        return _not_found_page("这个客户不存在，可能已被删除。", back_url=url_for("mobile.customers"))
    price_list = readonly_queries.customer_price_list(customer_id) or {
        "customer": None,
        "prices": [],
        "price_count": 0,
        "truncated": False,
    }
    ledger_labels = {**ORDER_TYPE_LABELS, "payment": "收款", "adjustment": "账务调整"}
    for entry in detail["entries"]:
        entry["date_label"] = month_day_label(entry.get("date", ""))
        entry["type_label"] = ledger_labels.get(entry.get("type"), entry.get("type"))
    for document in detail["documents"]:
        document["type_label"] = ORDER_TYPE_LABELS.get(document["order_type"], document["order_type"])
    return render_template(
        "mobile/customers/detail.html",
        nav_key="customers",
        detail=detail,
        price_list=price_list,
        # 返回落点带上来源（客户列表的搜索/排序、商品详情页的筛选），见 `_safe_back`。
        back_url=_safe_back(request.args.get("back"), url_for("mobile.customers")),
    )


@mobile_bp.get("/customers/<int:customer_id>/prices")
def customer_prices(customer_id: int):
    """客户的全部专属价：商品名 + 该客户价格，点商品看这个商品在所有客户处的价。"""
    price_list = readonly_queries.customer_price_list(customer_id)
    if price_list is None:
        return _not_found_page("这个客户不存在，可能已被删除。", back_url=url_for("mobile.customers"))
    return render_template(
        "mobile/customers/prices.html",
        nav_key="customers",
        price_list=price_list,
    )


# ---------------------------------------------------------------------------
# 单据
# ---------------------------------------------------------------------------

@mobile_bp.get("/orders")
def orders():
    order_type = (request.args.get("order_type") or "").strip()
    if order_type not in ORDER_TYPE_LABELS:
        order_type = ""
    customer_id = request.args.get("customer_id", type=int) or 0
    customer_brief = readonly_queries.customer_brief(customer_id) if customer_id else None
    if customer_brief is None:
        customer_id = 0
    date_range = readonly_queries.resolve_mobile_range(request.args)
    today = date.today()
    years = sorted({today.year - 2, today.year - 1, today.year, int(date_range["year"])})
    result = readonly_queries.list_documents(
        order_type=order_type,
        start_date=date_range["start_date"],
        end_date=date_range["end_date"],
        customer_id=customer_id or None,
    )
    for document in result["documents"]:
        document["type_label"] = ORDER_TYPE_LABELS.get(document["order_type"], document["order_type"])
        document["day_label"] = short_date(document["business_date"])
    return render_template(
        "mobile/orders/list.html",
        nav_key="orders",
        documents=result["documents"],
        truncated=result["truncated"],
        order_type=order_type,
        customer_id=customer_id,
        customer_brief=customer_brief,
        date_range=date_range,
        years=years,
        today_iso=today.isoformat(),
    )


@mobile_bp.get("/orders/<order_type>/<int:document_id>")
def order_detail(order_type: str, document_id: int):
    if order_type not in ORDER_TYPE_LABELS:
        return _not_found_page("单据类型不正确。", back_url=url_for("mobile.orders"))
    document = readonly_queries.document_detail(order_type, document_id)
    if document is None:
        return _not_found_page("这张单据不存在，可能已作废或删除。", back_url=url_for("mobile.orders"))
    document["type_label"] = ORDER_TYPE_LABELS[document["order_type"]]
    document["status_label"] = {
        "draft": "草稿",
        "saved": "正式保存",
        "printed": "已打印",
        "void": "已作废",
    }.get(document["status"], document["status"])
    for item in document["items"]:
        item["quantity_label"] = quantity_text(
            item["quantity"], three_dp=item["quantity_3dp"], unit=item["unit"]
        )
    return render_template(
        "mobile/orders/detail.html",
        nav_key="orders",
        document=document,
        # 返回落点由来源页给（单据列表带客户/日期/类型筛选，今日首屏回今日），
        # 没给或给了站外地址才退回单据列表。见 `_safe_back`（`.alma/ux-review` C8）。
        back_url=_safe_back(request.args.get("back"), url_for("mobile.orders")),
    )


# ---------------------------------------------------------------------------
# 商品价
# ---------------------------------------------------------------------------

@mobile_bp.get("/products")
def products():
    q = (request.args.get("q") or "").strip()
    result = readonly_queries.product_price_summary(q)
    return render_template(
        "mobile/products/list.html",
        nav_key="products",
        result=result,
        query=q,
    )


@mobile_bp.get("/products/<int:product_id>")
def product_detail(product_id: int):
    """商品详情：这个商品在**每个客户**那里的专属价（用户点名的那个洞）。

    2026-10-24（用户要求，第七张截图）：详情页顶部固定商品名 + 搜索框 + 排序。
    搜索与排序都走**服务端 GET 参数**（`q` / `sort` / `order`），不做前端过滤：
    专属价最多 200 条，服务端过滤才与客户/商品列表同一套拼音匹配口径
    （`name_match_clause`），也保证刷新/返回后条件还在。
    """
    q = (request.args.get("q") or "").strip()
    sort = (request.args.get("sort") or "").strip()
    if sort not in {"price", "pinyin"}:
        sort = "price"
    order = (request.args.get("order") or "").strip()
    if order not in {"asc", "desc"}:
        order = "desc"
    detail = readonly_queries.product_customer_prices(product_id, q=q, sort=sort, order=order)
    if detail is None:
        return _not_found_page(
            "这个商品不存在，可能已被删除。", back_url=url_for("mobile.products")
        )
    customer_id = request.args.get("customer_id", type=int) or 0
    if customer_id and readonly_queries.customer_brief(customer_id) is None:
        customer_id = 0
    for price in detail["prices"]:
        special = price["price_cents"]
        recent = price["last_price_cents"]
        price["differs"] = recent is not None and special != recent
        price["gap_cents"] = abs(int(special) - int(recent)) if price["differs"] else 0
    back_url = (
        url_for("mobile.customer_prices", customer_id=customer_id)
        if customer_id
        else url_for("mobile.products")
    )
    return render_template(
        "mobile/products/detail.html",
        nav_key="products",
        detail=detail,
        customer_id=customer_id,
        back_url=back_url,
        query=q,
        sort=sort,
        order=order,
    )


# ---------------------------------------------------------------------------
# 设置（无写端）
# ---------------------------------------------------------------------------

@mobile_bp.get("/settings")
def settings():
    device = g.get("mobile_device") or {}
    address = request.host
    return render_template(
        "mobile/settings.html",
        nav_key="settings",
        address=address,
        device=device,
        device_paired_label=timestamp_label(device.get("paired_at", "")),
        last_success_label=timestamp_label(mobile_pairing.last_success_at()),
        app_version=current_app.config.get("ERP_VERSION", ""),
        shop_name=current_app.config.get("ERP_SHOP_NAME", ""),
    )


# ---------------------------------------------------------------------------
# 配对（唯一 POST）
# ---------------------------------------------------------------------------

@mobile_bp.get("/pair")
def pair():
    """配对页。同时下发「这台设备是谁」的 uid cookie（**不是**认证凭据）。

    为什么要服务端下发而不是前端 JS 生成：没有 JS 也要能配对（配对页是唯一
    兜底入口，见设置页那套「JS 挂了还能配」的口径）。服务端在渲染时种 cookie，
    `pair_submit` 自己读回来，不依赖任何客户端脚本。

    为什么需要它：浏览器每次清 cookie / 换浏览器都要重新配对，没有稳定 uid
    就会在设置页长出好几条「浏览器」记录。uid 只用于合并展示，不参与认证。
    """
    existing_uid = mobile_pairing.normalize_device_uid(
        request.cookies.get(mobile_pairing.UID_COOKIE_NAME)
    )
    new_uid = "" if existing_uid else mobile_pairing.new_device_uid()
    response = make_response(
        render_template(
            "mobile/pair.html",
            nav_key="pair",
            error="",
            next_path=_safe_next(request.args.get("next")),
            lock_seconds=mobile_pairing.lock_remaining_seconds(),
            # 首次进页面没有要保留的位；只有提交失败才预填前 5 位（C13）。
            prefill="",
        )
    )
    if new_uid:
        response.set_cookie(
            mobile_pairing.UID_COOKIE_NAME,
            new_uid,
            max_age=400 * 24 * 3600,
            httponly=True,
            samesite="Lax",
            path="/",
        )
    return response


@mobile_bp.post("/pair")
def pair_submit():
    next_path = _safe_next(request.form.get("next"))
    code = _submitted_pair_code(request.form)
    label = (request.form.get("label") or "").strip()
    # uid 优先取表单（测试/手工提交可直接给），否则取配对页种下的 cookie。
    uid = mobile_pairing.normalize_device_uid(
        request.form.get("device_uid") or request.cookies.get(mobile_pairing.UID_COOKIE_NAME)
    )
    # 先分「根本没生成过码」与「码过期了」：`verify_pair_code()` 对这两种情况返回
    # 同一句「配对码已过期」，而首次配对的人手里压根没有码 —— 那句话等于没说
    # （`.alma/ux-review` C12）。锁定时不抢答，让服务层给出准确的剩余分钟数。
    if not _pair_code_on_file() and mobile_pairing.lock_remaining_seconds() == 0:
        cookie_value, error = "", PAIR_NO_CODE_NOTICE
    else:
        cookie_value, error = mobile_pairing.verify_pair_code(
            code,
            label=label or _device_label_from_agent(request.headers.get("User-Agent", "")),
            ip=request.remote_addr or "",
            # 这个蓝图只服务浏览器页面，所以固定报 browser。
            platform=mobile_pairing.PLATFORM_BROWSER,
            uid=uid,
        )
        if error and "过期" in error:
            # 服务层只说「已过期」，不告诉用户有效期多长；这里补上（同一句话在两处
            # 分散维护是刻意的：服务层还被桌面设置页与原生接口复用，不改它的文案）。
            error = PAIR_EXPIRED_NOTICE
    if error:
        return (
            render_template(
                "mobile/pair.html",
                nav_key="pair",
                error=error,
                next_path=next_path,
                lock_seconds=mobile_pairing.lock_remaining_seconds(),
                # 只输错一位时保留前 5 位、聚焦最后一格（C13）：整页清空逼用户重打 6 位，
                # 而输错 5 次就锁 5 分钟，手抖的成本太高。
                prefill=code[: PAIR_CODE_LENGTH - 1] if error.startswith(PAIR_WRONG_CODE_PREFIX) else "",
            ),
            400,
        )
    response = redirect(next_path)
    response.set_cookie(
        mobile_pairing.COOKIE_NAME,
        cookie_value,
        max_age=400 * 24 * 3600,
        httponly=True,
        samesite="Lax",
        path="/",
    )
    # 保底：配对成功后把 uid 再种一次（cookie 被清过但表单里带了 uid 的情况）。
    if uid:
        response.set_cookie(
            mobile_pairing.UID_COOKIE_NAME,
            uid,
            max_age=400 * 24 * 3600,
            httponly=True,
            samesite="Lax",
            path="/",
        )
    return response


def _pair_code_on_file() -> bool:
    """电脑端是否**生成过**配对码（磁盘上有 hash 就算，不管有没有过期）。

    只读一次设备登记文件，不写、不消耗次数 —— 这一步只是为了选对失败文案，
    真正的判定仍然在 `verify_pair_code()` 里（它才是唯一写者）。
    """
    return bool((mobile_pairing.load_store().get("code") or {}).get("hash"))


def _submitted_pair_code(form) -> str:
    """从表单里取出 6 位数字。

    两条路都要走：页面有 JS 时由 `mobile.js` 把 6 个格收集进隐藏字段 `code`；
    JS 挂了（配对页是唯一兜底入口，必须无脚本可用）时隐藏字段永远是空的，
    真正的表单数据是 `digit0..digit5` 六格 —— 只读 `code` 会让无 JS 用户
    填满 6 格仍被回一句「请输入电脑上显示的 6 位数字。」
    """
    code = "".join(ch for ch in str(form.get(PAIR_FORM_FIELD) or "") if ch.isdigit())
    if len(code) == PAIR_CODE_LENGTH:
        return code
    digits = "".join(
        str(form.get(f"digit{index}") or "") for index in range(PAIR_CODE_LENGTH)
    )
    return "".join(ch for ch in digits if ch.isdigit())


def _device_label_from_agent(user_agent: str) -> str:
    """从 UA 里挑一个能认出手机的短名字（只作设备列表展示用）。"""
    agent = (user_agent or "").lower()
    for token, name in (
        ("iphone", "iPhone"),
        ("ipad", "iPad"),
        ("android", "Android 手机"),
        ("windows", "Windows 浏览器"),
        ("macintosh", "Mac 浏览器"),
    ):
        if token in agent:
            return name
    return "手机"


def _not_found_page(message: str, *, back_url: str):
    return (
        render_template("mobile/not_found.html", nav_key="", message=message, back_url=back_url),
        404,
    )


def _api_error(message: str, status: int):
    """`/m/api/*` 的错误也必须走 JSON 信封（状态码照旧是 404/500）。

    为什么：原生端 `ApiClient.extractError` 只认 `{"ok": false, "error": ...}`。
    404/500 原来走 HTML 模板，安卓端解析不到 `error` 字段，只能回落到
    「请求失败（HTTP 404）」，`StartupRoute` 还会把它归到 `SERVER_ERROR` ——
    用户看到「服务器出错」，实际只是接口路径变了或服务端读数据时出了一次错。
    `needs_pairing` 固定 false：404/500 都不是「需要配对」，别让客户端把用户
    踢回配对页。
    """
    response = jsonify(
        {"schema": API_SCHEMA, "ok": False, "error": message, "needs_pairing": False}
    )
    response.status_code = status
    return response


@mobile_bp.app_errorhandler(404)
def handle_404(error):  # pragma: no cover - 只影响手机端体验，不影响只读契约
    if request.path.startswith("/m/api/"):
        return _api_error("接口不存在，请升级手机 App（版本与服务端不一致）。", 404)
    return (
        render_template(
            "mobile/not_found.html",
            nav_key="",
            message="你访问的页面不存在，可能链接已失效。",
            back_url=url_for("mobile.today"),
        ),
        404,
    )


@mobile_bp.app_errorhandler(500)
def handle_500(error):  # pragma: no cover
    if request.path.startswith("/m/api/"):
        return _api_error("手机端读数据时出错了，请稍后重试。", 500)
    return (
        render_template(
            "mobile/not_found.html",
            nav_key="",
            message="手机端读数据时出错了，请回到首页重试。",
            back_url=url_for("mobile.today"),
        ),
        500,
    )


@mobile_bp.app_errorhandler(405)
def handle_405(error):
    """方法不允许：`/m/api/*` 也走 JSON 信封。

    为什么单独加：`mobile_api.py` 的 `before_request` 里有一段「只读守卫」，但它
    **拦不到真正的 405** —— Flask 在 `before_request` 之前就做完路由匹配，
    `POST /m/api/today` 直接由 Werkzeug 抛 `MethodNotAllowed`，那段代码永远不执行。
    实测（2026-11-24）：`POST /m/api/today` 回的是英文 HTML `405 Method Not Allowed`，
    安卓端 `extractError` 解析不到 `error` 字段。

    非 API 路径原样交回给 Flask 默认处理（返回 error 对象，由 Flask 生成默认响应）——
    页面上的 405 保持原样，不为了 API 顺手改掉 HTML 那套。
    """
    if request.path.startswith("/m/api/"):
        return _api_error("手机端是只读接口，不支持这个操作。", 405)
    return error
