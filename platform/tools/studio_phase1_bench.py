"""Reproduce Phase 1 measurements with a disposable Ollama and synthetic data."""

import argparse
from contextlib import closing
from hashlib import sha256
from http.client import HTTPConnection
from io import BytesIO
import json
from pathlib import Path
from secrets import token_urlsafe
from statistics import median
import sys
from tempfile import TemporaryDirectory
from threading import Thread
from time import monotonic, perf_counter, sleep
from urllib.parse import urlsplit
from urllib.request import Request
from xml.sax.saxutils import escape
from zipfile import ZipFile

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from core.dispatch_phase2 import Dispatch
from core.http_api import LocalServer
from core.service import Platform
from core.studio_context import cacheable_messages, prune_context, stable_history
from core.studio_http import Studio
from core.studio_knowledge import ProjectKnowledge, ProjectScope, parse_document
from core.studio_local import OLLAMA_ORIGIN, LocalModelScheduler, available_memory
from core.studio_models import ModelChannels
from core.studio_security import StudioProvenanceStore
from core.studio_shadow import StudioTools, shadow_worktree, validate_and_diff
from core.v24_platform import PlatformV24


def ms(start):
    return round((perf_counter() - start) * 1000, 3)


def timings(values):
    if not values:
        return {"samples_ms": [], "p50_ms": None, "p95_ms": None}
    return {"samples_ms": values, "p50_ms": round(median(values), 3),
            "p95_ms": sorted(values)[(95 * len(values) + 99) // 100 - 1]}


def pdf_sample(text):
    content = b"BT /F1 12 Tf 20 80 Td (" + text.encode("ascii") + b") Tj ET"
    objects = [
        b"<< /Type /Catalog /Pages 2 0 R >>",
        b"<< /Type /Pages /Count 1 /Kids [3 0 R] >>",
        b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 220 100] /Contents 4 0 R "
        b"/Resources << /Font << /F1 5 0 R >> >> >>",
        b"<< /Length " + str(len(content)).encode() + b" >>\nstream\n" + content + b"\nendstream",
        b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
    ]
    out = bytearray(b"%PDF-1.4\n")
    offsets = []
    for i, obj in enumerate(objects, 1):
        offsets.append(len(out))
        out.extend(f"{i} 0 obj\n".encode() + obj + b"\nendobj\n")
    start = len(out)
    out.extend(b"xref\n0 6\n0000000000 65535 f \n")
    for offset in offsets:
        out.extend(f"{offset:010d} 00000 n \n".encode())
    out.extend(f"trailer\n<< /Size 6 /Root 1 0 R >>\nstartxref\n{start}\n%%EOF\n".encode())
    return bytes(out)


def docx_sample(text):
    raw = BytesIO()
    with ZipFile(raw, "w") as archive:
        archive.writestr("word/document.xml",
                         '<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
                         f"<w:body><w:p><w:r><w:t>{escape(text)}</w:t></w:r></w:p></w:body></w:document>")
    return raw.getvalue()


def benchmark_kv(models, model, count):
    history = [{"role": "user" if i % 2 == 0 else "assistant", "content": (
        f"Synthetic engineering stage {i}.\n" +
        "Preserve line ordering and choose a concise answer. "
        "The benchmark compares a stable prompt with equivalent volatile metadata. " * (3 + i % 2)
    )} for i in range(8)]
    cases = {}
    for mode in ("rewrite", "append_only"):
        rows = []
        turns = list(history)
        for i in range(count):
            question = {"role": "user", "content": f"For step {i}, reply with one word."}
            context = f"Comparison context number {i}. Synthetic benchmark only."
            namespace = f"other experiment {10003 + i}" if mode == "rewrite" else "same offline experiment"
            wire = cacheable_messages("Respect the user's instructions.", stable_history([*turns, question]),
                                      late_context=context, namespace=namespace)
            request = Request(OLLAMA_ORIGIN + "/api/chat", data=json.dumps({
                "model": model, "messages": wire, "stream": False,
                "options": {"num_predict": 1, "temperature": 0},
            }, ensure_ascii=False).encode())
            start = perf_counter()
            with models.open(request, timeout=180) as response:
                doc = json.load(response)
            cached, total = doc.get("prompt_eval_cached_count"), doc.get("prompt_eval_count")
            if type(cached) is not int or type(total) is not int or not 0 <= cached <= total or total < 1:
                raise RuntimeError("Ollama must report native prompt and cached token counts")
            rows.append({"cached_tokens": cached, "prompt_tokens": total, "wall_ms": ms(start),
                         "prefill_ms": round(doc["prompt_eval_duration"] / 1e6, 3),
                         "load_ms": round(doc["load_duration"] / 1e6, 3)})
            turns.extend((question, {"role": "assistant", "content": doc["message"]["content"]}))
        warm = rows[1:]
        cases[mode] = {"requests": rows,
                       "warm_token_hit_pct": round(100 * sum(r["cached_tokens"] for r in warm) /
                                                  sum(r["prompt_tokens"] for r in warm), 3),
                       "warm_prefill": timings([r["prefill_ms"] for r in warm])}
    if cases["append_only"]["warm_token_hit_pct"] <= cases["rewrite"]["warm_token_hit_pct"]:
        raise RuntimeError("Native append-only cache did not outperform prefix rewriting")
    noise = "ordinary repeated words " * 15 + "\n"
    sample = "必须保留 EARLY_ANCHOR\n" + noise * 35 + "def calculate(value):\n" + noise * 20 + "禁止更改 LATE_ANCHOR\n"
    start = perf_counter()
    retained, metrics = prune_context(sample, 180)
    assert "EARLY_ANCHOR" in retained and "LATE_ANCHOR" in retained and "def calculate(" in retained
    return cases | {"pruning": metrics | {"wall_ms": ms(start)}}


def benchmark_knowledge(area, models, count):
    project = area / "documents"
    project.mkdir()
    docs = {
        "harbor.txt": "Harbor docks guide. Shore cranes handle container ships and maritime cargo. 航运码头交接和泊船检查。".encode(),
        "warehouse.docx": docx_sample("Inventory reconciliation and stock counts. 仓储盘点和货架库存核验。"),
        "test-evidence.pdf": pdf_sample("Regression verification in an isolated worktree. Validate test receipts and review diffs."),
        "invoice.md": b"Accounts payable review and overdue billing. Supplier invoice approval and payment processing.",
        "radios.txt": b"Radio antennas and receiver tuning. Signal interference and telemetry monitoring.",
    }
    root = area / "knowledge"
    provenance = StudioProvenanceStore(root)
    index = ProjectKnowledge(root, ProjectScope("demo", "operator", "demo"), provenance, models.embed)
    parse, indexing = {}, {}
    for name, raw in docs.items():
        (project / name).write_bytes(raw)
        samples = []
        for _ in range(count):
            start = perf_counter()
            assert parse_document(name, raw).strip()
            samples.append(ms(start))
        parse[name] = timings(samples)
        start = perf_counter()
        index.index(project, name)
        indexing[name] = ms(start)
    queries = [
        ("海运船舶停靠 terminal docking", "harbor.txt"),
        ("仓库盘货和货架 stock inventory", "warehouse.docx"),
        ("verify isolated checkout test results", "test-evidence.pdf"),
        ("pay a delayed supplier bill", "invoice.md"),
        ("receiver signal and frequency antenna", "radios.txt"),
    ]
    samples = []
    for i in range(max(count, len(queries))):
        query, expected = queries[i % len(queries)]
        start = perf_counter()
        hits = index.retrieve(query)
        latency = ms(start)
        rank = next((rank for rank, hit in enumerate(hits, 1) if hit["file"] == expected), None)
        samples.append({"document": expected, "rank": rank, "ms": latency})
    return {"documents": len(docs), "parse": parse, "index_ms": indexing, "queries": samples,
            "hit_at_3": sum((sample["rank"] or 100) <= 3 for sample in samples) / len(samples),
            "retrieval": timings([sample["ms"] for sample in samples])}


class EmptyVault:
    def read(self):
        return {}


def benchmark_background(area, models, tools, count):
    projects = area / "projects"
    project = projects / "demo"
    project.mkdir(parents=True)
    main = project / "main.py"
    original = b"def calculate():\n    return 1\n\nanswer = calculate()\n"
    main.write_bytes(original)
    (project / "SKILL.md").write_text(
        "---\nname: review\ndescription: Find Python calls\ntools: [rg, sg, fd, duckdb, uv]\n---\n"
        "Inspect calls to the specified symbol.\n", encoding="utf-8",
    )
    start = perf_counter()
    with shadow_worktree(project, area / "direct-shadow") as (work, baseline):
        checkout_ms = ms(start)
        start = perf_counter()
        found = tools.context(work, {"rg", "sg", "fd", "duckdb"}, "calculate", ())
        pipeline_ms = ms(start)
        assert "main.py,1,2" in found["matches"]
        start = perf_counter()
        receipt = validate_and_diff(work, baseline, [{"path": "main.py", "old": "return 1", "new": "return 2"}], tools)
        check_ms = ms(start)
        assert "return 2" in receipt["patch"] and main.read_bytes() == original
    assert not work.exists()

    app = Studio(area / "studio", area / "secrets", models=ModelChannels(EmptyVault(), open_request=lambda *_a, **_k: None),
                 local_models=models)
    app.background.tools = tools
    platform = Platform(area / "platform")
    operator = token_urlsafe(32)
    gateway = PlatformV24(platform, tokens={"operator": operator})
    base = "/api/studio/background/jobs"
    try:
        with LocalServer(0, platform, token_urlsafe(32), token_urlsafe(32), platform_v24=gateway, studio=app) as server:
            server.phase2_dispatch = Dispatch(area / "runtime", projects=projects)
            thread = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.02})
            thread.start()
            try:
                headers = {"Authorization": "Bearer " + operator, "Content-Type": "application/json",
                           "Origin": f"http://127.0.0.1:{server.server_port}"}

                def request(method, path, body=None):
                    with closing(HTTPConnection("127.0.0.1", server.server_port, timeout=5)) as conn:
                        conn.request(method, path, body, headers)
                        response = conn.getresponse()
                        return response.status, json.load(response)

                body = json.dumps({
                    "kind": "code", "project": "demo", "request_id": "offline-benchmark", "path": "main.py",
                    "prompt": 'Change only return 1 to return 2. Return JSON {"edits":[{"path":"main.py","old":"return 1","new":"return 2"}]}.',
                    "skill": "review", "symbol": "calculate",
                })
                submitted = []
                started = perf_counter()
                for _ in range(count):
                    start = perf_counter()
                    status, result = request("POST", base, body)
                    submitted.append(ms(start))
                    if status != 202:
                        raise RuntimeError(f"Job submission returned {status}: {result.get('error')}")
                endpoint = base + "/" + result["id"] + "?project=demo"
                deadline = monotonic() + 150
                health = []
                while monotonic() < deadline:
                    status, result = request("GET", endpoint)
                    if status != 200 or result["state"] in ("completed", "failed"):
                        break
                    start = perf_counter()
                    assert request("GET", "/healthz")[0] == 200
                    health.append(ms(start))
                    sleep(0.2)
                if status != 200 or result.get("state") != "completed":
                    raise RuntimeError(f"Real code job failed: {status} {result.get('state')} {result.get('error')}")
                job_ms = ms(started)
                assert "+    return 2" in result["result"]["patch"] and main.read_bytes() == original
            finally:
                server.shutdown()
                thread.join()
    finally:
        platform.close()
        app.prewarmer.close()
        app.memory.close()
    return {"checkout_ms": checkout_ms, "tool_pipeline_ms": pipeline_ms, "verify_diff_ms": check_ms,
            "job_wall_ms": job_ms, "http_submit": timings(submitted), "health_during_job": timings(health),
            "main_source_sha256": sha256(main.read_bytes()).hexdigest(), "main_source_unchanged": True,
            "worktree_removed": True}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--scratch", type=Path, required=True)
    parser.add_argument("--models-root", type=Path, required=True)
    parser.add_argument("--tools-root", type=Path, required=True)
    parser.add_argument("--ollama-origin", required=True)
    parser.add_argument("--code-model", default="qwen2.5-coder:7b")
    parser.add_argument("--repeats", type=int, default=6)
    args = parser.parse_args()
    if urlsplit(args.ollama_origin).port in (11434, 18767) or not 3 <= args.repeats <= 10:
        parser.error("Use a disposable Ollama port and 3 to 10 repeats")
    models = LocalModelScheduler(args.models_root, origin=args.ollama_origin, max_resident=1)
    if models._resident(4):
        parser.error("Start with an empty disposable Ollama instance")
    resources = available_memory()
    with TemporaryDirectory(prefix="phase1-bench-", dir=args.scratch) as temporary:
        area = Path(temporary)
        kv = benchmark_kv(models, args.code_model, args.repeats)
        print("Native KV benchmark complete", file=sys.stderr, flush=True)
        shadow = benchmark_background(area, models, StudioTools(args.tools_root), args.repeats)
        print("Background and Git worktree benchmark complete", file=sys.stderr, flush=True)
        knowledge = benchmark_knowledge(area, models, args.repeats)
    print(json.dumps({"code_model": args.code_model, "embedding_model": "bge-m3", "kv_cache": kv,
                      "shadow_worktree": shadow, "knowledge": knowledge, "verified_lru_evictions": models.evictions,
                      "available_ram_start_bytes": resources[0], "available_vram_start_bytes": resources[1]},
                     ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
