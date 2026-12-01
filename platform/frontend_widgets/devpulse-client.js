(() => {
  const script = document.currentScript;
  const base = (script.dataset.apiBase || "").replace(/\/+$/, "");
  if (!base) return;

  const send = (path, data) => fetch(base + path, {
    method: "POST",
    headers: {"Content-Type": "application/json"},
    body: JSON.stringify(data),
    credentials: "omit"
  });
  const mount = () => {
    send("/api/visit", {
      path: location.pathname.slice(0, 512),
      referrer: document.referrer.slice(0, 512)
    }).catch(() => {});

    const badges = document.querySelectorAll("[data-devpulse-status]");
    if (badges.length) {
      const render = (state, label) => badges.forEach(badge => {
        badge.dataset.devpulseStatus = state;
        badge.textContent = label;
      });
      fetch(base + "/api/status", {credentials: "omit"})
        .then(response => {
          if (!response.ok) throw new Error("Status unavailable");
          return response.json();
        })
        .then(({state}) => {
          if (typeof state !== "string" || !state.trim()) throw new Error("Invalid status");
          const status = state.toLowerCase();
          render(status, status === "offline" ? "离线" : state);
        })
        .catch(() => render("unavailable", "状态暂不可用"));
    }

    document.querySelectorAll("form[data-devpulse-contact]").forEach(form => {
      if (!form.elements.namedItem("website")) {
        const trap = document.createElement("input");
        trap.type = "text";
        trap.name = "website";
        trap.hidden = true;
        trap.tabIndex = -1;
        trap.autocomplete = "off";
        form.append(trap);
      }
      const feedback = document.createElement("p");
      feedback.setAttribute("role", "status");
      form.append(feedback);
      let sending = false;
      form.addEventListener("submit", event => {
        event.preventDefault();
        if (sending) return;
        sending = true;
        feedback.textContent = "正在发送…";
        const fields = new FormData(form);
        const body = {};
        for (const name of ["name", "contact", "message", "website"]) {
          body[name] = String(fields.get(name) || "");
        }
        send("/api/contact", body).then(({status}) => {
          if (status === 200) {
            form.reset();
            feedback.textContent = "消息已发送。";
          } else if (status === 429) {
            feedback.textContent = "发送过于频繁，请稍后再试。";
          } else {
            feedback.textContent = "发送失败，请检查填写内容后重试。";
          }
        }).catch(() => {
          feedback.textContent = "网络连接失败，请稍后再试。";
        }).then(() => { sending = false; });
      });
    });
  };
  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", mount, {once: true});
  } else {
    mount();
  }
})();
