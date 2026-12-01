"""Parse and maintain UTF-8 memory blocks with precise diagnostics."""

import re
from datetime import datetime, timezone
from pathlib import Path
from uuid import uuid4

from orchestrator.integrations.devpulse_client import atomic_write
from orchestrator.state.event_store import _replace_file

ACTIVE = ("AGENTS.md", "KEY.md", "USER.md", "MEMORY.md")
INDEXED = ("KEY.md", "MEMORY.md")
ARCHIVES = tuple(name.replace(".md", "-archive.md") for name in ACTIVE)
HEADER = re.compile(
    r"§ id:([A-Za-z0-9_-]{1,100}) \| ts:(\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2})"
    r" \| scope:(global|local_only) \| tags:([^§|]*) §"
)
TAG = re.compile(r"[\w-]{1,64}")
END = "§ end §"


def tags_list(value):
    items = [item.strip() for item in (value.split(",") if isinstance(value, str) else value)]
    items = [item for item in items if item]
    if any(not TAG.fullmatch(item) for item in items):
        raise ValueError("Invalid memory tag")
    return list(dict.fromkeys(items))


def parse_memory_text(text):
    entries, seen = [], set()
    current = None
    content = []
    for number, line in enumerate(text.splitlines(), 1):
        if current is None:
            if not line.strip():
                continue
            match = HEADER.fullmatch(line)
            if not match:
                raise ValueError(f"Line {number}: invalid memory header")
            identifier, stamp, scope, tags = match.groups()
            try:
                datetime.strptime(stamp, "%Y-%m-%d %H:%M:%S")
                tags = tags_list(tags)
            except ValueError as error:
                raise ValueError(f"Line {number}: invalid timestamp or tags") from error
            if identifier in seen:
                raise ValueError(f"Line {number}: duplicate memory id {identifier}")
            seen.add(identifier)
            current = {"id": identifier, "ts": stamp, "scope": scope, "tags": tags, "line": number}
        elif line == END:
            body = "\n".join(content).strip()
            if not body:
                raise ValueError(f"Line {number}: empty memory block")
            entries.append(dict(current, content=body))
            current, content = None, []
        elif line.lstrip().startswith("§"):
            raise ValueError(f"Line {number}: unexpected delimiter inside block opened on line {current['line']}")
        else:
            content.append(line)
    if current:
        raise ValueError(f"Line {current['line']}: unclosed memory block")
    return entries


def parse_memory_file(path):
    return parse_memory_text(Path(path).read_text(encoding="utf-8"))


def validate_memory_file(path):
    parse_memory_file(path)
    return True


def read_memory(path):
    try:
        return Path(path).read_text(encoding="utf-8")
    except FileNotFoundError:
        return ""


def make_entry(content, tags="", local_only=False, identifier=None):
    now = datetime.now(timezone.utc)
    entry = {
        "id": identifier or f"mem_{now:%Y%m%d}_{uuid4().hex}",
        "ts": now.strftime("%Y-%m-%d %H:%M:%S"),
        "scope": "local_only" if local_only else "global",
        "tags": tags_list(tags),
        "content": content.strip(),
    }
    parse_memory_text(render_entry(entry))
    return entry


def render_entry(entry):
    return (f"§ id:{entry['id']} | ts:{entry['ts']} | scope:{entry['scope']} | "
            f"tags:{','.join(entry['tags'])} §\n{entry['content']}\n{END}\n")


def save_memory_text(path, text):
    parse_memory_text(text)
    atomic_write(Path(path), text.encode("utf-8"))


def append_text(text, entry):
    return text.rstrip() + ("\n\n" if text.strip() else "") + render_entry(entry)


def append_memory_entry(path, content, *, tags="", local_only=False):
    entry = make_entry(content, tags, local_only)
    save_memory_text(path, append_text(read_memory(path), entry))
    return entry


def archive_text(source, archived, identifier):
    entries = parse_memory_text(source)
    parse_memory_text(archived)
    found = next((entry for entry in entries if entry["id"] == identifier), None)
    if found is None:
        raise LookupError("Memory entry not found")
    return ("\n".join(render_entry(entry) for entry in entries if entry["id"] != identifier),
            append_text(archived, found), found)


def archive_memory_entry(path, identifier):
    path = Path(path)
    archive = path.with_name(f"{path.stem}-archive.md")
    original = read_memory(path)
    source, archived, entry = archive_text(original, read_memory(archive), identifier)
    parse_memory_text(archived)
    save_memory_text(path, source)
    try:
        save_memory_text(archive, archived)
    except OSError:
        _replace_file(path, original.encode("utf-8"))
        raise
    return entry
