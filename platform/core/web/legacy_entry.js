/* Only navigate to an existing module after the legacy login exposes its controls. */
(() => {
  const preset = new URLSearchParams(location.search).get("view");
  const modules = new Set(["local-vms", "browser", "dual-track", "quota", "tasks", "health", "config", "dispatch", "ai-eco", "locks", "cage"]);
  const session = document.getElementById("session-actions");
  if (!modules.has(preset) || !session) return;

  const observer = new MutationObserver(() => {
    if (session.hidden) return;
    observer.disconnect();
    const button = Array.from(document.querySelectorAll("nav button[data-module]"))
      .find(item => item.dataset.module === preset);
    if (button && !button.hidden && !button.disabled) button.click();
  });
  observer.observe(session, { attributes: true, attributeFilter: ["hidden"] });
})();
