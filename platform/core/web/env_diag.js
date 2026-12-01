"use strict";

/* Read-only localhost browser environment diagnostics page.
 * Strictly reads real runtime values (browser version, UI language, timezone,
 * live viewport, geolocation permission state, HTTP request headers) without
 * spoofing or mutating user profiles.
 */

const LANG_COOKIE = "jjh_ui_lang";

const ENV_I18N = {
  "zh-CN": {
    eyebrow: "JJH BROWSER · 本机回环真实环境诊断",
    title: "浏览器真实运行环境诊断 (localhost)",
    back: "返回控制台",
    refresh: "刷新检测",
    toggle: "简体中文 / English",
    honest: "环境诊断仅读取当前浏览器窗口的实际运行参数（不做任何伪装或篡改）。如需进行站点兼容性测试，可使用 F12 开发者工具的视口模拟，本页只如实读取实际状态与变化。",
    mBrowser: "当前浏览器",
    mLang: "界面语言",
    mTz: "当前时区",
    mViewport: "实际视口",
    mGeo: "定位权限状态",
    secRuntime: "1. 浏览器内核、版本与请求头真实值",
    secLocale: "2. 语言、地区与时区真实值",
    secViewport: "3. 视口、屏幕分辨率与开发者工具说明",
    secPerms: "4. 权限 API 只读探测 (Permissions API)",
    colItem: "诊断项",
    colSource: "采集来源",
    colVal: "实际读取值",
    geoHint: "仅调用 permissions.query 只读读取，绝不主动弹窗或伪造定位结果。",
    devtoolsNote: "提示：启用浏览器 F12 开发者工具设备视口模拟后，resize 事件会自动刷新上述视口宽高与像素比，用于核实站点兼容性响应。",
    notSupported: "当前环境不支持",
  },
  "en": {
    eyebrow: "JJH BROWSER · LOCALHOST ENVIRONMENT DIAGNOSTICS",
    title: "Browser Environment Diagnostics (localhost)",
    back: "Back to Control Center",
    refresh: "Refresh Diagnostics",
    toggle: "English / 简体中文",
    honest: "Diagnostics strictly read actual runtime environment values with zero spoofing. For site compatibility testing you can enable F12 DevTools viewport emulation; this page only reads live reported values.",
    mBrowser: "Browser Version",
    mLang: "UI Language",
    mTz: "Timezone",
    mViewport: "Live Viewport",
    mGeo: "Geolocation Permission",
    secRuntime: "1. Browser Engine, Version & Real HTTP Headers",
    secLocale: "2. Language, Locale & Timezone (Actual Values)",
    secViewport: "3. Viewport, Screen Metrics & DevTools Note",
    secPerms: "4. Permissions API Read-Only Status",
    colItem: "Field",
    colSource: "Source",
    colVal: "Actual Read Value",
    geoHint: "Read-only permissions.query check; never triggers fake prompts or overrides geolocation.",
    devtoolsNote: "Tip: When testing responsive compatibility with browser DevTools device/viewport emulation, window resize updates these live viewport metrics automatically.",
    notSupported: "Unsupported in this runtime",
  },
};

function readCookieLang() {
  try {
    const q = new URLSearchParams(window.location.search).get("lang");
    if (q === "en" || q === "zh-CN") return q;
  } catch (_e) { /* ignore */ }
  const parts = String(document.cookie || "").split(";");
  for (const part of parts) {
    const [k, v] = part.trim().split("=");
    if (k === LANG_COOKIE && (v === "en" || v === "zh-CN")) return v;
  }
  return "zh-CN";
}

let lang = readCookieLang();

function tr(key) {
  return (ENV_I18N[lang] && ENV_I18N[lang][key]) || ENV_I18N["zh-CN"][key] || key;
}

function el(tag, text, cls) {
  const n = document.createElement(tag);
  if (text !== undefined && text !== null) n.textContent = String(text);
  if (cls) n.className = cls;
  return n;
}

function formatUtcOffset(offsetMinutesWest) {
  const mins = -Number(offsetMinutesWest || 0);
  const sign = mins >= 0 ? "+" : "-";
  const abs = Math.abs(mins);
  const hh = String(Math.floor(abs / 60)).padStart(2, "0");
  const mm = String(abs % 60).padStart(2, "0");
  return "UTC" + sign + hh + ":" + mm;
}

async function detectBrowserVersion() {
  let summary = navigator.userAgent;
  let fullBrands = [];
  let platformInfo = navigator.platform || "";
  if (navigator.userAgentData) {
    try {
      const hi = await navigator.userAgentData.getHighEntropyValues(["fullVersionList", "platform", "platformVersion", "architecture"]);
      fullBrands = hi.fullVersionList || navigator.userAgentData.brands || [];
      const edgeBrand = fullBrands.find(b => /edge/i.test(b.brand)) || fullBrands.find(b => !/not/i.test(b.brand));
      if (edgeBrand) summary = edgeBrand.brand + " " + edgeBrand.version;
      platformInfo = [hi.platform, hi.platformVersion, hi.architecture].filter(Boolean).join(" ") || platformInfo;
    } catch (_e) {
      const brands = navigator.userAgentData.brands || [];
      const edgeBrand = brands.find(b => /edge/i.test(b.brand)) || brands[0];
      if (edgeBrand) summary = edgeBrand.brand + " " + edgeBrand.version;
    }
  } else {
    const m = summary.match(/(Edg|Chrome|Firefox)\/([0-9.]+)/);
    if (m) summary = m[1].replace("Edg", "Microsoft Edge") + " " + m[2];
  }
  return {summary, fullBrands, platformInfo};
}

async function queryPermState(name) {
  if (!navigator.permissions || typeof navigator.permissions.query !== "function") {
    return tr("notSupported");
  }
  try {
    const status = await navigator.permissions.query({name});
    return status.state;
  } catch (err) {
    return "error: " + (err && err.message ? err.message : name);
  }
}

function buildTable(headers, rows) {
  const tbl = el("table");
  const thead = el("thead");
  const hr = el("tr");
  for (const h of headers) hr.append(el("th", h));
  thead.append(hr);
  tbl.append(thead);
  const tbody = el("tbody");
  for (const r of rows) {
    const trNode = el("tr");
    for (const c of r) {
      const td = el("td");
      if (c && typeof c === "object" && c.nodeType) td.append(c);
      else td.textContent = c === undefined || c === null ? "—" : String(c);
      trNode.append(td);
    }
    tbody.append(trNode);
  }
  tbl.append(tbody);
  return tbl;
}

function makePanel(title, children) {
  const p = el("article", null, "panel");
  p.style.marginBottom = "16px";
  p.append(el("h2", title));
  for (const ch of children) p.append(ch);
  return p;
}

async function renderDiagnostics() {
  document.documentElement.lang = lang;
  document.querySelector("#env-eyebrow").textContent = tr("eyebrow");
  document.querySelector("#env-title").textContent = tr("title");
  document.querySelector("#env-back").textContent = tr("back");
  document.querySelector("#env-refresh").textContent = tr("refresh");
  document.querySelector("#env-lang-toggle").textContent = tr("toggle");
  document.querySelector("#env-honest-banner").textContent = tr("honest");

  const [ver, geoState, notifState, echo] = await Promise.all([
    detectBrowserVersion(),
    queryPermState("geolocation"),
    queryPermState("notifications"),
    fetch("/v24/env-echo", {cache: "no-store"}).then(r => r.json()).catch(() => ({})),
  ]);

  const resolvedIntl = Intl.DateTimeFormat().resolvedOptions();
  const tzName = resolvedIntl.timeZone || "unknown";
  const tzOffset = formatUtcOffset(new Date().getTimezoneOffset());
  const vpText = window.innerWidth + " × " + window.innerHeight + " (dpr=" + (window.devicePixelRatio || 1) + ")";

  const metricsNode = document.querySelector("#env-metrics");
  const mkCard = (k, v, id) => {
    const c = el("div", null, "metric");
    c.append(el("span", k), el("strong", v));
    if (id) c.lastChild.id = id;
    return c;
  };
  metricsNode.replaceChildren(
    mkCard(tr("mBrowser"), ver.summary, "diag-browser-version"),
    mkCard(tr("mLang"), navigator.language || "—", "diag-ui-lang"),
    mkCard(tr("mTz"), tzName + " (" + tzOffset + ")", "diag-timezone"),
    mkCard(tr("mViewport"), vpText, "diag-viewport"),
    mkCard(tr("mGeo"), geoState, "diag-geolocation"),
  );

  const brandText = ver.fullBrands.length
    ? ver.fullBrands.map(b => b.brand + " " + b.version).join(" | ")
    : "—";

  const panelsNode = document.querySelector("#env-panels");
  panelsNode.replaceChildren(
    makePanel(tr("secRuntime"), [
      buildTable([tr("colItem"), tr("colSource"), tr("colVal")], [
        [tr("mBrowser"), "navigator.userAgentData", ver.summary],
        ["Brands / Engine Versions", "userAgentData.fullVersionList", brandText],
        ["Platform / OS", "userAgentData.platform", ver.platformInfo || "—"],
        ["navigator.userAgent", "JS DOM", el("span", navigator.userAgent, "mono")],
        ["HTTP Host", "GET /v24/env-echo", el("span", echo.host || window.location.host, "mono")],
        ["HTTP User-Agent Header", "GET /v24/env-echo", el("span", echo.user_agent || "—", "mono")],
      ]),
    ]),
    makePanel(tr("secLocale"), [
      buildTable([tr("colItem"), tr("colSource"), tr("colVal")], [
        ["navigator.language", "JS DOM", navigator.language || "—"],
        ["navigator.languages", "JS DOM", (navigator.languages || []).join(", ") || "—"],
        ["HTTP Accept-Language Header", "GET /v24/env-echo", echo.accept_language || "—"],
        ["Intl.resolvedOptions().locale", "Intl API", resolvedIntl.locale || "—"],
        ["Intl.resolvedOptions().timeZone", "Intl API", tzName],
        ["UTC Offset", "Date.getTimezoneOffset()", tzOffset],
        ["Local ISO Wall Clock", "Date", new Date().toString()],
      ]),
    ]),
    makePanel(tr("secViewport"), [
      el("p", tr("devtoolsNote"), "note"),
      buildTable([tr("colItem"), tr("colSource"), tr("colVal")], [
        ["window.innerWidth × innerHeight", "JS Viewport", window.innerWidth + " × " + window.innerHeight],
        ["documentElement.clientWidth × clientHeight", "CSS Layout Viewport", document.documentElement.clientWidth + " × " + document.documentElement.clientHeight],
        ["window.outerWidth × outerHeight", "Window Frame", window.outerWidth + " × " + window.outerHeight],
        ["window.devicePixelRatio", "Display Scale", String(window.devicePixelRatio || 1)],
        ["screen.width × screen.height", "Monitor Screen", window.screen.width + " × " + window.screen.height],
        ["screen.availWidth × availHeight", "Usable Work Area", window.screen.availWidth + " × " + window.screen.availHeight],
      ]),
    ]),
    makePanel(tr("secPerms"), [
      el("p", tr("geoHint"), "note"),
      buildTable([tr("colItem"), tr("colSource"), tr("colVal")], [
        ["geolocation", "navigator.permissions.query", el("span", geoState, "badge pending")],
        ["notifications", "navigator.permissions.query", el("span", notifState, "badge")],
        ["cookieEnabled", "navigator.cookieEnabled", String(Boolean(navigator.cookieEnabled))],
        ["window.isSecureContext", "Security Context (localhost)", String(Boolean(window.isSecureContext))],
      ]),
    ]),
  );
}

document.querySelector("#env-refresh").addEventListener("click", renderDiagnostics);
document.querySelector("#env-lang-toggle").addEventListener("click", () => {
  lang = lang === "zh-CN" ? "en" : "zh-CN";
  document.cookie = LANG_COOKIE + "=" + lang + "; max-age=2592000; SameSite=Lax; Path=/";
  renderDiagnostics();
});
window.addEventListener("resize", () => {
  const vpNode = document.querySelector("#diag-viewport");
  if (vpNode) {
    vpNode.textContent = window.innerWidth + " × " + window.innerHeight + " (dpr=" + (window.devicePixelRatio || 1) + ")";
  }
});

renderDiagnostics();
