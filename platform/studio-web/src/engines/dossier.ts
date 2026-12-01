import { GNOMON_HALLMARKS as H } from "../contracts/gnomon";
import type { GnomonAppState } from "../contracts/gnomon";
import { replayContext } from "./caliper";

const entities: Record<string, string> = { "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" };
const escape = (value: unknown) => String(value ?? "未记录").replace(/[&<>"']/g, (character) => entities[character]);

export function buildDossier(state: GnomonAppState, generatedAt: string): string {
  const frame = state.replay;
  const historic = frame && replayContext(frame);
  const branches = frame ? [] : state.branches;
  const stamps = state.lastCommitOutcome;
  const seal = !frame && stamps?.status === "COMMITTED"
    ? '<p class="stamp">' + escape(stamps.stampText) + '</p><code>' +
      escape(stamps.sha256.slice(0, 12)) + ' · ' + escape(stamps.committedAtIso) + '</code>'
    : '<p>本视图无落锁回执。</p>';
  const rows = (historic?.steps ?? state.walSteps).map((step) =>
    '<tr><td>' + escape(step.seq) + '</td><td>' + escape(step.label) + '</td><td>' +
    escape(step.durationMs) + ' ms</td><td><code>' + escape(step.idempotencyKey) + '</code></td></tr>').join("");
  const diff = branches.map((branch) =>
    '<li><strong>' + escape(branch.title) + '</strong> · ' + escape(branch.filesChanged) +
    ' files · +' + escape(branch.additions) + ' / −' + escape(branch.deletions) +
    ' · ' + escape(branch.criticQuorum?.families.join(" / ") || (branch.criticQuorum?.required === false ? "无需签章" : "未记录")) +
    '</li>').join("");
  const z3Trace = (frame?.causalNodes ?? state.causalNodes).filter((node) =>
    node.stage === "z3_proof" && (!historic || historic.reached.has(node.id)));
  const z3 = z3Trace.map((node) => escape(node.title + " · " + node.metric)).join("<br>");
  const verdict = frame ? z3 : state.formalBlock
    ? escape(state.formalBlock.engine.toUpperCase() + " · " + state.formalBlock.verdict)
    : z3 || escape(state.telemetry.z3LastStatus);
  const files = branches.flatMap((branch) => [...new Set(branch.diffLines.map((line) => line.filePath))])
    .filter((file, index, all) => all.indexOf(file) === index).slice(0, 30);
  return '<!doctype html><html lang="zh-CN"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">' +
    '<title>GNOMON · 审计卷宗</title><style>' +
    '@page{size:A4;margin:17mm}*{box-sizing:border-box}body{margin:0;color:#211f1c;background:#f7f5f0;font:15px/1.55 Georgia,SimSun,serif}' +
    'main{max-width:850px;margin:auto;padding:34px 30px}header{border-top:4px solid #211f1c;padding-top:18px}' +
    'small,code,th,td:first-child{font-family:Consolas,monospace}h1{font-size:44px;line-height:1.08;margin:.25em 0;font-weight:400}' +
    'section{border-top:1px solid #bfbab0;padding:12px 0;margin-top:15px}h2{font-size:20px;margin:0 0 8px}p{margin:6px 0}' +
    'table{width:100%;border-collapse:collapse;text-align:left;table-layout:fixed}th,td{border-bottom:1px solid #d4cfc5;padding:5px;overflow-wrap:anywhere}th:first-child{width:9%}th:nth-child(3){width:15%}th:last-child{width:33%}' +
    'code{overflow-wrap:anywhere}.stamp{border:3px double #ae3026;color:#ae3026;display:inline-block;padding:4px 12px;margin-right:12px}' +
    '@media print{body{background:#fff}main{max-width:none;padding:0}tr,header{break-inside:avoid}thead{display:table-header-group}}' +
    '</style></head><body><main><header><small>' + escape(H.systemCode) + ' · ' + escape(generatedAt) +
    '</small><h1>技术审计卷宗</h1><p>EDITION B · <em>' + escape(H.formulaUnicode) + '</em></p><p>' +
    (frame ? 'CHRONOS / WAL #' + escape(frame.step.seq) : 'RELEASE / ' + escape(state.telemetry.releaseId)) +
    '</p></header><section id="merkle"><h2>Merkle 根</h2><code>' +
    escape(frame ? historic?.merkleRoot : state.telemetry.merkleRoot || null) +
    '</code></section><section id="wal"><h2>WAL 耗时轴</h2><table><thead><tr><th>SEQ</th><th>步骤</th><th>耗时</th><th>幂等键</th></tr></thead>' +
    '<tbody>' + (rows || '<tr><td colspan="4">未记录</td></tr>') + '</tbody></table></section>' +
    '<section id="verdicts"><h2>Critic / Z3 裁决</h2><p>' + (verdict || '未记录') + '</p><ul>' +
    (diff || '<li>本视图无分支裁决。</li>') + '</ul></section>' +
    '<section id="shutter"><h2>落锁回执</h2>' + seal + '</section>' +
    '<section id="diff"><h2>Diff 摘要</h2><ul>' +
    (files.map((file) => '<li><code>' + escape(file) + '</code></li>').join("") || '<li>本视图无 Diff。</li>') +
    '</ul></section></main></body></html>';
}

export function downloadDossier(state: GnomonAppState) {
  const now = new Date().toISOString();
  const url = URL.createObjectURL(new Blob([buildDossier(state, now)], { type: "text/html;charset=utf-8" }));
  const link = document.createElement("a");
  link.href = url;
  link.download = "GNOMON-dossier-" + now.replace(/[:.]/g, "-") + ".html";
  link.click();
  setTimeout(() => URL.revokeObjectURL(url), 1000);
}
