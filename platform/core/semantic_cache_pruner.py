"""Offline log compaction retained from the reviewed GrokBot draft."""
from __future__ import annotations
import hashlib
import math
import re
from dataclasses import dataclass
from typing import Any, Dict, List, Tuple

TIMESTAMP_RE = re.compile(
    r"(?:"
    r"\d{4}[-/]\d{1,2}[-/]\d{1,2}[ T]\d{1,2}:\d{2}:\d{2}(?:[.,]\d+)?(?:Z|[+-]\d{2}:?\d{2})?"
    r"|\b\d{1,2}:\d{2}:\d{2}(?:[.,]\d{3,9})?\b"
    r"|\[\d{4}-\d{2}-\d{2}[ T]\d{2}:\d{2}:\d{2}(?:[.,]\d+)?\]"
    r")"
)
STACK_FRAME_RE = re.compile(
    r'^\s*(?:File ".*", line \d+, in .*|at [\w$.]+\([\w.:$]+\)|^\s+File ".*", line \d+)'
)
ERROR_ANCHOR_RE = re.compile(
    r"(?i)\b(traceback \(most recent call last\)|exception|error|fatal|critical|"
    r"assertionerror|panic|failed|errno|unhandled)\b"
    r"|错误|异常|失败"
)
def estimate_tokens(text: str) -> int:
    if not text:
        return 0
    latin = re.findall(r"[A-Za-z0-9_]+", text)
    cjk = re.findall(r"[\u4e00-\u9fff]", text)
    other = max(0, len(re.sub(r"[A-Za-z0-9_\u4e00-\u9fff\s]", "", text)))
    return max(1, len(latin) + len(cjk) + (other // 2))


@dataclass
class PruneStats:
    original_chars: int
    pruned_chars: int
    original_tokens: int
    pruned_tokens: int
    ratio: float
    saved_tokens: int
    notes: List[str]

    def as_dict(self) -> Dict[str, Any]:
        return {
            "original_chars": self.original_chars,
            "pruned_chars": self.pruned_chars,
            "original_tokens": self.original_tokens,
            "pruned_tokens": self.pruned_tokens,
            "ratio": self.ratio,
            "saved_tokens": self.saved_tokens,
            "compression_pct": round((1.0 - self.ratio) * 100.0, 1),
            "notes": list(self.notes),
        }


def _is_stack_frame(line: str) -> bool:
    stripped = line.strip()
    if STACK_FRAME_RE.match(line):
        return True
    if stripped.startswith("File \"") and ", line " in stripped:
        return True
    if stripped.startswith("at ") and "(" in stripped:
        return True
    if re.match(r"^(\s+)(File |at |~|\^)+", line):
        return True
    return False


def prune_log(text: str, target_min: float = 0.50, target_max: float = 0.70) -> Tuple[str, PruneStats]:
    """Fold repeated frames, timestamp floods, blank lines and low-entropy runs.

    Keeps error anchors. target_min/max are retained-token ratios (50–70% kept
    equals 30–50% compression). Returns (pruned_text, stats).
    """
    original_tokens = estimate_tokens(text)
    notes: List[str] = []
    lines = text.replace("\r\n", "\n").replace("\r", "\n").split("\n")

    # 1. Collapse runs of blank lines.
    compact: List[str] = []
    blank_run = 0
    dropped_blank = 0
    for line in lines:
        if not line.strip():
            blank_run += 1
            if blank_run == 1:
                compact.append("")
            else:
                dropped_blank += 1
            continue
        blank_run = 0
        compact.append(line)
    if dropped_blank:
        notes.append("collapsed_blank_lines=%d" % dropped_blank)

    # 2. Replace timestamps in non-anchor lines, keep first occurrence style as <ts>.
    ts_count = 0

    def _ts_sub(match: re.Match) -> str:
        nonlocal ts_count
        ts_count += 1
        return "<ts>"

    stamped: List[str] = []
    for line in compact:
        if ERROR_ANCHOR_RE.search(line):
            stamped.append(line)
        else:
            stamped.append(TIMESTAMP_RE.sub(_ts_sub, line))
    if ts_count:
        notes.append("folded_timestamps=%d" % ts_count)

    # 3. Fold consecutive identical (or identical-after-ts-fold) lines / stack frames.
    folded: List[str] = []
    index = 0
    folded_repeats = 0
    while index < len(stamped):
        line = stamped[index]
        run = 1
        while index + run < len(stamped) and stamped[index + run] == line:
            run += 1
        if run >= 3 or (run >= 2 and _is_stack_frame(line)):
            folded.append(line)
            if run > 1:
                folded.append("  ... repeated %d times" % run)
            folded_repeats += run - 1
            index += run
            continue
        folded.append(line)
        index += 1
    if folded_repeats:
        notes.append("folded_repeated_lines=%d" % folded_repeats)

    # 4. Low-entropy adjacent almost-duplicates (same after stripping digits / ts).
    def _fingerprint(line: str) -> str:
        return re.sub(r"\d+", "0", TIMESTAMP_RE.sub("<ts>", line.strip()))

    deduped: List[str] = []
    low_entropy = 0
    last_fp = None
    run_fp = 0
    for line in folded:
        fp = _fingerprint(line)
        if fp and fp == last_fp and not ERROR_ANCHOR_RE.search(line):
            run_fp += 1
            if run_fp <= 1:
                continue
            low_entropy += 1
            continue
        last_fp = fp
        run_fp = 0
        deduped.append(line)
    if low_entropy:
        notes.append("dropped_low_entropy=%d" % low_entropy)

    pruned = "\n".join(deduped).strip("\n") + ("\n" if text.endswith("\n") and deduped else "")
    pruned_tokens = estimate_tokens(pruned)
    # Keep at least the anchors if we over-pruned an already-short text.
    if original_tokens and pruned_tokens == 0:
        pruned = text
        pruned_tokens = original_tokens
    ratio = (pruned_tokens / original_tokens) if original_tokens else 1.0
    stats = PruneStats(
        original_chars=len(text),
        pruned_chars=len(pruned),
        original_tokens=original_tokens,
        pruned_tokens=pruned_tokens,
        ratio=ratio,
        saved_tokens=max(0, original_tokens - pruned_tokens),
        notes=notes,
    )
    return pruned, stats
