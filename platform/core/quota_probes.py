"""Bounded, read-only quota probes. Only typed quota fields leave this module."""

from dataclasses import dataclass
from datetime import datetime, timedelta
from heapq import nlargest
import json
import os
from pathlib import Path
import re
import stat

from .quota_router import checked_quota_path, coerce_pct, parse_quota_output, parse_timestamp


MAX_TAIL_BYTES = 1024 * 1024
MAX_DIRECTORY_ENTRIES = 4096
MAX_FILES = 6
MAX_AGE = timedelta(days=7)
CLOCK_TOLERANCE = timedelta(minutes=2)
CODEX_WINDOWS = {300: "5h", 10080: "weekly"}
AG_QUOTA_FILES = ("quota.json", "quota_cache.json", "quota-cache.json", "quota_state.json", "state.json")
AG_ROOTS = (".antigravity", ".gemini/antigravity", ".gemini/antigravity-ide", ".config/antigravity")
AG_LOG = re.compile(r"(?:quota|rate[-_]?limit|antigravity|main|renderer|server|language_server).*\.(?:log|jsonl)$", re.I)
AG_MARKER = re.compile(rb"\b(?:quota|rate[ _-]?limit(?:ed)?|resource_exhausted|remaining_pct|remainingFraction)\b", re.I)
LOG_TIME = re.compile(r"^\[?(\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|[+-]\d{2}:\d{2})?)")


@dataclass(frozen=True)
class QuotaSample:
    observed_at: datetime
    remaining_pct: float | None
    reset_at: datetime | None
    rate_limited: bool = False


def safe_timestamp(value):
    try:
        return parse_timestamp(value)
    except (ValueError, TypeError, OverflowError, OSError):
        return None


def safe_pct(value):
    try:
        return coerce_pct(value)
    except (ValueError, OverflowError):
        return None


def fresh_time(value, now):
    dt = safe_timestamp(value)
    return dt if dt and now - MAX_AGE <= dt <= now + CLOCK_TOLERANCE else None


def quota_sample(fields, observed_at, now, *, codex=False):
    if not isinstance(fields, dict) or observed_at is None:
        return None
    reset_keys = ("resets_at", "reset_at", "resetTime", "cooldown_until")
    reset = next((safe_timestamp(fields[key]) for key in reset_keys if key in fields), None)
    if reset is not None and reset <= now:
        return None
    # A malformed reset cannot establish that the associated percentage is current.
    if reset is None and any(fields.get(key) not in (None, "") for key in reset_keys):
        return None
    pct = next((safe_pct(fields[key]) for key in ("remaining_pct", "remaining_percent", "quota_pct")
                if key in fields), None)
    if pct is None and codex:
        used = safe_pct(fields.get("used_percent", fields.get("used_pct")))
        pct = round(100.0 - used, 2) if used is not None else None
    if pct is None and not codex:
        fraction = safe_pct(fields.get("remainingFraction"))
        if fraction is not None and fraction <= 1:
            pct = safe_pct(fields["remainingFraction"] * 100)
    limited = fields.get("rate_limited") is True
    if pct is None and reset is None and not limited:
        return None
    return QuotaSample(observed_at, pct, reset, limited)


def _plain_entries(root, *, date_tree=False, depth=0, budget=None):
    """Enumerate regular files without traversing links or arbitrary trees."""
    budget = [MAX_DIRECTORY_ENTRIES] if budget is None else budget
    try:
        with os.scandir(checked_quota_path(root)) as entries:
            directories = []
            for entry in entries:
                if budget[0] <= 0:
                    break
                budget[0] -= 1
                try:
                    info = entry.stat(follow_symlinks=False)
                except OSError:
                    continue
                if getattr(info, "st_file_attributes", 0) & 0x400:
                    continue
                if stat.S_ISREG(info.st_mode):
                    yield Path(entry.path), info.st_mtime_ns
                elif stat.S_ISDIR(info.st_mode) and depth < 3:
                    if not date_tree or re.fullmatch(r"\d{4}" if depth == 0 else r"\d{2}", entry.name):
                        directories.append(entry.name)
    except (OSError, ValueError):
        return
    for name in sorted(directories, reverse=True):
        if budget[0] <= 0:
            break
        yield from _plain_entries(Path(root) / name, date_tree=date_tree, depth=depth + 1, budget=budget)


def _tail_lines(path):
    """Take one append-only snapshot and ignore partial boundary records."""
    try:
        path = checked_quota_path(path)
        if not stat.S_ISREG(path.lstat().st_mode):
            return
        with path.open("rb") as stream:
            end = os.fstat(stream.fileno()).st_size
            start = max(0, end - MAX_TAIL_BYTES)
            stream.seek(start)
            raw = stream.read(end - start)
    except (OSError, ValueError):
        return
    lines = raw.split(b"\n")
    yield from reversed(lines[bool(start):-1])


def _json_object(raw):
    try:
        value = json.loads(raw)
        return value if isinstance(value, dict) else {}
    except (ValueError, RecursionError):
        return {}


def codex_session_windows(root, now):
    files = nlargest(MAX_FILES, ((mtime, path) for path, mtime in _plain_entries(root, date_tree=True)
                                 if path.suffix.lower() == ".jsonl"))
    windows = {}
    for _, path in files:
        for line in _tail_lines(path):
            if b'"rate_limits"' not in line or b'"token_count"' not in line:
                continue
            event = _json_object(line)
            payload = event.get("payload")
            if event.get("type") != "event_msg" or not isinstance(payload, dict) or payload.get("type") != "token_count":
                continue
            observed = fresh_time(event.get("timestamp"), now)
            limits = payload.get("rate_limits")
            if not observed or not isinstance(limits, dict) or limits.get("limit_id") not in (None, "codex"):
                continue
            for key, fallback in (("primary", 300), ("secondary", 10080), ("5h", 300), ("weekly", 10080)):
                window = limits.get(key)
                if not isinstance(window, dict):
                    continue
                minutes = window.get("window_minutes", window.get("limit_window_minutes", fallback))
                name = CODEX_WINDOWS.get(minutes) if type(minutes) is int else None
                if not name or (name in windows and observed <= windows[name].observed_at):
                    continue
                reading = quota_sample(window, observed, now, codex=True)
                duration = timedelta(minutes=minutes)
                if reading and now - duration <= observed and (
                    reading.reset_at is None or reading.reset_at <= observed + duration + CLOCK_TOLERANCE
                ):
                    windows[name] = reading
    return windows


def antigravity_fields(document):
    """Accept only explicitly named account-quota objects, never arbitrary nested values."""
    for key in ("antigravity_quota", "quota", "quotaInfo"):
        fields = document.get(key)
        if isinstance(fields, dict):
            return fields
    return document


def _antigravity_document(document, now, mtime=None):
    fields = antigravity_fields(document)
    observed = fresh_time(fields.get("updated_at", document.get("updated_at", document.get("reported_at", document.get("timestamp", mtime)))), now)
    return quota_sample(fields, observed, now)


def _quota_log(path, now):
    for raw in _tail_lines(path):
        if not AG_MARKER.search(raw):
            continue
        if raw.lstrip().startswith(b"{"):
            sample = _antigravity_document(_json_object(raw), now)
        else:
            # Relative retries must be anchored to the original event time.
            line = raw.decode("utf-8", errors="replace")
            matched = LOG_TIME.match(line)
            observed = fresh_time(matched[1], now) if matched else None
            if observed is None:
                continue
            parsed = parse_quota_output(line, now=observed, infer_missing=False)
            sample = quota_sample(parsed, observed, now)
        if sample:
            yield sample


def antigravity_host_sample(home, appdata, now, environ):
    # No profile stores, auth databases, or unscoped environment variables are read.
    roots = [home / suffix for suffix in AG_ROOTS]
    if appdata:
        roots.extend(appdata / name for name in ("Antigravity", "Antigravity IDE"))
    samples = []
    for root in roots:
        for folder in (root, root / "cache", root / "state", root / "User" / "globalStorage"):
            for filename in AG_QUOTA_FILES:
                path = folder / filename
                try:
                    path = checked_quota_path(path)
                    info = path.lstat()
                    if not stat.S_ISREG(info.st_mode):
                        continue
                    with path.open("rb") as stream:
                        raw = stream.read(65537)
                    if len(raw) <= 65536:
                        sample = _antigravity_document(_json_object(raw), now, info.st_mtime)
                        if sample:
                            samples.append((sample, "antigravity_local"))
                except (OSError, ValueError):
                    continue
        for folder in (root / "logs", root / "sessions"):
            files = nlargest(MAX_FILES, ((mtime, path) for path, mtime in _plain_entries(folder)
                                         if AG_LOG.fullmatch(path.name) or folder.name == "sessions" and path.suffix == ".jsonl"))
            for _, path in files:
                samples.extend((sample, "antigravity_local") for sample in _quota_log(path, now))

    # A process environment snapshot needs its own observation time or reset deadline.
    raw_pct = environ.get("ANTIGRAVITY_QUOTA_REMAINING_PCT", "")
    reset = safe_timestamp(environ.get("ANTIGRAVITY_QUOTA_RESET_AT"))
    if re.fullmatch(r"\d{1,3}(?:\.\d{1,6})?", raw_pct) and reset and now < reset <= now + MAX_AGE:
        observed_value = environ.get("ANTIGRAVITY_QUOTA_UPDATED_AT")
        observed = fresh_time(observed_value, now) if observed_value else None
        sample = quota_sample({"remaining_pct": float(raw_pct), "reset_at": reset}, observed or now, now)
        if sample and (observed or not observed_value):
            if observed or not samples:
                samples.append((sample, "antigravity_env" if observed is None else "antigravity_env_dated"))
    return max(samples, key=lambda item: item[0].observed_at, default=None)
