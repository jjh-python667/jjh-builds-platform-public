
"""Read-only history of the local GNOMON lineage and its recorded milestones."""

from collections import Counter
from contextlib import closing
from datetime import datetime, timedelta, timezone
from functools import lru_cache
import json
from pathlib import Path
import re
import sqlite3
import subprocess

from .telemetry_archive import scrub

ROOT = Path(__file__).resolve().parents[1]
CST = timezone(timedelta(hours=8))
AXES = ["容错韧性", "安全确定", "离线主权", "交互仪器", "渲染纪律", "审美艺术", "交付运维"]
PHASES = ["创世原型", "核心工作台", "视觉与仪器重构", "V6.0 GNOMON", "V6.1 黑匣子与大厂布局"]
CATEGORIES = ["+ 新增功能", "✦ 界面升级", "✓ 问题修复", "⚡ 性能算法"]
METHOD = "能力分为证据量表（0–100）。每个独立功能按所影响维度累计一次，发布、WAL 和验收记录沿用当时已可见的分数。分值依据列于原始证据。"

# Prefixes point to reviewed subjects and paths. Shared capability keys prevent
# parallel quota branches and later verification commits from double counting.
CHANGES = {
    "b69e171": (0, "genesis", (22, 18, 20, 18, 12, 10, 24), [(0, "导入 18767 平台原型与 DevPulse，集中采集开发动态和任务状态。")]),
    "46d6a91": (0, "shipgate", (0, 12, 0, 0, 0, 0, 10), [(0, "加入 ShipGate 交付门禁，发布前核验交付条件。")]),
    "d0881a2": (0, "replay", (12, 0, 4, 6, 0, 0, 0), [(0, "加入时间机器编排，记录并回放任务执行路径。")]),
    "d45de03": (0, "shadow", (7, 4, 0, 0, 0, 0, 0), [(3, "加入影子竞跑，在隔离分支中比较执行策略。")]),
    "fad8a78": (0, "chaos", (8, 0, 0, 0, 0, 0, 5), [(0, "加入故障演练，检查中断后的恢复行为。")]),
    "efe05cd": (1, "widgets", (0, 0, 0, 13, 5, 8, 7), [(1, "把编排与监控接入前端组件，形成统一工作台。")]),
    "b8f00d7": (1, "memory", (4, 7, 12, 0, 0, 0, 0), [(0, "加入记忆治理与多 Agent 拓扑，管理各执行角色的上下文。")]),
    "5858c48": (1, "bus", (6, 0, 0, 0, 5, 0, 11), [(0, "建立统一事件总线，加入诊断、垃圾回收与工作区合并工具。")]),
    "5883008": (1, "fleet", (9, 0, 5, 5, 0, 0, 8), [(0, "接入三台 VM 的声明式 Fleet 同步、自愈与故障切换。")]),
    "c5808cc": (1, "selfheal", (6, 5, 0, 0, 0, 0, 4), [(2, "修复并发与自愈边界，并校正测试基线。")]),
    "bcae328": (2, "obsidian", (0, 5, 0, 6, 6, 19, 0), [(1, "更新为黑曜石控制台，统一观测卡片、排版与深色界面。")]),
    "3f3e171": (2, "preflight", (0, 9, 0, 0, 0, 0, 7), [(0, "加入跨模型安全审计与发布预检命令。")]),
    "e809f85": (2, "quota", (5, 0, 4, 5, 0, 0, 0), [(0, "加入六槽额度看板和额度不足时的自动切换。")]),
    "46bb225": (2, "quota", (), [(0, "把额度看板与故障切换路由接入统一控制台。")]),
    "1e14e00": (2, "quota-sync", (3, 4, 0, 0, 0, 0, 2), [(2, "修复额度降为零时的同步，并在无图形组件时改用终端口令输入。")]),
    "9e0c598": (2, "probe", (0, 0, 5, 4, 0, 0, 0), [(0, "加入本机额度探测和快速派单界面。")]),
    "864ecfa": (2, "probe", (), [(1, "统一 Codex 和反重力额度自动探测、状态显示与快速派单入口。")]),
    "fd6fab2": (2, "durable", (8, 12, 12, 0, 4, 0, 3), [(0, "接入阶段二工作台，加入持久执行 WAL、权限边界与本地扩展。")]),
    "2f43ce2": (2, "relay", (0, 6, 8, 5, 0, 0, 0), [(0, "加入接力决策、影子复核与夜间演进，保留交接和执行依据。")]),
    "c210f20": (2, "wall", (7, 7, 7, 0, 4, 0, 5), [(2, "加固运行底座，覆盖网络断流、回退、并发及 WAL 故障恢复。")]),
    "2b290d0": (3, "atelier", (0, 0, 0, 9, 9, 18, 0), [(1, "建立 GNOMON 仪器外壳和独立视觉验收环境。")]),
    "1b2b32a": (3, "raf", (0, 0, 0, 6, 18, 8, 0), [(3, "将仪器数据更新合并到动画帧，限流渲染并加入时间回放。")]),
    "9fb66b4": (3, "integration", (0, 0, 0, 0, 4, 3, 3), [(1, "把仪器外壳和表盘引擎合入 GNOMON 集成版本。")]),
    "23ad0b0": (3, "gateway", (0, 0, 5, 7, 5, 7, 3), [(0, "把仪器与阶段 3.5 网关接通，显示实际运行、流式输出与回执。")]),
    "d63affc": (3, "polish", (0, 0, 0, 3, 8, 14, 0), [(1, "精修仪器和回放布局，增加不同分辨率的视觉验收。")]),
    "8284c23": (3, "subtitle", (0, 0, 0, 0, 5, 3, 0), [(2, "去除飞行记录器在实时聚焦与回放中的重复字幕。")]),
    "e5cb7d3": (3, "permission", (0, 8, 0, 0, 0, 0, 0), [(2, "按会话权限约束全局诊断入口和数据。")]),
    "75b787d": (3, "nvml", (0, 3, 5, 6, 3, 0, 0), [(2, "区分操作员登录状态，刷新真实 NVML GPU 采样。")]),
    "dca1aa7": (4, "blackbox", (4, 5, 8, 4, 0, 0, 3), [(0, "加入黑匣子 3.0，提供 SQLite FTS5 本地检索、哈希链验真和 60 秒事故冻结。")]),
    "be40fe8": (4, "embedding", (0, 0, 3, 0, 6, 0, 0), [(3, "复用重复日志摘要的向量，减少本机语义检索开销。")]),
    "d7a6795": (4, "seal", (0, 3, 2, 5, 8, 12, 2), [(1, "升级高对比双生材质、左侧固定导航与机芯检查器。"), (0, "把指挥面板、飞行记录、事故回放和服役档案封入 GNOMON V6.1。")]),
    "ef22fd4": (4, "incident-test", (0, 0, 0, 0, 0, 0, 0), [(2, "让浏览器验收精确定位目标冻结事故，避免误取其他事故记录。")]),
}
REPORTS = [
    (".apex-phase1-20261127-180053-e35c2b/artifacts/acceptance.json", 2, "完成本机路由、离线工具与隔离检查，验收通过 {pytest_passed} 项测试。"),
    (".apex-phase2-20261127/artifacts/acceptance.json", 2, "完成持久执行、工作台扩展和隔离验收，测试通过 {pytest_passed} 项。"),
    (".apex-phase3-verified/artifacts/release.json", 2, "核验接力决策与夜间演进候选包，记录后端绑定和发布清单。"),
    (".apex-phase35/artifacts/shadow-results.json", 2, "验证分流与影子决策切换，保留策略验收记录。"),
    (".apex-phase35/artifacts/systems-results.json", 2, "验证断流超时、TLS 与故障冻结，保留阶段 3.5 系统验收数据。"),
    (".apex-phase5-audit/staged-e2e/phase5-staged-rehearsal.json", 3, "在隔离演练中验证实时字幕、幂等回放与事故卷宗。"),
    (".apex-phase5-launch-kit/final-v61-qa/seal-summary.json", 4, "完成 V6.1 封箱验收。记录生产发布、浏览器场景、日志检索与历史包保护结果。"),
]
RELEASES = {
    "bab9d361169093fac57c4efe4fb3050d": (2, "打包阶段一离线工作台，保留本机推理和隔离验证版本。"),
    "3baa388cd8cf4cfe0c828ce2a8236b43": (2, "打包阶段二持久执行与工作台扩展候选。"),
    "eabafc9bef0f45d7c05b92fe12e96071": (2, "封存旧工作台回滚基线，用于回退时核对前后端绑定。"),
    "b3ad16c367e1f0e755e559d27ea89688": (2, "打包阶段三接力与夜间演进候选。"),
    "2818dc4aeb4b5a9aec615d06f983385d": (2, "打包阶段 3.5 加固运行底座候选。"),
    "80e8a7c22b6b65aff61ffdc3718dad63": (3, "打包 V6.0 GNOMON 生产版本，包含本机 GPU 采样。"),
    "9f6e182f6dbe48f42a8b2c94af84fc70": (4, "封存 V6.1 生产版本，绑定目标事故浏览器复验后的后端。"),
}
PATH_AREAS = [
    ("studio-web/src/telemetry", "编年史与黑匣子界面"),
    ("studio-web/src/layout", "GNOMON 导航与布局"),
    ("studio-web/src", "Studio 前端"),
    ("orchestrator/fleet", "Fleet 编排"),
    ("core/studio", "Studio 服务"),
    ("orchestrator/", "任务编排"),
    ("tests/", "验收测试"),
    ("tools/", "运维工具"),
    ("docs/", "技术文档"),
]
STAT = re.compile(r"^\s*(\d+) files? changed(?:, (\d+) insertions?\(\+\))?(?:, (\d+) deletions?\(-\))?", re.M)


def local_date(value):
    return datetime.fromisoformat(value.replace("Z", "+00:00")).astimezone(CST)


def node(timestamp, phase, changes, evidence, award=()):
    return {
        "id": evidence["id"], "iso": timestamp.isoformat(timespec="seconds"),
        "time": timestamp.strftime("%Y-%m-%d %H:%M"), "phase": phase,
        "changes": [{"category": CATEGORIES[i], "text": text} for i, text in changes],
        "evidence": [evidence], "award": award,
    }


def read_git(repo, *args):
    return subprocess.check_output(
        ["git", "--no-optional-locks", "-c", "core.quotePath=false", "-C", str(repo), *args],
        encoding="utf8", errors="replace", timeout=20,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )


@lru_cache(maxsize=12)
def commits_at(repo, refs):
    raw = read_git(repo, "log", "--reverse", "--date=iso", "--stat", "--shortstat",
                   "--diff-merges=first-parent", "--format=%x1e%H%x09%ad%x09%s", *refs)
    result = []
    for record in raw.split("\x1e")[1:]:
        header, _, details = record.partition("\n")
        commit, date, subject = header.split("\t", 2)
        stat = STAT.search(details)
        files, plus, minus = (int(v or 0) for v in stat.groups()) if stat else (0, 0, 0)
        paths = [line.split(" |", 1)[0].strip() for line in details.splitlines() if " |" in line]
        result.append((commit, date, subject, files, plus, minus, paths))
    return result


def git_rows(root):
    repos = [("旧主仓", root.parent / "jjh-builds-platform"),
             ("Phase 3.5 工作树", root.parent / ".apex-phase35/worktree"),
             ("v6-apex-prod", root)]
    merged = {}
    sources = []
    for label, repo in repos:
        if not (repo / ".git").exists():
            sources.append({"source": label, "count": 0, "available": False})
            continue
        head = read_git(repo, "rev-parse", "HEAD").strip()
        refs = {head, *read_git(repo, "for-each-ref", "--format=%(objectname)").splitlines()}
        # Shared branch refs belong to the repository. HEAD keeps detached builds visible.
        rows = commits_at(repo, tuple(sorted(refs)))
        sources.append({"source": label, "count": len(rows), "available": True})
        for row in rows:
            merged.setdefault(row[0], (row, []))[1].append(label)
    result = []
    for (commit, date, subject, files, plus, minus, paths), provenance in merged.values():
        result.append((commit, local_date(date), scrub(subject), files, plus, minus, paths, provenance))
    return sorted(result, key=lambda row: (row[1], row[0])), sources


def git_nodes(rows):
    nodes = []
    phase = 0
    for commit, date, subject, files, plus, minus, paths, provenance in rows:
        reviewed = CHANGES.get(commit[:7])
        if reviewed:
            phase, key, score, changes = reviewed
        else:
            areas = [name for prefix, name in PATH_AREAS if any(path.startswith(prefix) for path in paths)]
            area = "、".join(dict.fromkeys(areas[:3])) or "项目文件"
            key, score = "", ()
            if subject == "fix(apex): unify workshops and chronicle layout stability":
                phase = 4
                changes = [(2, "稳定工坊表头和数据区布局，避免异步加载时页面位移。")]
            elif subject == "fix(apex): prevent layout shift in live GPU control":
                phase = 4
                changes = [(2, "为顶部显卡名称与温度预留固定宽度，消除首次采样引起的位移。")]
            elif subject.startswith("fix(apex): unify workshops and chronicle"):
                phase, key, score = 4, "unified", (0, 0, 0, 4, 3, 4, 1)
                changes = [(1, "把五大业务模块迁入 GNOMON 原生页面，并兼容旧工作台书签。"),
                           (1, "重绘编年史雷达和中文功能轴，补齐 Git、发布及验收证据。")]
            else:
                category = 2 if subject.startswith(("fix", "test")) else 1 if any("studio-web" in p for p in paths) else 0
                changes = [(category, f"更新{area}，本次提交涉及 {files} 个文件。具体实现可在原始提交中核查。")]
        if key not in ("", "genesis"):
            score = tuple((4 * value + 2) // 5 for value in score)
        evidence = {"kind": "Git", "id": commit, "label": subject, "sources": provenance,
                    "files": files, "added": plus, "removed": minus,
                    "paths": [scrub(path) for path in paths[:8]],
                    "points": dict(zip(AXES, score))}
        nodes.append(node(date, phase, changes, evidence, (key, score)))
    return nodes


def release_nodes(studio, commits):
    nodes = []
    pointer = studio / "current.json"
    active = json.loads(pointer.read_text(encoding="utf-8-sig"))["release"] if pointer.is_file() else None
    for path in sorted((studio / "releases").glob("*/manifest.json")):
        manifest = json.loads(path.read_text(encoding="utf-8-sig"))
        date = local_date(manifest["created_at"])
        release, backend = path.parent.name, manifest.get("backend_commit", "")
        linked = next((item for item in commits if backend and item["id"].startswith(backend.split("-")[0])), None)
        phase, text = RELEASES.get(release, (
            linked["phase"] if linked else 2,
            f"生成工作台发布包，封存 {len(manifest['files'])} 个文件及其校验指纹。",
        ))
        if linked and linked["phase"] >= 3 and release not in RELEASES:
            if release == active and linked["evidence"][0]["label"].startswith("fix(apex):"):
                text = "封存已启用的 V6.1 热修复发布，包含原生业务工坊、完整中文时间轴与大尺寸七维能力雷达。"
            else:
                text = "封存构建及后端绑定。对应版本功能为" + linked["changes"][0]["text"].rstrip("。") + "。"
        nodes.append(node(date, phase, [(0, text)],
                          {"kind": "发布清单", "id": release, "label": backend or "早期清单 · 文件校验指纹",
                           "sources": ["Studio 发布档案"], "files": len(manifest["files"])}))
    return nodes


def report_nodes(work):
    nodes = []
    for relative, phase, description in REPORTS:
        path = work / relative
        if not path.is_file():
            continue
        doc = json.loads(path.read_text(encoding="utf-8-sig"))
        clock = doc.get("generated_at") or doc.get("created_at")
        date = local_date(clock) if isinstance(clock, str) else datetime.fromtimestamp(path.stat().st_mtime, CST)
        nodes.append(node(date, phase, [(2, description.format_map(doc))],
                          {"kind": "验收报告", "id": relative, "label": path.name,
                           "sources": ["报告时间" if clock else "报告文件最后写入时间"]}))
    return nodes


def wal_records(studio, scope):
    zero = {"traces": 0, "spans": 0, "components": 0, "gpu": 0, "wal": 0, "durable_events": 0}
    path = studio / "background/phase2.sqlite3"
    if not path.is_file():
        return {}, zero, []
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as db:
        db.execute("PRAGMA query_only=ON")
        tables = {name for name, in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        daily, totals, records = {}, zero, []
        if "decision_spans" in tables:
            where = " WHERE (? IS NULL OR scope=?)"
            stats = """count(DISTINCT trace_id),count(*),count(DISTINCT name),
                       coalesce(sum(name='gpu.admission'),0),
                       coalesce(sum(json_type(fields,'$.wal_seq') IS 'integer'),0)"""
            totals = dict(zip(zero, [*db.execute("SELECT " + stats + " FROM decision_spans" + where,
                                                (scope, scope)).fetchone(), 0]))
            daily = {day: list(values) for day, *values in db.execute(
                "SELECT date(timestamp_ns/1000000000,'unixepoch','+8 hours')," + stats +
                " FROM decision_spans" + where + " GROUP BY 1", (scope, scope))}
            traces = db.execute("""SELECT name,min(timestamp_ns) FROM decision_spans
                WHERE (? IS NULL OR scope=?) AND
                (name IN ('gpu.admission','wal.started','wal.committed') OR json_type(fields,'$.wal_seq') IS 'integer')
                GROUP BY name""", (scope, scope))
            records.extend(("Span", name, stamp) for name, stamp in traces)
        if "durable_events" in tables:
            events = db.execute("""SELECT kind,count(*),min(timestamp_ns) FROM durable_events
                WHERE (? IS NULL OR scope=?) GROUP BY kind""", (scope, scope))
            for kind, count, stamp in events:
                totals["durable_events"] += count
                records.append(("WAL", kind, stamp))
    nodes = []
    for source, kind, stamp in records:
        date = datetime.fromtimestamp(stamp / 1e9, CST)
        headline = ("生产记录中首次采到 GPU 准入决策，记录显存调度证据。" if kind == "gpu.admission" else
                    "生产记录中首次采到此类持久执行事件，保留可核对的事件类型与时间。")
        nodes.append(node(date, 3 if kind == "gpu.admission" else 2, [(0, headline)],
                          {"kind": source, "id": f"{source}-{kind}", "label": scrub(kind),
                           "sources": ["本机 WAL · 首次记录"]}))
    return daily, totals, nodes


def collect(studio, scope=None, *, root=ROOT):
    rows, sources = git_rows(root)
    commits = git_nodes(rows)
    releases = release_nodes(studio, commits)
    reports = report_nodes(root.parent)
    daily, counters, wal = wal_records(studio, scope)
    nodes = sorted([*commits, *releases, *reports, *wal], key=lambda item: (item["iso"], item["id"]))
    scores, seen = [0] * len(AXES), set()
    for item in nodes:
        award = item.pop("award")
        if award:
            key, impact = award
            if key and impact and key not in seen:
                scores = [min(100, before + gain) for before, gain in zip(scores, impact)]
                seen.add(key)
        item["scores"] = scores
        item["phase_name"] = PHASES[item["phase"]]
    counts = Counter(date.date().isoformat() for _, date, *_ in rows)
    dates = set(counts) | set(daily) | {item["time"][:10] for item in nodes}
    days = [[day, counts[day], int(day in counts), *daily.get(day, [0] * 5)] for day in sorted(dates)]
    return {"nodes": nodes, "axes": AXES, "phases": PHASES, "method": METHOD, "days": days,
            "commits": [[commit, date.date().isoformat(), subject] for commit, date, subject, *_ in rows],
            "sources": sources, "release_count": len(releases), "report_count": len(reports),
            "wal_count": len(wal), "counters": {**counters, "commits": len(rows), "dev_days": len(counts)},
            "first": int(rows[0][1].timestamp()) if rows else 0}
