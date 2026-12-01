
import { createRoot } from "react-dom/client";
import { flushSync } from "react-dom";
import { ChronicleView, type History } from "./ChronicleView";

const data: History = JSON.parse(document.getElementById("chronicle-data")!.textContent!);
flushSync(() => createRoot(document.getElementById("chronicle-root")!).render(<ChronicleView data={data}/>));
document.getElementById("chronicle-theme")?.addEventListener("click", () => document.body.classList.toggle("dark"));

let opened: HTMLDetailsElement[] = [];
window.addEventListener("beforeprint", () => {
  opened = Array.from(document.querySelectorAll<HTMLDetailsElement>(".chronicle-phase:not([open])"));
  opened.forEach(stage => { stage.open = true; });
});
window.addEventListener("afterprint", () => opened.forEach(stage => { stage.open = false; }));
