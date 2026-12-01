"""Offline Chromium acceptance court using an ephemeral, explicitly granted operator."""
from contextlib import closing
import json
from pathlib import Path
from statistics import median
import sys
from tempfile import TemporaryDirectory
from time import monotonic, perf_counter, sleep
from urllib.parse import urlsplit

from playwright.sync_api import expect, sync_playwright
from test_studio_phase3 import isolated
from core.studio_local import LocalModelScheduler
from core.service import APIError
from core.telemetry_archive import stamp
from core.telemetry_console import COLLECTION, ROOT

OUT = COLLECTION / "final-log-v3-qa"


def browser_flow(client, app, token, report):
    url = "http://127.0.0.1:" + str(client.port)
    with sync_playwright() as pw, pw.chromium.launch(args=["--disable-background-networking"]) as browser:
        for scale in (1,1.25):
            context = browser.new_context(viewport={"width":round(1440/scale),"height":round(960/scale)},device_scale_factor=scale)
            errors, failures, external = [], [], []
            def route(request):
                if urlsplit(request.request.url).hostname not in ("127.0.0.1",None):
                    external.append(urlsplit(request.request.url).hostname)
                    request.abort()
                else:
                    request.continue_()
            context.route("**/*",route)
            page = context.new_page()
            page.on("pageerror", lambda e:errors.append(str(e)))
            page.on("console",lambda msg:errors.append(msg.text[:120]) if msg.type=="error" else None)
            page.on("response",lambda r:failures.append([urlsplit(r.url).path,r.status]) if r.status>=400 else None)
            page.add_init_script("""window.shifts=[];window.shiftSources=[];new PerformanceObserver(l=>l.getEntries().forEach(e=>{
                if(!e.hadRecentInput){window.shifts.push(e.value);window.shiftSources.push(e.sources.map(s=>[s.node?.className,s.node?.tagName,s.previousRect.y,s.currentRect.y]));}
            })).observe({type:'layout-shift',buffered:true})""")
            page.goto(url+"/?diagnostics")
            page.locator("input[type=password]").fill(token)
            page.get_by_role("button",name="连接",exact=True).click()
            expect(page.locator(".labels")).to_contain_text("50,",timeout=10000)
            page.locator("button",has_text="Verify").click()
            expect(page.locator("output")).to_contain_text("链条完整")
            page.evaluate("window.shifts=[]")
            for fraction in (.3,.65,.95,.1,0):
                page.locator(".logview").evaluate("(e,f)=>e.scrollTop = (e.scrollHeight-e.clientHeight)*f",fraction)
                page.wait_for_timeout(150)
            cls=page.evaluate("window.shifts.reduce((a,b)=>a+b,0)")
            assert cls==0,(cls,page.evaluate("window.shiftSources.slice(-6)"))
            scope=page.locator(".scope")
            geo=scope.bounding_box()
            assert geo["height"]==52
            font=page.locator(".logrow time").first.evaluate("e=>parseFloat(getComputedStyle(e).fontSize)")
            assert font>=12
            if scale>1:
                page.get_by_role("button",name="切换材质").click()
            page.screenshot(path=OUT/f"diagnostics-{int(scale*100)}.png",full_page=True)
            start_x,end_x=geo["x"]+geo["width"]*.4,geo["x"]+geo["width"]*.8
            with page.expect_response(lambda r:"/logs/search?"+ "q=" in r.url and "start=" in r.url) as filtered:
                page.mouse.move(start_x,geo["y"]+24);page.mouse.down()
                page.mouse.move(end_x,geo["y"]+24,steps=10);page.mouse.up()
            from urllib.parse import parse_qs
            bounds=parse_qs(urlsplit(filtered.value.url).query)
            actual=filtered.value.json()
            assert 0<actual["total"]<50000
            low,high=int(bounds["start"][0]),int(bounds["end"][0])
            expect(page.locator(".labels")).to_contain_text(f'{actual["total"]:,}')
            rendered=page.locator(".logview [data-ts]").evaluate_all("rows=>rows.map(e=>+e.dataset.ts)")
            assert rendered and all(low<=t<=high for t in rendered)
            scope.screenshot(path=OUT/f"strip-{int(scale*100)}.png")
            page.screenshot(path=OUT/f"brush-{int(scale*100)}.png",full_page=True)
            page.get_by_role("button",name="重置时间窗").click()
            if scale==1:
                # Observe a complete minute of real sampling before raising a fenced API error.
                expect(page.locator("output")).to_contain_text("链条完整")
                while not (len(app.logs.samples)>=60 and app.logs.samples[-1]["ts"]-app.logs.samples[0]["ts"]>=60000):
                    page.wait_for_timeout(500)
                page.get_by_role("button",name="验真 / Verify").click()
                page.wait_for_timeout(350)
                rejection = client.call("POST","/api/studio/releases/activate",
                    {"id":report["release"],"current":"0"*32,"confirmation":"切换前端版本"},want=409)
                assert rejection["error"]=="STUDIO_RELEASE_CHANGED"
                deadline=monotonic()+10
                while len(list(app.logs.boxes.glob("*.json")))<2:
                    assert monotonic()<deadline
                    page.wait_for_timeout(100)
                latest=max(app.logs.boxes.glob("*.json"),key=lambda p:p.stat().st_mtime).stem[:8]
                page.get_by_role("button",name="回放 · "+latest).wait_for(timeout=10000)
            page.get_by_role("button",name="回放 ·").first.click()
            page.locator("dialog[open] .replay").wait_for()
            page.locator("input[type=range]").fill("30")
            page.screenshot(path=OUT/f"blackbox-{int(scale*100)}.png",full_page=True)
            page.locator("input[type=range]").fill("60")
            if scale==1:
                box=json.loads(max(app.logs.boxes.glob("*.json"),key=lambda p:p.stat().st_mtime).read_bytes())
                report["incident"]={"id":box["id"],"window_ms":box["end"]-box["start"],
                    "gpu_samples":len([r for r in box["items"] if r["component"]=="nvml" and "temperature_c" in r]),
                    "browser_events":len([r for r in box["items"] if r["component"]=="browser"])}
                assert report["incident"]["gpu_samples"]>=55 and report["incident"]["browser_events"]>=1
                page.get_by_role("button",name="AI 根因分析").click()
                page.get_by_role("button",name="复制全文").wait_for(timeout=180000)
                text=page.locator("dialog pre").inner_text()
                assert len(text)>30 and any('\u4e00'<=c<='\u9fff' for c in text)
                (OUT/"local-attribution.txt").write_text(text,encoding="utf8")
                report["ai"]={"model":"qwen2.5-coder:7b","chars":len(text),"span_cited":box["trigger"]["span_id"] in text}
                page.screenshot(path=OUT/"local-attribution.png",full_page=True)
            if scale==1:
                semantic_result=client.call("POST","/api/studio/logs/semantic",{"q":"最近哪次任务触发了重试"})
                report["semantic"]={"mode":semantic_result["mode"],"matches":semantic_result["total"]}
                assert semantic_result["mode"]=="bge-m3 + FTS5",report["semantic"]
            assert not (errors or failures or external),(errors,failures,external)
            report[str(scale)]={"scroll_cls":cls,"font_css_px":font,"strip_px":geo["height"],"filtered":actual["total"],
                                  "bounds":[low,high],"console_errors":errors,"http_errors":failures,"external":external}
            context.close()


def main():
    OUT.mkdir(exist_ok=True)
    report={}
    with TemporaryDirectory(dir=ROOT.parent,prefix=".telemetry-court-") as tmp, isolated(Path(tmp),models=LocalModelScheduler()) as (client,_,gw,tokens,app,_):
        assert client.port!=18767
        with gw.transaction() as db:
            db.execute("UPDATE v24_subjects SET scopes=json_insert(scopes,'$[#]','studio.global_ops.read') WHERE subject_id='operator'")
        release=app.releases.stage(ROOT/"studio-web/dist")
        app.releases.verify(release,require_compatible=True)
        app.releases.activate(release)
        report.update(release=release,backend=app.releases.backend_commit,isolated_port=client.port)
        end=stamp()-1000
        for i in range(50000):
            app.logs.emit({"ts":end-(49999-i)*2000,"component":"studio.request","duration_ms":5+i%130,
                           "level":"ERROR" if i==49100 else "INFO",
                           "message":"crossday retry" if i%5000==0 else "request completed",
                           "trace_id":f"{i+1:032x}","span_id":f"{i+1:016x}"})
        deadline=monotonic()+90
        while app.logs.search(limit=1)["total"]<50000:
            assert monotonic()<deadline,app.logs.failure
            sleep(.1)
        times=[]
        for _ in range(30):
            start=perf_counter()
            match=app.logs.search("crossday",end-100000000,end)
            times.append((perf_counter()-start)*1000)
        assert match["total"]==10 and max(times)<50,times
        report["fts"]={"rows":50000,"hours":100000/3600,"matches":10,"p50_ms":median(times),"max_ms":max(times)}
        report["verify"]=client.call("GET","/api/studio/logs/verify-chain")
        assert report["verify"]["status"]=="VALID"
        browser_flow(client,app,tokens["operator"],report)
        print(json.dumps(report,ensure_ascii=False))
    (OUT/"browser-results.json").write_text(json.dumps(report,ensure_ascii=False,indent=2),encoding="utf8")


if __name__=="__main__":
    main()

