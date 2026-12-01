import math
import os
import re
import subprocess
import tempfile
from collections import Counter
from pathlib import Path

from pathspec import GitIgnoreSpec

SKIP = {".git", "node_modules", "dist", "__pycache__", ".venv"}
RULES = {
    "aliyun": r"\bLTAI[A-Za-z0-9]{12,}\b",
    "aws": r"\bAKIA[A-Z0-9]{16}\b",
    "llm": r"\bsk-[A-Za-z0-9_-]{16,}",
    "github": r"\b(?:ghp_|github_pat_)[A-Za-z0-9_]{20,}",
    "private_key": r"-----BEGIN (?:[A-Z0-9]+ )*PRIVATE KEY-----",
    "database_url": r"\b(?:postgres(?:ql)?|mysql|mongodb(?:\+srv)?|redis|mariadb|mssql)://[^:\s/]+:[^@\s]+@[^\s'\"<>]+",
}
RULES = {name: re.compile(pattern) for name, pattern in RULES.items()}
LITERAL = re.compile(r"""[:=]\s*(?:"([^"\r\n]{20,})"|'([^'\r\n]{20,})'|([A-Za-z0-9+/_=-]{20,})(?![\w+/-]))""")
UUID = re.compile(r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}", re.I)
HEX = re.compile(r"[0-9a-f]+", re.I)


def git(root, *args, binary=False):
    options = {} if binary else {"encoding": "utf-8", "errors": "replace"}
    return subprocess.run(["git", "-C", str(root), *args], check=True,
                          capture_output=True, timeout=30, **options).stdout


def scan(root: Path, staged=False):
    if not root.is_dir():
        raise ValueError("Scan directory does not exist")
    root = root.resolve()
    ignore_path = root / ".shipgateignore"
    if staged:
        prefix = git(root, "rev-parse", "--show-prefix").rstrip("\r\n")
        names = git(root, "diff", "--cached", "--name-only", "--diff-filter=ACMR",
                    "--relative", "-z", "--", ".").split("\0")
        indexed_ignore = git(root, "ls-files", "--", ".shipgateignore")
        ignore = git(root, "show", f":{prefix}.shipgateignore") if indexed_ignore else ""
        candidates = (Path(name) for name in names if name)
    else:
        ignore = ignore_path.read_text(encoding="utf-8") if ignore_path.is_file() else ""
        candidates = (
            (Path(folder) / name).relative_to(root)
            for folder, directories, files in os.walk(root)
            for name in prune_and_list(directories, files)
        )
    spec = GitIgnoreSpec.from_lines(ignore.splitlines())
    findings = []
    for relative in sorted(candidates):
        path = root / relative
        if SKIP.intersection(relative.parts) or path.suffix == ".lock" or spec.match_file(relative.as_posix()):
            continue
        if staged:
            data = git(root, "show", f":{prefix}{relative.as_posix()}", binary=True)
        else:
            if path.is_symlink() or not path.is_file():
                continue
            data = path.read_bytes()
        if b"\0" in data[:8192]:
            continue
        for number, line in enumerate(data.decode("utf-8", errors="replace").splitlines(), 1):
            for rule, value in inspect_line(line):
                findings.append(dict(file=relative.as_posix(), line=number, rule_type=rule,
                                     entropy=round(entropy(value), 3),
                                     snippet=f"{value[:4]}****{value[-4:]}"))
    return {"findings": findings}


def prune_and_list(directories, files):
    directories[:] = [name for name in directories if name not in SKIP]
    return files


def entropy(value):
    return -sum((n / len(value)) * math.log2(n / len(value)) for n in Counter(value).values())


def inspect_line(line):
    known = [(match.span(), rule, match.group()) for rule, pattern in RULES.items()
             for match in pattern.finditer(line)]
    for _, rule, value in known:
        yield rule, value
    if line.lstrip().startswith(("#", "//", "*", "<!--")) and re.search(r"\b(?:sha(?:1|[-_ ]?(?:256|512))|checksum)\b", line, re.I):
        return
    for match in LITERAL.finditer(line):
        group = match.lastindex
        value = match[group]
        start, end = match.span(group)
        if any(start < stop and end > begin for (begin, stop), _, _ in known):
            continue
        if UUID.fullmatch(value) or value.lower().startswith(("http://", "https://")):
            continue
        if re.search(r"placeholder|example", value, re.I):
            continue
        if entropy(value) > (3.5 if HEX.fullmatch(value) else 4.5):
            yield "high_entropy", value


def install_hook(repo: Path):
    hooks = Path(git(repo, "rev-parse", "--path-format=absolute", "--git-path", "hooks").strip())
    hooks.mkdir(parents=True, exist_ok=True)
    hook = hooks / "pre-commit"
    script = '#!/usr/bin/env sh\nexec shipgate scan . --staged\n'
    backup = None
    if hook.exists() and hook.read_text(encoding="utf-8", errors="replace") != script:
        with tempfile.NamedTemporaryFile(dir=hooks, prefix="pre-commit.backup.", delete=False) as file:
            file.write(hook.read_bytes())
            backup = Path(file.name)
        backup.chmod(hook.stat().st_mode)
    hook.write_text(script, encoding="utf-8", newline="\n")
    hook.chmod(hook.stat().st_mode | 0o111)
    return {"hook": str(hook), "backup": str(backup) if backup else None}
