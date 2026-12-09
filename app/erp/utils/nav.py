"""侧栏导航归属：由路由 endpoint 决定高亮项，而不是 URL 路径前缀。

背景（2026-10-10 用户反馈）：往来对账的真实路由是 `/analytics/reconciliation`，
但它由账款管理页进入。原来的 `request.path.startswith('/analytics')` 必然把高亮
打在「数据分析」上，而返回按钮写着「返回账款管理」——两处打架。

路径前缀法匹配的是「服务命名空间」，不是「用户所在模块」；每新增一个跨模块页面
就会再错一次。这里改为 endpoint → owner 映射。

2026-10-14：往来对账整体并入账款模块（路由 `/accounts/reconciliation`），
不再有跨模块页面，`from=` 来源覆盖机制随之删除——该机制有三个漏点
（勾选后跳转、全选 redirect、打印预览 return_to 都会丢参数），已实测复现。
现在归属由 endpoint 直接决定，设计上不可能再错。

调用方：`app/erp/__init__.py` 的 context processor 注入模板变量 `nav`。

注意：本模块被 context processor 调用，而 context processor 也会在**没有请求上下文**
时被触发（例如测试里直接 `render_template` 渲染打印模板）。所以 `nav_state()` 内部
必须自己容错，不能假定 `request` 可用；默认值取「无高亮」。
"""
from __future__ import annotations

from flask import has_request_context, request

# owner 取值：workbench / sale_entry / return_entry / purchase_entry /
# purchase_return_entry / documents / accounts / analytics / products /
# customers / recycle / settings
_OWNER_BY_ENDPOINT: dict[str, str] = {
    "index": "workbench",
    # 单据管理：销售/退货列表、详情、编辑、PDF 与导出
    "orders.list_orders": "documents",
    "orders.view_order": "documents",
    "orders.edit_order": "documents",
    "orders.order_pdf": "documents",
    "orders.orders_summary_pdf": "documents",
    "orders.export_sales_orders_excel": "documents",
    "orders.export_return_orders_excel": "documents",
    # 开单：销售 / 退货 / 拿货 / 退拿货
    "orders.new_order": "sale_entry",
    "orders.new_return_order": "return_entry",
    "purchases.new_purchase": "purchase_entry",
    "purchases.purchase_detail": "purchase_entry",
    "purchases.edit_purchase": "purchase_entry",
    "purchases.purchase_pdf": "purchase_entry",
    "purchases.new_return": "purchase_return_entry",
    "purchases.return_detail": "purchase_return_entry",
    "purchases.edit_return": "purchase_return_entry",
    "purchases.purchase_return_pdf": "purchase_return_entry",
    # 其余一级模块
    "accounts.accounts": "accounts",
    # 往来对账（2026-10-14 起在账款模块内，endpoint 即 owner）
    "accounts.reconciliation": "accounts",
    "accounts.reconciliation_pdf": "accounts",
    # 对账台账（2026-12-08）：不新增侧栏项，但它是从「账款管理 → 往来对账 → 查看台账」
    # 走进来的第三层页面 —— 归 accounts，否则侧栏会在这一页整条不高亮。
    "accounts.reconciliations": "accounts",
    "accounts.reconciliation_issue": "accounts",
    "accounts.reconciliation_confirm": "accounts",
    "accounts.reconciliation_unissue": "accounts",
    "analytics.analytics_center": "analytics",
    "products.list_products": "products",
    "products.edit_product": "products",
    "customers.list_customers": "customers",
    "customers.edit_customer": "customers",
    "docs.list_docs": "docs",
    "docs.edit_doc": "docs",
    "recycle.recycle_bin": "recycle",
    "settings.settings_page": "settings",
}

_NAV_KEYS = (
    "workbench",
    "order_entry",
    "sale_entry",
    "return_entry",
    "purchase_entry",
    "purchase_return_entry",
    "documents",
    "accounts",
    "analytics",
    "products",
    "customers",
    "docs",
    "recycle",
    "settings",
)


def nav_owner(endpoint: str | None) -> str | None:
    """当前页所属的侧栏条目；未登记的路由返回 None（不高亮任何一项）。"""
    return _OWNER_BY_ENDPOINT.get(endpoint or "")


def nav_state(endpoint: str | None = None) -> dict[str, bool]:
    """模板用的高亮布尔表。同一页最多一项为 True。

    可在无请求上下文时调用（打印模板渲染）：此时取当前 request 的值，取不到就
    返回「全部不高亮」。
    """
    if endpoint is None and has_request_context():
        endpoint = request.endpoint
    owner = nav_owner(endpoint)
    state = {key: False for key in _NAV_KEYS}
    if owner in state:
        state[owner] = True
    # 「开单」是父条目：四类开单页（销售/退货/拿货/退拿货）都同时点亮父与对应子项。
    # 2026-11-18 用户反馈：点「拿货单」「退拿货单」时「开单」没跟着选中，
    # 而销售/退货会 —— 父项是这四页共同的容器，四类应当一致，不该有历史特例。
    if owner in {"sale_entry", "return_entry", "purchase_entry", "purchase_return_entry"}:
        state["order_entry"] = True
    return state
