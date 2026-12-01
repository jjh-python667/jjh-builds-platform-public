import { createRoot } from "react-dom/client";
import { StrictMode } from "react";
import { installRecorder } from "./telemetry/breadcrumbs";

async function mount() {
  const query = new URLSearchParams(location.search);
  installRecorder();
  const { App } = await import("./layout/App");
  const court = (import.meta.env.DEV || import.meta.env.MODE === "court") && query.has("court");
  const legacyIntegration = import.meta.env.MODE === "integration" && !query.has("workbench");
  document.title = "圭表 · GNOMON / APEX CAL.01";
  createRoot(document.getElementById("root")!).render(
    <StrictMode><App court={court} legacyIntegration={legacyIntegration} /></StrictMode>,
  );
}

void mount();
