import {useCallback,useEffect,useRef,useState} from "react";
import {apiWithToken,consumeChatStream} from "../api";
import {operatorToken} from "./breadcrumbs";
import {Strip} from "./strip";
import type {Point,Range} from "./strip";
import "./diagnostics.css";

type Row=Point & {component?:string;message:string;level:string;trace_id?:string;span_id?:string;duration_ms?:number};
type Page={items:Row[];total:number;mode?:string};
type Box={id:string;start:number;end:number;items:Row[];trigger:Row};
type Service={commits:number;days:number;inferences:number;tokens:number;conflicts:number;healthy_seconds:number;dropped:number};
const base="/api/studio/logs/";
const clock=(ts:number)=>new Date(ts).toLocaleTimeString("zh-CN",{hour12:false});
const report=(err:unknown)=>err instanceof Error?err.message:"请求未完成";
const html = (value: unknown) => String(value ?? "").replace(/[&<>"']/g, char =>
  ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" })[char]!);

export function Diagnostics({embedded=false,token:sharedToken}:{embedded?:boolean;token?:string}={}){
  const [localToken,signIn]=useState(operatorToken),[dark,theme]=useState(()=>localStorage.getItem("chronicle-material")==="dark");
  const token=sharedToken || localToken;
  const [filter,setFilter]=useState(""),[draft,setDraft]=useState(""),[semantic,ai]=useState(false);
  const [access,grant]=useState<"workspace/"|""|null>(null);
  const allowed = Boolean(token) && access !== null;
  const call = useCallback(<T,>(path:string,body?:unknown) =>
    apiWithToken(token)<T>(base+(access ?? "")+path,body===undefined?{}:{method:"POST",body}),[token,access]);
  useEffect(()=>{
    grant(null);
    if(!token)return;
    const abort=new AbortController();
    apiWithToken(token)<{allowed:boolean}>(base+"access",{signal:abort.signal}).then(r=>{
      if(!abort.signal.aborted)grant(r.allowed?"":"workspace/");
    }).catch(e=>{if(!abort.signal.aborted)say(report(e));});
    return()=>abort.abort();
  },[token]);
  const [range,setRange]=useState<Range|null>(null),[domain,setDomain]=useState<Range>(()=>[Date.now()-3600000,Date.now()]);
  const [strip,setStrip]=useState<{bins:Point[];gpu:Point[]}>({bins:[],gpu:[]});
  const [page,setPage]=useState<Page>({items:[],total:0}),[offset,setOffset]=useState(0),[loaded,setLoaded]=useState(0);
  const [status,say]=useState(""),[chain,seal]=useState(""),[boxes,setBoxes]=useState<string[]>([]),[record,setRecord]=useState<Service>();
  const [box,setBox]=useState<Box>(),[trace,setTrace]=useState<Row>(),[chronicle,showChronicle]=useState(false);
  const [second,seek]=useState(60),[note,write]=useState(""),[busy,work]=useState(false),[mode,setMode]=useState("qwen2.5-coder:7b");
  const [spans,setSpans]=useState<Row[]>([]),[commits,setCommits]=useState<string[][]>([]);
  useEffect(()=>{let live=true;setSpans([]);
    if(trace?.trace_id)call<{trace:Row[]}>("trace?id="+trace.trace_id).then(r=>{if(live)setSpans(r.trace);}).catch(e=>say(report(e)));
    return()=>{live=false;};},[trace,call]);
  useEffect(()=>{if(chronicle&&allowed)call<{commits:string[][]}>("chronicle").then(r=>setCommits(r.commits)).catch(e=>say(report(e)));},[allowed,chronicle,call]);
  const exportTrace=()=>{
    const id=box?.id||trace?.trace_id;
    const data=box?.items ?? spans;
    const rows=data.map(row=>`<tr><td>${html(new Date(row.ts).toISOString())}</td><td>${html(row.level)}</td><td>${html(row.component)}</td><td>${html(row.span_id)}</td><td>${html(row.message)}</td></tr>`).join("");
    const documentText=`<!doctype html><html lang="zh-CN"><meta charset="utf-8"><meta http-equiv="Content-Security-Policy" content="default-src 'none'; style-src 'unsafe-inline'"><title>GNOMON 审计卷宗</title><style>body{margin:32px;color:#17171a;font:14px "Segoe UI",sans-serif}table{width:100%;border-collapse:collapse}td,th{padding:7px;text-align:left;border-bottom:1px solid #999;overflow-wrap:anywhere}@media print{body{margin:0}tr{break-inside:avoid}}</style><h1>黑匣子审计卷宗</h1><p>${html(id)}</p><table><thead><tr><th>时间</th><th>级别</th><th>组件</th><th>Span</th><th>事件</th></tr></thead><tbody>${rows}</tbody></table></html>`;
    const url=URL.createObjectURL(new Blob([documentText],{type:"text/html;charset=utf-8"}));
    const a=document.createElement("a");a.href=url;a.download="GNOMON-"+id+".html";a.click();
    setTimeout(()=>URL.revokeObjectURL(url),1000);
  };
  const view=useRef<HTMLDivElement>(null),abort=useRef<AbortController|null>(null);
  const drawer=useRef<HTMLDialogElement>(null);
  const opened=Boolean(box||trace||chronicle);
  const close=()=>{abort.current?.abort();setBox(undefined);setTrace(undefined);showChronicle(false);write("");};
  useEffect(()=>{if(opened&&!drawer.current?.open)drawer.current?.showModal();else if(!opened)drawer.current?.close();},[opened]);
  useEffect(()=>{if(!allowed)return;let live=true;let timer=0;
    async function refresh(){
      const end=Date.now(),start=end-3600000;
      try{const [s,b,r]=await Promise.all([call<typeof strip>("strip?start="+start+"&end="+end),
        call<{items:string[]}>("incidents"),call<Service>("record")]);
        if(live){setStrip(s);setDomain([start,end]);setBoxes(b.items);setRecord(r);}}
      catch(e){if(live)say(report(e));}
      finally{if(live)timer=window.setTimeout(refresh,5000);}
    }
    void refresh();return()=>{live=false;clearTimeout(timer);};
  },[allowed,call]);
  useEffect(()=>{if(!allowed)return;let live=true;
    const q=new URLSearchParams({q:filter,offset:String(offset)});
    if(range){q.set("start",String(range[0]));q.set("end",String(range[1]));}
    const request=semantic&&filter?call<Page>("semantic",{q:filter,start:range?.[0],end:range?.[1]}):call<Page>("search?"+q);
    request.then(p=>{if(live){setPage(p);setLoaded(semantic&&filter?0:offset);say(p.mode||"");}}).catch(e=>{if(live)say(report(e));});
    return()=>{live=false;};
  },[allowed,range,filter,semantic,offset,call]);
  const resetScroll=()=>{if(view.current)view.current.scrollTop=0;setOffset(0);};
  const select=(r:Range|null)=>{resetScroll();setRange(r);};
  async function verify(){
    try{const r=await call<{status:string;blocks:number;block?:number;pending:number}>("verify-chain");
      seal(r.status==="VALID"?"链条完整 · "+r.blocks+" 块 · 待封 "+r.pending:"损坏区块 "+r.block);}
    catch(e){say(report(e));}
  }
  async function openBox(id:string){
    try{setBox(await call<Box>("incident?id="+id));seek(60);write("");}catch(e){say(report(e));}
  }
  async function generate(){
    const ctl=new AbortController();abort.current=ctl;work(true);write("");
    try{const response=await fetch(base+(access ?? "")+(chronicle?"note":"analyze"),{method:"POST",redirect:"error",
      headers:{Authorization:"Bearer "+token,"Content-Type":"application/json"},
      signal:ctl.signal,body:JSON.stringify({trace:trace?.trace_id,incident:box?.id,model:mode})});
      if(!response.ok)throw new Error("诊断请求失败 "+response.status);
      await consumeChatStream(response,e=>{if(e.type==="delta")write(text=>text+e.text);});
    }catch(e){if(!ctl.signal.aborted)say(report(e));}finally{work(false);}
  }
  const rows=(data:Row[])=>data.map((r,i)=><div className="logrow" key={r.span_id || [r.ts,r.component,i].join("-")} data-ts={r.ts}>
    <time>{clock(r.ts)}</time><span className={r.level==="ERROR"?"error":""}>{r.level}</span>
    <span>{r.component}</span><button title={r.message} disabled={!r.trace_id} onClick={()=>{setTrace(r);write("");}}>{r.message||r.trace_id||"采样"}</button></div>);
  return <main className={"diag "+(embedded?"diag-embedded":dark?"obsidian":"")}>
    <header><div><h1>黑匣子日志</h1></div>
      <nav>{!embedded && <><a href="/">工作台</a><button onClick={()=>{theme(!dark);localStorage.setItem("chronicle-material",dark?"light":"dark");}}>切换材质</button>
      <button onClick={()=>{showChronicle(true);write("");}}>我的来时路</button></>}<button onClick={verify} disabled={!allowed}>验真 / Verify</button></nav></header>
    {!token?<form onSubmit={async e=>{e.preventDefault();const t=String(new FormData(e.currentTarget).get("token"));
      try{await apiWithToken(t)("/v2/me");sessionStorage.setItem("studio_token",t);signIn(t);}catch(err){say(report(err));}}}>
      <label>操作员凭据 <input name="token" type="password" required/></label><button>连接</button></form>:
    <><section className="service">{record&&[[record.commits,"提交版本"],[record.days,"创世至今天数"],[record.inferences,"已观测本地推理"],[record.tokens,"输出 Token 估算"],
      [record.conflicts,"已拦截冲突"],[record.healthy_seconds+" s","连续健康运行"]].map(([v,l])=><div key={l}><strong>{v}</strong><small>{l}</small></div>)}</section>
    <form onSubmit={e=>{e.preventDefault();resetScroll();setFilter(draft.trim());}}>
      <input aria-label="检索日志" placeholder="检索日志或 Trace ID" value={draft} onChange={e=>setDraft(e.target.value)}/>
      <button>检索</button><button type="button" aria-pressed={semantic} onClick={()=>{resetScroll();ai(!semantic);}}>AI 语义</button>
      <button type="button" disabled={!range} onClick={()=>select(null)}>重置时间窗</button></form>
    <Strip {...strip} range={domain} onRange={select}/>
    <div className="legend"><span>请求 / min　 P95 · ms　<span className="error">异常</span>　 GPU · 85°C　 VRAM · %</span>
      <time>{(range||domain).map(clock).join(" — ")}</time></div>
    <div className="logrow labels"><span>本地时间</span><span>级别</span><span>组件</span><span>事件 · {page.total.toLocaleString()} 行</span></div>
    <div className="logview" ref={view} onScroll={e=>{if(semantic&&filter)return;const first=Math.floor(e.currentTarget.scrollTop/32);
      setOffset(Math.max(0,Math.floor(first/50)*50-10));}}>
      <div style={{height:page.total*32,position:"relative"}}><div key={loaded} style={{position:"absolute",top:loaded*32,width:"100%"}}>{rows(page.items)}</div></div></div>
    <footer><strong>事故黑匣子</strong>{boxes.slice(0,6).map(id=><button key={id} onClick={()=>void openBox(id)}>回放 · {id.slice(0,8)}</button>)}
      {!boxes.length&&<span>暂无冻结快照</span>}</footer></>}
    <output aria-live="polite" className={chain.includes("损坏")?"error":""}>{[status,chain].filter(Boolean).join("　")}</output>
    <dialog ref={drawer} onCancel={close}><header><h2>{chronicle?"编年史":box?"事故前 60 秒":"Trace 归因"}</h2><button onClick={close}>关闭</button></header>
      {box&&<><p>{box.trigger.message} · {box.id}</p><label>回放 {second-60} s <input type="range" min="0" max="60" value={second} onChange={e=>seek(+e.target.value)}/></label>
        <div className="replay">{rows(box.items.filter(r=>r.ts<=box.start+second*1000))}</div></>}
      {trace&&<p>{trace.component} · {trace.span_id} · {clock(trace.ts)} · {trace.duration_ms?.toFixed(1)} ms</p>}
      {trace&&<ol>{spans.map(s=><li key={s.span_id}><code>{s.span_id}</code>　{s.component}　
        <meter min="0" max={Math.max(1,...spans.map(r=>r.duration_ms||0))} value={s.duration_ms||0}/>
       　{s.duration_ms?.toFixed(1)} ms</li>)}</ol>}
      {(trace||box)&&<button onClick={exportTrace}>导出脱敏卷宗</button>}
      {chronicle&&<details><summary>版本编年 · {commits.length} 次提交</summary>
        <ol>{commits.map(([id,date,subject])=><li key={id}><code>{id}</code>　{date}　{subject}</li>)}</ol></details>}
      <select aria-label="本机模型" value={mode} onChange={e=>setMode(e.target.value)}><option>qwen2.5-coder:7b</option><option>deepseek-r1:8b</option></select>
      <button disabled={busy||!token} onClick={generate}>{chronicle?"生成本阶段进化手记":"AI 根因分析"}</button>
      <pre aria-live="polite">{note}</pre>{note&&!busy&&<button onClick={()=>void navigator.clipboard.writeText(note).catch(e=>say(report(e)))}>复制全文</button>}
      {chronicle&&note&&!busy&&<button onClick={()=>call("collect",{note}).then(()=>say("已收藏至 CHRONICLE.md")).catch(e=>say(report(e)))}>追加收藏</button>}</dialog>
  </main>;
}

