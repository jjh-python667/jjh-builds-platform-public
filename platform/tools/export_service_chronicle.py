
"""Export the local Markdown and single-file interactive chronicle."""
import argparse
from contextlib import closing
from datetime import datetime
import json
from html import escape
from pathlib import Path
import shutil
import sqlite3
import subprocess
import sys
from tempfile import TemporaryDirectory

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from core.chronicle_indexer import CST, collect
from core.studio_storage import STUDIO_ROOT
from core.telemetry_archive import scrub
from core.telemetry_console import COLLECTION
from orchestrator.state.event_store import _replace_file

OFFLINE_STYLE = """*{box-sizing:border-box}
body{margin:0;--paper:#fcfbf8;--panel:#f2f0eb;--raised:#fff;--text:#151517;--secondary:#39393f;--muted-text:#56565e;
--rule:#c1beb8;--cinnabar:#a62d24;--focus-fill:#eee9e2;--numbers:Consolas,"Microsoft YaHei UI",monospace;
background:var(--paper);color:var(--text);font:14px/1.55 "Segoe UI","Microsoft YaHei UI",sans-serif;font-variant-numeric:tabular-nums}
body.dark{color-scheme:dark;--paper:#141416;--panel:#1b1b1e;--raised:#202024;--text:#f8f7f3;--secondary:#d4d2cf;
--muted-text:#a8a7ac;--rule:#56565e;--cinnabar:#ff8e7d;--focus-fill:#29292e}
:focus-visible{outline:2px solid var(--cinnabar);outline-offset:2px}
@media print{body,body.dark{color-scheme:light;--paper:#fff;--raised:#fff;--text:#151517;--secondary:#353539;
--muted-text:#454549;--rule:#bbb;--cinnabar:#8f221b;background:white}}
"""
MARKER = "<!-- evolutionary-notes -->"


def telemetry(studio, now):
    service = {"inferences": 0, "tokens": 0, "conflicts": 0, "healthy_seconds": None, "dropped": 0}
    incidents = []
    path = studio / "telemetry-v3/search.sqlite"
    if path.is_file():
        with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as db:
            db.execute("PRAGMA query_only=ON")
            service["inferences"], service["tokens"], service["conflicts"] = db.execute("""SELECT
                count(*) FILTER(WHERE json_extract(payload,'$.component')='ollama.done'),
                coalesce(sum(json_extract(payload,'$.tokens')),0),
                count(*) FILTER(WHERE json_extract(payload,'$.status')=409) FROM events""").fetchone()
            for ts, payload in db.execute("SELECT ts,payload FROM events WHERE level='ERROR' ORDER BY ts DESC LIMIT 12"):
                row = json.loads(payload)
                incidents.append({"ts": ts, "component": scrub(row.get("component", "")), "message": scrub(row["message"])})
    probe = ("$p=Get-NetTCPConnection -LocalPort 18767 -State Listen -ErrorAction Stop | Select-Object -First 1; "
             "([DateTimeOffset](Get-Process -Id $p.OwningProcess).StartTime).ToUnixTimeSeconds()")
    if powershell := shutil.which("powershell"):
        try:
            boot = int(subprocess.check_output([powershell, "-NoProfile", "-Command", probe], timeout=8))
            service["healthy_seconds"] = max(0, int(now.timestamp() - max([boot, *(i["ts"] / 1000 for i in incidents)])))
        except (OSError, ValueError, subprocess.SubprocessError):
            pass
    return service, incidents


def markdown(data, now):
    service, counters = data["service"], data["counters"]
    rows = ["# 编年史·来时路 · GNOMON CAL.01", "", f"采录于 {now:%Y-%m-%d %H:%M} · 北京时间 UTC+08:00",
            "", data["method"], "", "## 活体服役碑", ""]
    for name, value in [
        ("Git 提交", counters["commits"]), ("开发日", counters["dev_days"]), ("服役天数", service["days"]),
        ("Trace", counters["traces"]), ("Span", counters["spans"]), ("观测组件", counters["components"]),
        ("GPU 准入", counters["gpu"]), ("WAL 关联 Span", counters["wal"]), ("持久 WAL 事件", counters["durable_events"]),
        ("本地推理", service["inferences"]), ("输出 Token", service["tokens"]), ("冲突拦截", service["conflicts"]),
        ("健康观测", "不可观测" if service["healthy_seconds"] is None else f"{service['healthy_seconds']} 秒"),
    ]:
        rows.append(f"- {name} · {value}")
    rows += ["", "## 历史来源", ""]
    rows.extend(f"- {source['source']} · {source['count']} 个可达提交" if source["available"] else
                f"- {source['source']} · 本机路径缺失" for source in data["sources"])
    rows.append(f"- 去重后 {counters['commits']} 个提交 · {data['release_count']} 份发布清单 · "
                f"{data['report_count']} 份验收报告 · {data['wal_count']} 个生产观测节点")
    baseline = data["nodes"][0]["scores"] if data["nodes"] else [0] * 7
    for phase in data["phases"]:
        rows += ["", f"## {phase}", ""]
        for item in (item for item in data["nodes"] if item["phase_name"] == phase):
            rows.extend((f"### {item['time']} · {phase}", ""))
            rows.extend(f"- **{change['category']}**　{change['text']}" for change in item["changes"])
            rows.append("- 能力分 · " + " · ".join(f"{axis} {score}（+{score - initial}）"
                                                   for axis, score, initial in zip(data["axes"], item["scores"], baseline)))
            rows += ["", "<details>", "<summary>展开原始提交与证据（1 条）</summary>", ""]
            for evidence in item["evidence"]:
                line = f"{evidence['kind']} · {escape(evidence['id'])} · {escape(evidence['label'])} · {' / '.join(evidence['sources'])}"
                if "files" in evidence:
                    line += f" · {evidence['files']} 个文件"
                if "added" in evidence:
                    line += f" · +{evidence['added']} / −{evidence['removed']} 行"
                rows.append(line)
            rows.extend(("", "</details>", ""))
    rows += ["## 每日增长与热力", ""]
    rows.extend(f"- {day} · 新提交 {commits} · Span {spans}" for day, commits, _, _, spans, *_ in data["days"])
    rows += ["", "## 排雷复盘", ""]
    rows.extend(f"- {datetime.fromtimestamp(row['ts'] / 1000, CST):%Y-%m-%d %H:%M} · {row['component']} · {row['message']}"
                for row in data["incidents"])
    return "\n".join(rows) + "\n"


def offline(data, now, bundle):
    css = (bundle / "chronicle.css").read_text(encoding="utf8")
    js = (bundle / "chronicle.js").read_text(encoding="utf8").replace("</script", "<\\/script")
    payload = json.dumps(data, ensure_ascii=False, separators=(",", ":")).replace("<", "\\u003c")
    return f"""<!doctype html>
<html lang="zh-CN"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<meta http-equiv="Content-Security-Policy" content="default-src 'none'; script-src 'unsafe-inline'; style-src 'unsafe-inline'; img-src data:">
<title>编年史·来时路 · GNOMON CAL.01</title><style>{OFFLINE_STYLE}{css}</style></head>
<body><main class="apex-chronicle"><header class="chronicle-header"><h1>编年史·来时路</h1>
<button id="chronicle-theme" type="button">切换材质</button></header>
<p>GNOMON CAL.01 · 采录于 {now:%Y-%m-%d %H:%M} · 北京时间 UTC+08:00</p>
<div id="chronicle-root"></div></main>
<script id="chronicle-data" type="application/json">{payload}</script><script>{js}</script></body></html>
"""


def export(bundle, target, studio):
    now = datetime.now(CST)
    data = collect(studio)
    service, data["incidents"] = telemetry(studio, now)
    data["service"] = {**service, "days": max(0, (int(now.timestamp()) - data["first"]) // 86400)}
    md = target / "CHRONICLE.md"
    notes = "\n"
    if md.exists():
        contents = md.read_text(encoding="utf-8-sig")
        if MARKER not in contents:
            raise RuntimeError("Existing chronicle lacks the editorial notes marker")
        notes = contents.split(MARKER, 1)[1]
    rendered = offline(data, now, bundle)
    _replace_file(md, (markdown(data, now) + "\n" + MARKER + notes).encode("utf8"), temp_suffix=".chronicle-stage")
    _replace_file(target / "CHRONICLE-DYNAMIC.html", rendered.encode("utf8"), temp_suffix=".chronicle-stage")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--bundle", type=Path)
    parser.add_argument("--target", type=Path, default=COLLECTION)
    parser.add_argument("--studio", type=Path, default=STUDIO_ROOT)
    args = parser.parse_args()
    if args.bundle:
        export(args.bundle, args.target, args.studio)
        return
    with TemporaryDirectory(prefix="gnomon-chronicle-") as folder:
        vite = ROOT / "studio-web/node_modules/vite/bin/vite.js"
        subprocess.run(["node", str(vite), "build", "--config", "vite.chronicle.config.ts",
                        "--outDir", folder, "--emptyOutDir"], cwd=vite.parents[3], check=True)
        export(Path(folder), args.target, args.studio)


if __name__ == "__main__":
    main()
