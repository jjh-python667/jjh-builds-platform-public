"use strict";

async function readProbe() {
  const storageEl = document.querySelector("#storage-val");
  const cookieEl = document.querySelector("#cookie-val");
  storageEl.textContent = localStorage.getItem("jjh_ab_probe") || "empty";
  try {
    const res = await fetch("/v24/probe-cookie", {cache: "no-store"});
    const data = await res.json();
    cookieEl.textContent = (data && data.probe_cookie) || "empty";
  } catch (_e) {
    cookieEl.textContent = "error";
  }
}

async function writeProbe(val) {
  const cleaned = String(val || "").trim();
  if (!cleaned) return;
  localStorage.setItem("jjh_ab_probe", cleaned);
  await fetch("/v24/probe-cookie?set=" + encodeURIComponent(cleaned), {cache: "no-store"});
  await readProbe();
}

document.querySelector("#probe-write").addEventListener("click", () => {
  writeProbe(document.querySelector("#probe-val").value);
});
document.querySelector("#probe-refresh").addEventListener("click", readProbe);

readProbe();
