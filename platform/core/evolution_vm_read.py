"""Read-only VMware snapshot tree helpers for the radar baseline probe."""
from collections import Counter
import os
import re

from .service import APIError

def decode(raw):
    if not raw:
        return ""
    if raw.startswith((b"\xff\xfe", b"\xfe\xff")):
        return raw.decode("utf-16", errors="replace")
    if raw[:8:2].count(0) >= 3 or raw[1:8:2].count(0) >= 3:
        encoding = "utf-16-be" if raw[0] == 0 else "utf-16-le"
        return raw.decode(encoding, errors="replace")
    try:
        return raw.decode("utf-8-sig")
    except UnicodeDecodeError:
        return raw.decode("mbcs" if os.name == "nt" else "gb18030", errors="replace")


def counted_lines(output, header):
    lines = [line for line in output.splitlines() if line.strip()]
    match = re.fullmatch(re.escape(header) + r"\s*:\s*(\d+)", lines[0].strip()) if lines else None
    if not match or int(match[1]) != len(lines) - 1:
        raise APIError(502, "INVALID_VM_MANAGER_RESPONSE", header)
    return lines[1:]


def parse_tree(output):
    """Normalize tab and space indentation using each node's nearest parent."""
    rows = []
    stack = []
    for line in counted_lines(output, "Total snapshots"):
        expanded = line.expandtabs(8)
        indent = len(expanded) - len(expanded.lstrip())
        name = line.strip()
        while stack and stack[-1][0] >= indent:
            stack.pop()
        row = {"name": name, "depth": len(stack),
               "path": [item[1]["name"] for item in stack] + [name],
               "parent": stack[-1][1]["index"] if stack else None,
               "index": len(rows), "current": False, "uid": None, "restorable": False}
        rows.append(row)
        stack.append((indent, row))
    return rows


def metadata(vmx, rows):
    """Use VMSD only to annotate the live tree and require an unambiguous match."""
    path = vmx.with_suffix(".vmsd")
    fields = dict(re.findall(r'^([^\s=]+)\s*=\s*"([^\r\n]*)"\s*$', decode(path.read_bytes()), re.M))
    entries = {}
    for key, value in fields.items():
        match = re.fullmatch(r"snapshot(\d+)\.(uid|parent|displayName)", key)
        if match:
            entries.setdefault(match[1], {})[match[2]] = value
    if len(entries) != len(rows):
        raise ValueError("VMSD and vmrun counts differ")
    by_path = {}
    expected = Counter(tuple(row["path"]) for row in rows)
    by_uid = {entry["uid"]: entry for entry in entries.values()}
    if len(by_uid) != len(entries):
        raise ValueError("VMSD has duplicate snapshot UIDs")
    for entry in entries.values():
        branch = []
        visited = set()
        node = entry
        while node:
            uid = node["uid"]
            if uid in visited:
                raise ValueError("VMSD has a parent cycle")
            visited.add(uid)
            branch.append(node["displayName"])
            parent = node.get("parent")
            node = by_uid[parent] if parent not in (None, "", "0") else None
        by_path.setdefault(tuple(reversed(branch)), []).append(entry["uid"])
    if expected != Counter({key: len(ids) for key, ids in by_path.items()}):
        raise ValueError("VMSD and vmrun trees differ")
    current = fields.get("snapshot.current")
    if current not in by_uid:
        if not rows and current in (None, "", "0"):
            return None
        raise ValueError("VMSD current snapshot UID is missing")
    for row in rows:
        ids = by_path[tuple(row["path"])]
        if len(ids) == 1:
            row["uid"] = ids[0]
            row["current"] = ids[0] == current
    if sum(row["current"] for row in rows) != 1:
        raise ValueError("Current snapshot path is ambiguous")
    return current
