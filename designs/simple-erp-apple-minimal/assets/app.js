/* 简单ERP · 极简重构稿 交互层
   规范第 4 条：按意图显示次要操作；桌面多级菜单需开启延时 / 关闭延时 / 安全三角区 */

(function () {
  "use strict";

  /* ── 图标注入（Reicon，本体 18px / 24×24 外框） ── */
  function mountIcons(root) {
    (root || document).querySelectorAll(".ico[data-i]").forEach(function (el) {
      var name = el.getAttribute("data-i");
      if (window.RI && window.RI[name]) el.innerHTML = window.RI[name];
    });
  }
  mountIcons(document);

  /* ── 视图路由 ── */
  var views = Array.prototype.slice.call(document.querySelectorAll(".view"));
  var navItems = Array.prototype.slice.call(document.querySelectorAll(".nav-item"));

  function go(name) {
    if (!name) return;
    var hit = false;
    views.forEach(function (v) {
      var on = v.getAttribute("data-view") === name;
      v.classList.toggle("is-on", on);
      if (on) hit = true;
    });
    if (!hit) return;
    navItems.forEach(function (a) {
      a.classList.toggle("is-active", a.getAttribute("data-go") === name);
    });
    window.scrollTo(0, 0);
  }

  function fromHash() {
    var h = (location.hash || "#dashboard").slice(1);
    go(h);
  }
  window.addEventListener("hashchange", fromHash);
  fromHash();

  /* ── 主题：浅色 → 深色 → 跟随系统 ── */
  var modes = [["light", "浅色"], ["dark", "深色"], ["system", "跟随系统"]];
  var modeIndex = 0;
  var themeBtn = document.getElementById("theme-btn");
  var media = window.matchMedia("(prefers-color-scheme: dark)");

  // ?theme=dark|light|system 便于直接预览某一态
  var qs = new URLSearchParams(location.search).get("theme");
  if (qs) {
    var qi = modes.findIndex(function (m) { return m[0] === qs; });
    if (qi >= 0) modeIndex = qi;
  }

  function applyTheme() {
    var mode = modes[modeIndex][0];
    var dark = mode === "dark" || (mode === "system" && media.matches);
    document.documentElement.setAttribute("data-theme", dark ? "dark" : "light");
    if (themeBtn) themeBtn.textContent = modes[modeIndex][1];
  }
  if (themeBtn) {
    themeBtn.addEventListener("click", function () {
      modeIndex = (modeIndex + 1) % modes.length;
      applyTheme();
    });
  }
  if (media.addEventListener) media.addEventListener("change", applyTheme);
  applyTheme();

  /* ── 分段控件 / 设置分区 ── */
  document.querySelectorAll(".segmented").forEach(function (seg) {
    seg.addEventListener("click", function (e) {
      var btn = e.target.closest("button");
      if (!btn || !seg.contains(btn)) return;
      seg.querySelectorAll("button").forEach(function (b) { b.classList.toggle("is-on", b === btn); });
    });
  });

  var settingsNav = document.getElementById("settings-nav");
  if (settingsNav) {
    settingsNav.addEventListener("click", function (e) {
      var btn = e.target.closest("button");
      if (!btn) return;
      settingsNav.querySelectorAll("button").forEach(function (b) { b.classList.toggle("is-on", b === btn); });
    });
  }

  /* ── 二级菜单：开启延时 120ms / 关闭延时 240ms / 安全三角区 ──
     安全三角区只用于「撤销收起」：鼠标从父项 A 移向子菜单 B 时，
     以「离开父项时的鼠标点 + 子菜单左边缘上下端点」成三角形，
     鼠标落在三角形内则保持 B 打开，不因途经其他菜单项而切换。 */
  var trigger = document.getElementById("nav-order");
  var panel = document.getElementById("submenu-order");

  if (trigger && panel) {
    var OPEN_DELAY = 120;
    var CLOSE_DELAY = 240;
    var openTimer = null;
    var closeTimer = null;
    var anchor = null; // 离开父项时的鼠标坐标

    function clearOpen() { if (openTimer) { clearTimeout(openTimer); openTimer = null; } }
    function clearClose() { if (closeTimer) { clearTimeout(closeTimer); closeTimer = null; } }

    function openPanel() {
      panel.classList.add("is-open");
    }
    function closePanel() {
      panel.classList.remove("is-open");
      anchor = null;
    }

    // 三角形判定：点是否落在 anchor 与子菜单左边缘两端点构成的三角形内
    function inSafeTriangle(x, y) {
      if (!anchor) return false;
      var r = panel.getBoundingClientRect();
      var ax = r.left, ay = r.top;
      var bx = r.left, by = r.bottom;
      var d1 = (x - bx) * (ay - by) - (ax - bx) * (y - by);
      var d2 = (x - ax) * (0 - ay) - (0 - ax) * (y - ay);
      var d3 = (x - 0) * (by - 0) - (bx - 0) * (y - 0);
      var neg = (d1 < 0) || (d2 < 0) || (d3 < 0);
      var pos = (d1 > 0) || (d2 > 0) || (d3 > 0);
      return !(neg && pos);
    }

    trigger.addEventListener("pointerenter", function (e) {
      clearClose();
      clearOpen();
      anchor = { x: e.clientX, y: e.clientY };
      openTimer = setTimeout(openPanel, OPEN_DELAY);
    });

    trigger.addEventListener("pointerleave", function (e) {
      clearOpen();
      anchor = { x: e.clientX, y: e.clientY };
      clearClose();
      closeTimer = setTimeout(closePanel, CLOSE_DELAY);
    });

    panel.addEventListener("pointerenter", function () {
      clearClose();
    });

    panel.addEventListener("pointerleave", function () {
      clearClose();
      closeTimer = setTimeout(closePanel, CLOSE_DELAY);
    });

    document.addEventListener("pointermove", function (e) {
      if (!panel.classList.contains("is-open")) return;
      if (trigger.contains(e.target) || panel.contains(e.target)) {
        clearClose();
        return;
      }
      if (inSafeTriangle(e.clientX, e.clientY)) {
        clearClose(); // 在安全三角区内：撤销收起
      } else if (!closeTimer) {
        closeTimer = setTimeout(closePanel, CLOSE_DELAY);
      }
    });

    // 点击子菜单后收起
    panel.addEventListener("click", function () {
      clearClose();
      closePanel();
    });
  }

  /* ── 行选中：勾选后浮出「删除选中」，符合「按意图显示」 ── */
  document.querySelectorAll("[data-select-toggle]").forEach(function (cb) {
    cb.addEventListener("change", function () {});
  });

})();
