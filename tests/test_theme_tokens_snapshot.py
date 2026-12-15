"""base.html 内联 <style> 里的主题 token 快照测试（2026-12-15 补）。

背景：主题 token 定义分散在 base.html 的几段 CSS 里 ——
- `:root`（浅色默认/兜底）
- `html[data-ui-theme="dark"]`（深色）
- `@media (prefers-color-scheme: ...)` 里的 `html[data-ui-theme="system"]`（跟随系统）

在此之前它们**零测试覆盖**：删错任何一处（例如误删活主题块，或把后面胜出的
定义当死代码删掉）都没有测试会变红。这份快照把「4 种主题态 × 7 个关键 token」
在页面里最终解析出的值钉死，期望值取自 2026-12-15 清理死 CSS **之前**的 HTML。

不依赖浏览器：用 Flask test_client 拉真实渲染出的 HTML，从内联 <style> 里按
CSS 层叠（选择器特异性 + 源码顺序 + prefers-color-scheme 媒体查询）解析出
对应主题态下胜出的 token 值，与硬编码期望值比对。
"""
import re

import pytest

from erp import create_app
from erp.config import save_config
from erp.db import init_db

# 渲染 base.html 的 9 个主要页面
PAGES = (
    "/",
    "/products/",
    "/customers/",
    "/orders/",
    "/accounts/",
    "/analytics/",
    "/docs/",
    "/recycle/",
    "/settings/",
)

# (状态名, <html data-ui-theme> 的取值, prefers-color-scheme 的取值)
THEME_STATES = (
    ("light", "light", None),
    ("dark", "dark", None),
    ("system-dark", "system", "dark"),
    ("system-light", "system", "light"),
)

TOKENS = (
    "--erp-sidebar",
    "--erp-sidebar-hover",
    "--erp-sidebar-glass",
    "--erp-sidebar-border",
    "--erp-success",
    "--erp-danger",
    "--erp-primary",
)

# 基线（清理死 CSS 之前）实测的解析值：4 种主题态各一组。
EXPECTED = {
    "light": {
        "--erp-sidebar": "#f1f3f6",
        "--erp-sidebar-hover": "#e7ebf1",
        "--erp-sidebar-glass": "#f1f3f6",
        "--erp-sidebar-border": "rgba(23,32,51,.10)",
        "--erp-success": "#17803d",
        "--erp-danger": "#c73535",
        "--erp-primary": "#2563eb",
    },
    "dark": {
        "--erp-sidebar": "#0f141d",
        "--erp-sidebar-hover": "#1c2535",
        "--erp-sidebar-glass": "#0f141d",
        "--erp-sidebar-border": "rgba(255,255,255,.12)",
        "--erp-success": "#34d399",
        "--erp-danger": "#f87171",
        "--erp-primary": "#3b82f6",
    },
    "system-dark": {
        "--erp-sidebar": "#0f141d",
        "--erp-sidebar-hover": "#1c2535",
        "--erp-sidebar-glass": "#0f141d",
        "--erp-sidebar-border": "rgba(255,255,255,.12)",
        "--erp-success": "#34d399",
        "--erp-danger": "#f87171",
        "--erp-primary": "#3b82f6",
    },
    "system-light": {
        "--erp-sidebar": "#f1f3f6",
        "--erp-sidebar-hover": "#e7ebf1",
        "--erp-sidebar-glass": "#f1f3f6",
        "--erp-sidebar-border": "rgba(23,32,51,.10)",
        "--erp-success": "#17803d",
        "--erp-danger": "#c73535",
        "--erp-primary": "#2563eb",
    },
}


def _strip_comments(css: str) -> str:
    return re.sub(r"/\*.*?\*/", "", css, flags=re.S)


def _find_matching_brace(css: str, open_index: int) -> int:
    """从 `{` 的下标出发，返回与之配对的 `}` 下标（跳过字符串）。"""
    depth = 0
    i = open_index
    quote = None
    while i < len(css):
        ch = css[i]
        if quote:
            if ch == "\\":
                i += 2
                continue
            if ch == quote:
                quote = None
        elif ch in "\"'":
            quote = ch
        elif ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0:
                return i
        i += 1
    raise ValueError("CSS 花括号不配对")


_PREFERS_SCHEME_RE = re.compile(
    r"^@media\s*\(\s*prefers-color-scheme\s*:\s*(dark|light)\s*\)$"
)


def _iter_style_rules(css: str, media_cond=None):
    """把 CSS 拆成 (媒体条件, 选择器文本, 声明文本)。

    媒体条件：None = 无条件；"dark" / "light" = 位于 prefers-color-scheme 查询内。
    其余 at-rule（max-width 宽度查询 / @supports / @container / @keyframes）
    整块跳过，不参与主题 token 解析。
    """
    i = 0
    n = len(css)
    while i < n:
        while i < n and css[i] in " \t\r\n;":
            i += 1
        if i >= n:
            break
        j = i
        quote = None
        while j < n:
            ch = css[j]
            if quote:
                if ch == "\\":
                    j += 2
                    continue
                if ch == quote:
                    quote = None
            elif ch in "\"'":
                quote = ch
            elif ch in "{;":
                break
            j += 1
        if j >= n:
            break
        prelude = css[i:j].strip()
        if css[j] == ";":
            i = j + 1  # @import / @charset 这类语句
            continue
        close = _find_matching_brace(css, j)
        body = css[j + 1 : close]
        i = close + 1
        if not prelude:
            continue
        if prelude.startswith("@"):
            match = _PREFERS_SCHEME_RE.fullmatch(prelude)
            if match:
                yield from _iter_style_rules(body, match.group(1))
            continue
        yield media_cond, prelude, body


def _selector_specificity(selector: str, theme: str):
    """只匹配会定义主题 token 的两种顶层选择器；返回特异性元组或 None。"""
    if selector == ":root":
        return (0, 1, 0)
    match = re.fullmatch(r'html\[data-ui-theme="(light|dark|system)"\]', selector)
    if match and match.group(1) == theme:
        return (0, 1, 1)
    return None


def _resolve_tokens(html: str, theme: str, scheme, tokens) -> dict:
    """按 CSS 层叠解析 4 种主题态下这些 token 的最终值。"""
    styles = re.findall(r"<style[^>]*>(.*?)</style>", html, flags=re.S | re.I)
    css = _strip_comments("\n".join(styles))
    # token -> ((特异性, 源码顺序), 值)
    winners = {}
    order = 0
    for media_cond, prelude, body in _iter_style_rules(css):
        if media_cond is not None and (theme != "system" or scheme != media_cond):
            continue
        best_spec = None
        for selector in prelude.split(","):
            spec = _selector_specificity(selector.strip(), theme)
            if spec is not None and (best_spec is None or spec > best_spec):
                best_spec = spec
        if best_spec is None:
            continue
        for decl in body.split(";"):
            if ":" not in decl:
                continue
            name, _, value = decl.partition(":")
            name = name.strip()
            if name not in tokens:
                continue
            order += 1
            key = (best_spec, order)
            if name not in winners or key > winners[name][0]:
                winners[name] = (key, value.strip())
    return {token: winners[token][1] for token in tokens if token in winners}


def test_resolver_handles_cascade_and_media_queries():
    """解析器自身的灵敏度：特异性 + 源码顺序 + prefers-color-scheme 都要生效。"""
    html = """<style>
      :root{--erp-primary:#111}
      html[data-ui-theme="dark"]{--erp-primary:#222;--erp-primary:#333}
      @media (prefers-color-scheme: dark){html[data-ui-theme="system"]{--erp-primary:#444}}
    </style>"""
    assert _resolve_tokens(html, "light", None, ("--erp-primary",)) == {"--erp-primary": "#111"}
    assert _resolve_tokens(html, "dark", None, ("--erp-primary",)) == {"--erp-primary": "#333"}
    assert _resolve_tokens(html, "system", "dark", ("--erp-primary",)) == {"--erp-primary": "#444"}
    assert _resolve_tokens(html, "system", "light", ("--erp-primary",)) == {"--erp-primary": "#111"}


@pytest.mark.parametrize("state,theme,scheme", THEME_STATES)
def test_theme_tokens_match_snapshot(state, theme, scheme):
    """9 个页面 × 每种主题态：关键 token 的解析值与基线快照一致。"""
    init_db()
    save_config({"ui_theme": theme})
    client = create_app().test_client()
    for path in PAGES:
        response = client.get(path)
        assert response.status_code == 200, path
        html = response.get_data(as_text=True)
        assert f'data-ui-theme="{theme}"' in html, path
        resolved = _resolve_tokens(html, theme, scheme, TOKENS)
        assert resolved == EXPECTED[state], f"{path} ({state}): {resolved}"
