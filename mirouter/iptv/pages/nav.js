/* 路由控制台公共顶栏
 *
 * 各页只加一行 <script src="/manage/nav.js" defer></script>，
 * 由本文件注入顶部导航（页面切换）与右上角的 亮 / 暗 / 跟随系统 主题开关。
 *
 * 主题以 html[data-theme] 承载：页面自身只写了深色 :root 与
 * prefers-color-scheme 的浅色覆盖，这里用属性选择器（特异性更高）统一改写，
 * 因此不改各页源码也能强制明暗。选择存 localStorage 的 mg-theme。
 */
(function () {
  "use strict";

  var KEY = "mg-theme";

  /* rtp2httpd 自带页面在 5140，不属于 /manage/，单独拼绝对地址；
     第三位为 1 表示外链，点击另开窗口，避免顶栏在外部页面里消失。 */
  var R2H = location.protocol + "//" + (location.hostname || "10.0.0.1") + ":5140";

  /* 顺序按功能分组：概览 → 电视 → 信息 → 系统 */
  var TABS = [
    ["/manage/", "首页"],
    ["/manage/status/", "状态"],
    ["/manage/channel/", "频道"],
    [R2H + "/player", "播放", 1],
    [R2H + "/status", "转发", 1],
    ["/manage/weather/", "天气"],
    ["/manage/news/", "新闻"],
    ["/manage/quake/", "地震"],
    ["/manage/market/", "行情"],
    ["/manage/ntp/", "校时"]
  ];

  var CSS =
    /* 主题色板：两套页面（--accent 系与 --acc 系）的变量一起覆盖 */
    'html[data-theme="dark"]{' +
    "--bg:#0f1216;--bg2:#161b22;--bg3:#1c232c;--line:#283141;" +
    "--fg:#e6edf3;--fg2:#8b98a9;" +
    "--ok:#3fb950;--err:#f85149;--bad:#ef4444;--warn:#f59e0b;" +
    "--acc:#ff6a00;--accent:#3b82f6;--accent2:#2563eb;" +
    "--warm:#ffb454;--cold:#58a6ff;color-scheme:dark}" +
    'html[data-theme="light"]{' +
    "--bg:#f2f5f9;--bg2:#ffffff;--bg3:#e9eef4;--line:#d8dee4;" +
    "--fg:#1f2328;--fg2:#59636e;" +
    "--ok:#2da44e;--err:#cf222e;--bad:#d1242f;--warn:#bf8700;" +
    "--acc:#e2560a;--accent:#2563eb;--accent2:#1d4ed8;" +
    "--warm:#c26a00;--cold:#0b63c5;color-scheme:light}" +
    /* 首页 body 自带深色渐变底，浅色下要压平，否则字色与底色冲突 */
    'html[data-theme="light"] body{background:#f2f5f9}' +
    'html[data-theme="dark"] body{color:var(--fg)}' +

    ".mgnav{width:100%;align-self:stretch;display:flex;align-items:center;gap:10px;" +
    "padding:8px 14px;background:var(--bg2);border-bottom:1px solid var(--line);" +
    "position:sticky;top:0;z-index:60;box-sizing:border-box;" +
    "font:13px/1.4 -apple-system,BlinkMacSystemFont,'Segoe UI','PingFang SC','Microsoft YaHei',sans-serif}" +
    ".mgnav .mg-brand{display:inline-flex;align-items:center;gap:5px;flex:0 0 auto;" +
    "color:var(--fg);text-decoration:none;background:var(--bg3);border:1px solid var(--line);" +
    "border-radius:999px;padding:4px 11px;font-size:13px;font-weight:600;line-height:1.4;" +
    "letter-spacing:.3px;white-space:nowrap}" +
    ".mgnav .mg-brand:hover{border-color:var(--acc);color:var(--acc)}" +
    ".mgnav .mg-tabs{display:flex;gap:6px;overflow-x:auto;flex:1;min-width:0;" +
    "scrollbar-width:none;-ms-overflow-style:none}" +
    ".mgnav .mg-tabs::-webkit-scrollbar{display:none}" +
    ".mgnav .mg-tabs a{flex:0 0 auto;display:inline-flex;align-items:center;gap:4px;" +
    "color:var(--fg2);text-decoration:none;border:1px solid transparent;border-radius:999px;" +
    "padding:4px 11px;white-space:nowrap}" +
    ".mgnav .mg-tabs a:hover{color:var(--fg);background:var(--bg3)}" +
    ".mgnav .mg-tabs a.on{background:var(--bg3);border-color:var(--line);color:var(--fg);font-weight:600}" +
    ".mgnav .mg-th{display:flex;flex:0 0 auto;border:1px solid var(--line);border-radius:999px;" +
    "overflow:hidden;background:var(--bg3)}" +
    ".mgnav .mg-th button{appearance:none;border:0;background:transparent;color:var(--fg2);" +
    "width:30px;padding:4px 0;font:inherit;font-size:13px;line-height:1.5;text-align:center;" +
    "cursor:pointer}" +
    ".mgnav .mg-th button+button{border-left:1px solid var(--line)}" +
    ".mgnav .mg-th button:hover{color:var(--fg);background:var(--bg2)}" +
    ".mgnav .mg-th button.on{background:var(--acc);color:#fff}" +
    "@media(max-width:560px){" +
    ".mgnav{padding:7px 10px;gap:8px}" +
    ".mgnav .mg-brand span{display:none}" +
    ".mgnav .mg-tabs a{padding:4px 9px;font-size:12.5px}" +
    ".mgnav .mg-th button{width:27px;font-size:12px}" +
    "}";

  function store(v) {
    try {
      if (v) localStorage.setItem(KEY, v);
      else localStorage.removeItem(KEY);
      return localStorage.getItem(KEY) || "auto";
    } catch (e) { return v || "auto"; }
  }

  function pref() {
    var v = "auto";
    try { v = localStorage.getItem(KEY) || "auto"; } catch (e) { }
    return (v === "light" || v === "dark") ? v : "auto";
  }

  var mq = window.matchMedia ? window.matchMedia("(prefers-color-scheme: dark)") : null;

  function resolved() {
    var p = pref();
    if (p !== "auto") return p;
    return mq && !mq.matches ? "light" : "dark";
  }

  function paint(mode) {
    var html = document.documentElement;
    html.setAttribute("data-theme", mode || resolved());
    var box = document.querySelector(".mgnav .mg-th");
    if (!box) return;
    var cur = pref();
    [].forEach.call(box.querySelectorAll("button"), function (b) {
      b.className = b.getAttribute("data-m") === cur ? "on" : "";
    });
  }

  function setPref(v) {
    try { localStorage.setItem(KEY, v); } catch (e) { }
    paint();
  }

  function path() {
    var p = location.pathname;
    if (p.charAt(p.length - 1) !== "/") {
      if (/\.html?$/.test(p)) p = p.replace(/[^/]*$/, "");
      else p += "/";
    }
    return p || "/manage/";
  }

  function build() {
    var cur = path();
    var tabs = TABS.map(function (t) {
      var on = t[0] === cur ? " on" : "";
      var ext = t[2] ? ' target="_blank" rel="noopener"' : "";
      return '<a class="' + on.trim() + '" href="' + t[0] + '"' + ext + ">" + t[1] + "</a>";
    }).join("");

    var box = document.createElement("div");
    box.className = "mgnav";
    box.innerHTML =
      '<a class="mg-brand" href="/manage/"><i style="font-style:normal">🛠</i>' +
      "<span>路由控制台</span></a>" +
      '<div class="mg-tabs">' + tabs + "</div>" +
      '<div class="mg-th">' +
      '<button type="button" data-m="light" title="亮色" aria-label="亮色">☀</button>' +
      '<button type="button" data-m="dark" title="暗色" aria-label="暗色">🌙</button>' +
      '<button type="button" data-m="auto" title="跟随系统" aria-label="跟随系统">🖥</button>' +
      "</div>";

    var st = document.createElement("style");
    st.textContent = CSS;
    document.head.appendChild(st);

    document.body.insertBefore(box, document.body.firstChild);

    /* 首页 body 自带上下内边距，顶栏会缩进一截、露不出通栏。
       把上内边距归零、左右内边距用负外边距抵掉，顶栏就贴着视口边缘。 */
    var cs = window.getComputedStyle ? getComputedStyle(document.body) : null;
    if (cs) {
      var pt = parseFloat(cs.paddingTop) || 0;
      var pl = parseFloat(cs.paddingLeft) || 0;
      var pr = parseFloat(cs.paddingRight) || 0;
      if (pt > 0 || pl > 0 || pr > 0) {
        if (pt > 0) document.body.style.paddingTop = "0px";
        /* 负外边距要把 width:100% 放开，否则右边界会溢出、出现横向滚动条 */
        if (pl > 0 || pr > 0) box.style.width = "auto";
        if (pl > 0) box.style.marginLeft = -pl + "px";
        if (pr > 0) box.style.marginRight = -pr + "px";
        box.style.marginBottom = "16px";
      }
    }

    box.querySelector(".mg-th").addEventListener("click", function (e) {
      var b = e.target.closest ? e.target.closest("button") : null;
      if (!b) return;
      setPref(b.getAttribute("data-m"));
    });

    paint();
  }

  /* 跟随系统时，系统切换要立刻生效 */
  if (mq) {
    var onChange = function () { if (pref() === "auto") paint(); };
    if (mq.addEventListener) mq.addEventListener("change", onChange);
    else if (mq.addListener) mq.addListener(onChange);
  }

  /* 先落主题属性，避免首屏闪一下白/黑 */
  document.documentElement.setAttribute("data-theme", resolved());

  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", build);
  } else {
    build();
  }
})();
