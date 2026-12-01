"""Prepare, validate and export local code changes in a private Git worktree."""

from contextlib import contextmanager
import ctypes
from hashlib import sha256
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
from tempfile import TemporaryDirectory, TemporaryFile

from .ai_project_memory import _sensitive_path
from .quota_router import checked_quota_path
from .service import APIError
from .studio_context import prune_context
from .studio_knowledge import project_relative
from .studio_security import contains_sensitive_content
from .studio_storage import read_plain


TOOL_ROOT = Path(r"${STUDIO_ROOT}\tools")
_SYMBOL = re.compile(r"[A-Za-z_][A-Za-z0-9_]{0,63}")
_SKILL = re.compile(r"[a-z][a-z0-9-]{0,47}")
_SOURCE = frozenset({".py", ".json", ".js", ".jsx", ".ts", ".tsx", ".md", ".txt", ".toml", ".css", ".html", ".sql"})
_EDITABLE = frozenset({".py", ".json", ".js", ".jsx", ".ts", ".tsx", ".md", ".txt"})
_SKIP = frozenset({"node_modules", "__pycache__", "venv", "logs", "secrets", "credentials", "dist", "build"})
_PY_CHECK = (
    "import pathlib,sys; "
    "[compile(pathlib.Path(p).read_bytes(), p, 'exec', dont_inherit=True) for p in sys.argv[1:]]"
)


def _environment(work):
    if os.name == "nt":
        system = os.environ.get("SystemRoot", r"${WINDIR}")
        base = {"SystemRoot": system, "WINDIR": system, "PATH": str(Path(system) / "System32")}
    else:
        base = {"PATH": "/usr/bin:/bin", "LANG": "C.UTF-8"}
    return {
        **base, "TMP": str(work), "TEMP": str(work), "TMPDIR": str(work),
        "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": os.devnull, "GIT_TERMINAL_PROMPT": "0",
        "GIT_ALLOW_PROTOCOL": "", "GIT_OPTIONAL_LOCKS": "0", "UV_CACHE_DIR": str(work / "uv-cache"),
        "UV_PYTHON_DOWNLOADS": "never", "UV_OFFLINE": "1",
    }


def _run(binary, args, cwd, *, ok=(0,), limit=96 * 1024):
    try:
        with TemporaryFile() as output:
            result = subprocess.run(
                [str(binary), *map(str, args)], cwd=cwd, env=_environment(cwd.parent),
                stdin=subprocess.DEVNULL, stdout=output, stderr=subprocess.DEVNULL, timeout=15,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
            output.seek(0)
            raw = output.read(limit + 1)
        if result.returncode not in ok or len(raw) > limit:
            raise APIError(409, "STUDIO_BACKGROUND_CHECK_FAILED")
        return raw.decode("utf-8")
    except (OSError, ValueError, subprocess.SubprocessError):
        raise APIError(503, "STUDIO_TOOL_UNAVAILABLE") from None


def _relative_match(name):
    return project_relative(name.replace("\\", "/").removeprefix("./"))


class StudioTools:
    def __init__(self, root=TOOL_ROOT):
        self.root = checked_quota_path(root)

    def run(self, name, args, cwd, **kwargs):
        names = {
            "rg": ("rg",), "fd": ("fd",), "sg": ("ast-grep", "sg"),
            "duckdb": ("duckdb",), "uv": ("uv", "uv/uv"),
        }
        for relative in names[name]:
            file = checked_quota_path(self.root / (relative + (".exe" if os.name == "nt" else "")))
            if file.is_file():
                return _run(file, args, cwd, **kwargs)
        raise APIError(503, "STUDIO_TOOL_UNAVAILABLE")

    def context(self, work, tools, symbol, forbidden):
        result = {}
        rows = []
        if "fd" in tools:
            out = self.run("fd", ["--type", "f", "--max-results", "40", "--color", "never"], work)
            result["files"] = out.splitlines()
        if "rg" in tools:
            out = self.run("rg", ["--no-config", "--fixed-strings", "--json", "--max-count", "3",
                                  "--max-columns", "400", "--", symbol, "."], work, ok=(0, 1))
            for entry in map(json.loads, out.splitlines()):
                if entry["type"] == "match":
                    item = entry["data"]
                    rows.append((_relative_match(item["path"]["text"]), item["line_number"], "text"))
        if "sg" in tools:
            out = self.run("sg", ["run", "--lang", "python", "--json=compact", "--threads", "1",
                                  "--pattern", f"{symbol}($$$ARGS)", "."], work, ok=(0, 1))
            for entry in json.loads(out or "[]"):
                rows.append((_relative_match(entry["file"]), entry["range"]["start"]["line"] + 1, "syntax"))
        if "duckdb" in tools:
            values = ",".join(f"('{path.replace(chr(39), chr(39)*2)}',{line},'{kind}')" for path, line, kind in rows[:120])
            if values:
                sql = ("SET enable_external_access=false; "
                       "SELECT path, min(line) AS first_line, count(DISTINCT kind) AS channels "
                       f"FROM (VALUES {values}) AS hits(path,line,kind) "
                       "GROUP BY path ORDER BY channels DESC, path LIMIT 15")
                result["matches"] = self.run("duckdb", ["-no-init", "-no-stdin", "-csv", ":memory:", "-c", sql], work)
        elif rows:
            result["matches"] = rows[:24]
        if contains_sensitive_content(result, forbidden=forbidden):
            raise APIError(400, "STUDIO_SECRET_DETECTED")
        return result

    def check(self, work, files):
        python_files = [p for p in files if p.endswith(".py")]
        if python_files:
            self.run("uv", ["run", "--offline", "--no-config", "--no-project", "--no-env-file",
                            "--no-python-downloads", "--python", sys.executable, "--",
                            sys.executable, "-I", "-B", "-c", _PY_CHECK, *python_files], work)
        for name in files:
            path = work / name
            if name.endswith(".json"):
                json.loads(read_plain(path, 96 * 1024))
            if path.suffix in (".js", ".jsx", ".ts", ".tsx"):
                language = {"js": "javascript", "jsx": "jsx", "ts": "typescript", "tsx": "tsx"}[path.suffix[1:]]
                out = self.run("sg", ["run", "--kind", "ERROR", "--lang", language, "--json=compact", "--", name],
                               work, ok=(0, 1))
                if json.loads(out or "[]"):
                    raise APIError(409, "STUDIO_BACKGROUND_CHECK_FAILED")


def discover_skills(project):
    candidates = [project / "SKILL.md"]
    for parent in (project / "skills", project / ".agents" / "skills"):
        directory = checked_quota_path(parent)
        if directory.is_dir():
            candidates.extend(path / "SKILL.md" for path in sorted(directory.iterdir())[:48] if _SKILL.fullmatch(path.name))
    result = {}
    for path in candidates:
        if not path.exists():
            continue
        raw = read_plain(path, 16 * 1024).decode("utf-8")
        if not raw.startswith("---\n") and not raw.startswith("---\r\n"):
            continue
        frontmatter, boundary, body = raw.replace("\r\n", "\n")[4:].partition("\n---\n")
        fields = dict((key.strip(), value.strip()) for line in frontmatter.splitlines()
                      for key, sep, value in [line.partition(":")] if sep)
        name = fields.get("name", "")
        tools = fields.get("tools", "").strip("[]")
        commands = frozenset(word.strip() for word in tools.split(",") if word.strip())
        if boundary and _SKILL.fullmatch(name) and commands <= {"fd", "rg", "sg", "duckdb", "uv"}:
            if name in result:
                raise APIError(409, "STUDIO_SKILL_INVALID")
            result[name] = (fields.get("description", "")[:240], path, commands)
    return result


def selected_skill(project, name, forbidden):
    description, path, tools = discover_skills(project).get(name, ("", None, ()))
    if path is None:
        raise APIError(404, "STUDIO_SKILL_NOT_FOUND")
    raw = read_plain(path, 16 * 1024).decode("utf-8-sig")
    if contains_sensitive_content((description, raw), forbidden=forbidden):
        raise APIError(400, "STUDIO_SECRET_DETECTED")
    return prune_context(raw, 320)[0], tools


def _git(work, *args):
    exe = shutil.which("git")
    if not exe or Path(exe).resolve().is_relative_to(work.parent):
        raise APIError(503, "STUDIO_TOOL_UNAVAILABLE")
    return _run(Path(exe).resolve(), [
        "-c", "core.hooksPath=" + os.devnull, "-c", "core.fsmonitor=false", "-c", "core.longpaths=true",
        "-c", "core.autocrlf=false", "-c", "core.whitespace=trailing-space,space-before-tab,cr-at-eol",
        "-c", "user.name=Studio", "-c", "user.email=studio@local.invalid", *args,
    ], work)


def snapshot_project(project, dest, forbidden):
    copied = {}
    total = 0

    def fail_walk(error):
        raise error

    for current, dirs, files in os.walk(project, followlinks=False, onerror=fail_walk):
        folder = checked_quota_path(current)
        dirs[:] = sorted(d for d in dirs if not d.startswith(".") and d.casefold() not in _SKIP)
        for name in sorted(files):
            source = folder / name
            if source.suffix.casefold() not in _SOURCE or name.startswith("."):
                continue
            relative = source.relative_to(project).as_posix()
            if _sensitive_path(relative):
                continue
            project_relative(relative)
            raw = read_plain(source, 256 * 1024)
            total += len(raw)
            if len(copied) >= 400 or total > 8 * 1024 * 1024:
                raise APIError(409, "STUDIO_PROJECT_LIMIT")
            text = raw.decode("utf-8-sig")
            if contains_sensitive_content((relative, text), forbidden=forbidden):
                raise APIError(400, "STUDIO_SECRET_DETECTED")
            target = dest / relative
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(raw)
            copied[relative] = sha256(raw).hexdigest()
    return copied


def verify_source_files(project, hashes, files):
    for name in files:
        try:
            current = sha256(read_plain(project / name, 256 * 1024)).hexdigest()
        except FileNotFoundError:
            current = None
        except (OSError, ValueError):
            raise APIError(409, "STUDIO_PROJECT_CHANGED") from None
        if current != hashes.get(name):
            raise APIError(409, "STUDIO_PROJECT_CHANGED")


@contextmanager
def shadow_worktree(project, parent, forbidden=()):
    project = checked_quota_path(project)
    parent = checked_quota_path(parent)
    parent.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(prefix=".task-", dir=parent) as temp:
        area = checked_quota_path(temp)
        if area.parent != parent:
            raise APIError(403, "FORBIDDEN")
        if os.name == "nt" and not ctypes.windll.kernel32.SetFileAttributesW(str(area), 2):
            raise APIError(503, "STUDIO_SHADOW_UNAVAILABLE")
        seed, work = area / "seed", area / "worktree"
        seed.mkdir()
        hashes = snapshot_project(project, seed, forbidden)
        _git(seed, "init", "--template=")
        _git(seed, "add", "-A", "--")
        _git(seed, "commit", "--allow-empty", "--no-gpg-sign", "-m", "Isolated source snapshot")
        _git(seed, "worktree", "add", "--detach", str(work), "HEAD")
        yield work, hashes


def validate_and_diff(work, hashes, edits, tools, *, forbidden=()):
    if not isinstance(edits, list) or not 1 <= len(edits) <= 6:
        raise APIError(409, "STUDIO_BACKGROUND_INVALID_EDIT")
    changed = set()
    for edit in edits:
        if not isinstance(edit, dict) or set(edit) != {"path", "old", "new"}:
            raise APIError(409, "STUDIO_BACKGROUND_INVALID_EDIT")
        name = project_relative(edit["path"])
        old, new = edit["old"], edit["new"]
        path = checked_quota_path(work / name)
        if (path.suffix not in _EDITABLE or name in changed or not isinstance(new, str)
                or len(new) > 8000 or contains_sensitive_content(edit, forbidden=forbidden)):
            raise APIError(409, "STUDIO_BACKGROUND_INVALID_EDIT")
        if old is None and name not in hashes and not path.exists():
            content = new
        else:
            before = read_plain(path, 96 * 1024)
            current = before.decode("utf-8")
            if (not isinstance(old, str) or not old or old == new or current.count(old) != 1
                    or sha256(before).hexdigest() != hashes.get(name)):
                raise APIError(409, "STUDIO_BACKGROUND_INVALID_EDIT")
            content = current.replace(old, new, 1)
        if contains_sensitive_content(content, forbidden=forbidden):
            raise APIError(400, "STUDIO_SECRET_DETECTED")
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(content.encode("utf-8"))
        changed.add(name)
    tools.check(work, sorted(changed))
    _git(work, "add", "--", *sorted(changed))
    _git(work, "diff", "--cached", "--check")
    patch = _git(work, "diff", "--cached", "--no-ext-diff", "--no-textconv", "--no-renames", "--")
    if not patch or len(patch) > 16_000 or contains_sensitive_content(patch, forbidden=forbidden):
        raise APIError(409, "STUDIO_BACKGROUND_CHECK_FAILED")
    return {"patch": patch, "files": sorted(changed)}
