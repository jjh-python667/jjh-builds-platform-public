type Crumb = {ts:number; message:string};
const ring: Crumb[] = [];
let pending: Crumb[] = [];
let timer = 0;
export function operatorToken() {
  return sessionStorage.getItem("studio_token") || sessionStorage.getItem("jjh_operator_token") ||
    localStorage.getItem("studio_token") || localStorage.getItem("jjh_operator_token") || "";
}
function add(message:string) {
  const ts = Date.now();
  while (ring.length && (ts-ring[0].ts>60000 || ring.length>=2048)) ring.shift();
  const crumb = {ts,message};
  ring.push(crumb);
  if (!operatorToken()) return;
  pending.push(crumb);
  if (!timer) timer = window.setTimeout(flush, 100);
}
function flush() {
  timer = 0;
  const items = pending.splice(0,256);
  if (pending.length) timer = window.setTimeout(flush,100);
  if (items.length && operatorToken()) void fetch("/api/studio/logs/breadcrumbs", {
    method:"POST", headers:{"Content-Type":"application/json",Authorization:"Bearer "+operatorToken()},
    body:JSON.stringify({items}),redirect:"error",credentials:"omit"
  }).catch(()=>{});
}
export function installRecorder() {
  add("route.change");
  window.addEventListener("popstate",()=>add("route.change"));
  window.addEventListener("hashchange",()=>add("route.change"));
  window.addEventListener("submit",()=>add("form.submit"),true);
  window.addEventListener("click",e=>{
    if (!(e.target instanceof Element)) return;
    const t = e.target.closest("button,a,input,select");
    if (t) add(t.tagName==="A"?"click.link":t.tagName==="BUTTON"?"click.button":"click.control");
  },true);
  window.addEventListener("keydown",e=>{
    if (e.ctrlKey || e.metaKey || e.key==="Escape") add("key.shortcut");
  });
  window.addEventListener("error",()=>add("window.error"));
  window.addEventListener("unhandledrejection",()=>add("promise.error"));
}

