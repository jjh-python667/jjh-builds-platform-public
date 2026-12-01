if (new URLSearchParams(location.search).get("from") === "portfolio") {
  const root = document.documentElement;
  root.dataset.site = "portfolio";
  const system = matchMedia("(prefers-color-scheme: dark)");
  function applyTheme() {
    let saved;
    try { saved = localStorage.getItem("jjh-theme"); } catch {}
    root.dataset.theme = ["light", "dark"].includes(saved) ? saved : system.matches ? "dark" : "light";
  }
  applyTheme();
  system.addEventListener("change", applyTheme);
  window.addEventListener("pageshow", applyTheme);
  window.addEventListener("storage", applyTheme);
  document.addEventListener("DOMContentLoaded", () => {
    for (const link of document.querySelectorAll("[data-doc]")) link.search = "?from=portfolio";
  });
}
