import {useRef,useState} from "react";
import {lttb} from "../engines/lttb";
export type Point = {ts:number; requests?:number; errors?:number; p95?:number; temperature_c?:number; vram_pct?:number};
export type Range = [number,number];
export function Strip({bins,gpu,range,onRange}:{bins:Point[];gpu:Point[];range:Range;onRange:(r:Range)=>void}) {
  const origin=useRef<number|null>(null), [brush,setBrush]=useState<Range|null>(null);
  const dragDomain=useRef<Range|null>(null);
  const [start,end]=dragDomain.current||range;
  const x=(t:number)=>1000*(t-start)/Math.max(1,end-start);
  const max=(rows:Point[],key:keyof Point)=>rows.reduce((peak,row)=>Math.max(peak,row[key]||0),1);
  const peak = max(bins,"requests");
  const curve=(rows:Point[],key:keyof Point,base:number,scale:number)=>lttb(
    rows.filter(r=>r[key]!=null&&r.ts>=start&&r.ts<=end).map(r=>({x:r.ts,y:r[key]||0})), 160)
    .map(r=>x(r.x)+","+(base-20*r.y/scale)).join(" ");
  const requests = lttb(bins.map(b=>({x:b.ts,y:b.requests||0})),160);
  const at=(e:React.PointerEvent<SVGSVGElement>)=>{
    const b=e.currentTarget.getBoundingClientRect();
    return Math.max(0,Math.min(1000,(e.clientX-b.left)*1000/b.width));
  };
  return <svg className="scope" aria-label="请求量、P95、异常、GPU 温度及显存时间窗" viewBox="0 0 1000 50" preserveAspectRatio="none"
    onPointerDown={e=>{dragDomain.current=range;origin.current=at(e);e.currentTarget.setPointerCapture(e.pointerId);setBrush([at(e),at(e)]);}}
    onPointerMove={e=>{if(origin.current!==null)setBrush([origin.current,at(e)]);}}
    onPointerCancel={()=>{origin.current=null;dragDomain.current=null;setBrush(null);}}
    onPointerUp={e=>{if(origin.current!==null){const a=origin.current,b=at(e);
      if(Math.abs(a-b)>1)onRange([a,b].sort((i,j)=>i-j).map(v=>Math.round(start+v*(end-start)/1000)) as Range);}
      origin.current=null;dragDomain.current=null;setBrush(null);}}>
    <path d="M0 25H1000" stroke="currentColor" opacity=".35"/>
    {requests.map(b=><rect key={b.x} x={x(b.x)} y={24-20*b.y/peak} width={Math.max(1,60000*800/Math.max(1,end-start))}
      height={20*b.y/peak} fill="var(--bronze)" opacity=".45"/>)}
    {bins.filter(b=>b.errors).map(b=><path key={b.ts} d={`M${x(b.ts)},24v-23`} stroke="var(--red)" strokeWidth="2"/>)}
    <polyline points={curve(bins,"p95",24,max(bins,"p95"))} fill="none" stroke="currentColor"/>
    <path d="M0 32H1000" stroke="#D93829" strokeDasharray="2 4" opacity=".8"/>
    <polyline points={curve(gpu,"temperature_c",49,100)} fill="none" stroke="var(--bronze)"/>
    <polyline points={curve(gpu,"vram_pct",49,100)} fill="none" stroke="var(--water)"/>
    {brush&&<rect x={Math.min(...brush)} width={Math.abs(brush[1]-brush[0])} height="50" fill="currentColor" opacity=".18"/>}
  </svg>;
}

