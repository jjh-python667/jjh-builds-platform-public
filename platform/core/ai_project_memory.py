"""Bounded project memory and read-only Git context for the local AI console."""

from contextlib import ExitStack, contextmanager
from hashlib import sha256
from itertools import islice
import os
from pathlib import Path
import re
import shutil
import stat
import subprocess
from threading import Thread
from time import time
from uuid import uuid4

from .service import APIError
from .vm_handoff import read_note, write_note


RULES = "PROJECT_RULES.md"
TASKS = "TASKS.md"
HANDOFF = "HANDOFF.md"
MAX_MARKDOWN_BYTES = 16 * 1024
DIFF_LIMIT = 12_000
GIT_TIMEOUT = 5

TEMPLATES = {
    RULES: (
        "# 项目规范\n\n"
        "- VirtualBox Z: 是宿主机项目共享盘。先核对项目根目录，再在现有文件上增量开发。\n"
        "- 开工前读 TASKS.md 和 HANDOFF.md，对照当前 Git 状态，保留现有未提交工作。\n"
        "- 如遇锁文件、权限或符号链接问题，先说明原因，避免手动清理 Git 元数据。\n"
        "- 保持登录会话、密钥、代理凭据、依赖缓存和大型构建产物在共享盘外。\n"
        "- 交付前复跑相关检查，交接时写清已完成、待办、下一步和实际测试结果。\n"
    ),
    TASKS: "# 施工清单\n\n## 目标\n\n待填写。\n\n## 待办\n\n- [ ] 确认范围与验收方式。\n\n## 验收\n\n记录测试命令和结果。\n",
    HANDOFF: "# 最新交接\n\n已完成：待填写。\n待办：待填写。\n下一步：先核对施工清单和当前 Git 状态。\n验证：尚未执行。\n",
}

_PRIVATE_KEY = re.compile(
    r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY(?:-----)?[\s\S]*?(?:-----END [A-Z0-9 ]*PRIVATE KEY-----|\Z)",
    re.IGNORECASE,
)
_SECRET_LINE = re.compile(
    r"""(?ix)
    https?://[^\s/@]+:[^\s/@]+@ | (?:socks[45]h?://)[^\s/@]+:[^\s/@]+@
    | \bbearer\s+[^\s"']+
    | \b(?:sk-[a-z0-9_-]{12,}|gh[pousr]_[a-z0-9]{16,}|github_pat_[a-z0-9_]{16,}
             |AKIA[0-9A-Z]{16}|AIza[a-z0-9_-]{25,}|xox[baprs]-[a-z0-9-]{10,}
             |eyJ[a-z0-9_-]{8,}\.[a-z0-9_-]{8,}\.[a-z0-9_-]{8,})
    | \b[\w.-]*(?:api[_ -]?key|access[_ -]?key|password|passwd|secret(?:[_ -]?key)?
           |auth(?:orization)?[_ -]?token|refresh[_ -]?token|access[_ -]?token|client[_ -]?secret|token)
           ["']?\s*[:=]\s*["']?[^\s"',;)}\]]+
    | (?:密钥|密码|口令|令牌)\s*[:：=]\s*["']?[^\s"',;，。]+
    """,
)
_LOCAL_PATH = re.compile(r"""(?i)\b[a-z]:[\\/]+users[\\/]+[^\s"'<>|,;)\]}]+""")
_SENSITIVE_NAMES = {
    ".git", ".ssh", ".gnupg", ".aws", ".npmrc", ".pypirc", ".netrc",
    "secrets", "credentials", "auth.json", "id_rsa", "id_ed25519", "id_dsa",
}
_SENSITIVE_SUFFIXES = {".pem", ".pfx", ".p12", ".key", ".jks", ".kdbx", ".db", ".sqlite", ".sqlite3"}
_UNSAFE_CONFIG = (
    r"^(include|includeif|filter|pager|lfs)\."
    r"|^core\.(worktree|fsmonitor|attributesfile)$|^extensions\.worktreeconfig$"
)


def contains_secret(text):
    return bool(_PRIVATE_KEY.search(text) or _SECRET_LINE.search(text))


def redact_secrets(text):
    text = _PRIVATE_KEY.sub("[私钥内容已省略]", text)
    pieces = []
    cursor = 0
    for match in _SECRET_LINE.finditer(text):
        start = text.rfind("\n", 0, match.start()) + 1
        end = text.find("\n", match.end())
        if start >= cursor:
            pieces.extend((text[cursor:start], "[凭据内容已省略]"))
        cursor = len(text) if end < 0 else end
    pieces.append(text[cursor:])
    return "".join(pieces)


def redact_local_paths(text):
    return _LOCAL_PATH.sub("[本机用户目录]", text)


def _plain(info, directory=False):
    mode = stat.S_ISDIR if directory else stat.S_ISREG
    return (mode(info.st_mode)
            and not getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
            and (directory or info.st_nlink == 1))


def _identity(info):
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns


def _safe_relative(value):
    if not value or len(value) > 512 or ":" in value or "\\" in value:
        return False
    parts = value.rstrip("/").split("/")
    if any(part in ("", ".", "..") or not part.isprintable() for part in parts):
        return False
    return not contains_secret(value)


def _sensitive_path(value):
    parts = value.lower().rstrip("/").split("/")
    return any(part.startswith((".env", ".ai_secrets", "secrets.", "credentials."))
               or part in _SENSITIVE_NAMES or Path(part).suffix in _SENSITIVE_SUFFIXES for part in parts)


class ProjectMemory:
    def __init__(self, project):
        self.project = Path(project)
        self._root_id = self._checked_root()

    def _checked_root(self):
        project = self.project
        if (not project.is_absolute() or project == project.parent or ".." in project.parts
                or project.anchor.startswith("\\\\")):
            raise APIError(400, "AI_ECO_PROJECT_INVALID")
        try:
            for part in (*reversed(project.parents), project):
                info = part.lstat()
                if not _plain(info, directory=True):
                    raise APIError(409, "AI_ECO_PROJECT_UNSAFE")
        except OSError:
            raise APIError(409, "AI_ECO_PROJECT_UNSAFE") from None
        return info.st_dev, info.st_ino

    def _verify_root(self):
        if self._checked_root() != self._root_id:
            raise APIError(409, "AI_ECO_PROJECT_CHANGED")

    def _record(self, filename):
        self._verify_root()
        if filename == HANDOFF:
            result = read_note(self.project)
            content = result["content"]
            if (contains_secret(content)
                    or any(not char.isprintable() and char not in "\r\n\t" for char in content)):
                raise APIError(409, "AI_ECO_MEMORY_UNSAFE")
            self._verify_root()
            return result
        path = self.project / filename
        try:
            first = path.lstat()
        except FileNotFoundError:
            self._verify_root()
            return {"exists": False, "content": "", "revision": "", "updated_at": None, "stale": True}
        except OSError:
            raise APIError(409, "AI_ECO_MEMORY_UNSAFE") from None
        try:
            if not _plain(first) or first.st_size > MAX_MARKDOWN_BYTES:
                raise APIError(409, "AI_ECO_MEMORY_UNSAFE")
            with path.open("rb") as stream:
                opened = os.fstat(stream.fileno())
                if not _plain(opened) or _identity(opened) != _identity(first):
                    raise APIError(409, "AI_ECO_MEMORY_CHANGED")
                content = stream.read(MAX_MARKDOWN_BYTES + 1)
                if len(content) > MAX_MARKDOWN_BYTES or _identity(path.lstat()) != _identity(opened):
                    raise APIError(409, "AI_ECO_MEMORY_CHANGED")
            text = content.decode("utf-8-sig")
        except (UnicodeError, OSError):
            raise APIError(409, "AI_ECO_MEMORY_UNSAFE") from None
        self._verify_root()
        if ("\0" in text or contains_secret(text)
                or any(not char.isprintable() and char not in "\r\n\t" for char in text)):
            raise APIError(409, "AI_ECO_MEMORY_UNSAFE")
        stamp = int(first.st_mtime)
        digest = sha256(str(_identity(first)).encode("ascii") + b"\0" + content).hexdigest()
        return {"exists": True, "content": text, "revision": digest, "updated_at": stamp,
                "stale": not text.strip() or time() - stamp > 30 * 60}

    def read(self):
        return {"files": {filename: self._record(filename) for filename in TEMPLATES}}

    def initialize(self):
        for filename, existing in self.read()["files"].items():
            if not existing["exists"]:
                self._publish(filename, "", TEMPLATES[filename], init=True)
        return self.read()

    def save(self, filename, revision, content):
        if (not isinstance(filename, str) or filename not in TEMPLATES
                or not isinstance(revision, str) or (revision and not re.fullmatch(r"[0-9a-f]{64}", revision))
                or not isinstance(content, str) or len(content) > MAX_MARKDOWN_BYTES):
            raise APIError(400, "AI_ECO_MEMORY_INVALID")
        content = content.replace("\r\n", "\n").strip()
        if (contains_secret(content) or any(not char.isprintable() and char not in "\n\t" for char in content)
                or len(content.encode("utf-8")) >= MAX_MARKDOWN_BYTES
                or (filename == HANDOFF and len(content) > 300)):
            raise APIError(400, "AI_ECO_MEMORY_INVALID")
        self._verify_root()
        if filename == HANDOFF:
            self._record(filename)
            write_note(self.project, revision, content)
        else:
            self._publish(filename, revision, content + ("\n" if content else ""))
        return self._record(filename)

    def _publish(self, filename, revision, content, *, init=False):
        temporary = self.project / (".jjh-ai-memory-" + uuid4().hex + ".tmp")
        path = self.project / filename
        opened = False
        try:
            if self._record(filename)["revision"] != revision:
                if init:
                    return
                raise APIError(409, "AI_ECO_MEMORY_CHANGED")
            with temporary.open("xb") as stream:
                opened = True
                stream.write(content.encode("utf-8"))
                stream.flush()
                os.fsync(stream.fileno())
            if self._record(filename)["revision"] != revision:
                if init:
                    return
                raise APIError(409, "AI_ECO_MEMORY_CHANGED")
            if revision:
                temporary.replace(path)
                opened = False
            elif os.name == "nt":
                temporary.rename(path)
                opened = False
            else:
                # The destination must remain absent even if another writer wins the race.
                os.link(temporary, path)
        except FileExistsError:
            if not init:
                raise APIError(409, "AI_ECO_MEMORY_CHANGED") from None
        except (OSError, UnicodeError):
            raise APIError(409, "AI_ECO_MEMORY_UNWRITABLE") from None
        finally:
            if opened:
                try:
                    self._verify_root()
                    temporary.unlink(missing_ok=True)
                except (OSError, APIError):
                    pass

    def summary(self):
        self._verify_root()
        try:
            with os.scandir(self.project) as entries:
                names = []
                for entry in islice(entries, 128):
                    name = entry.name
                    if name.startswith(".") or _sensitive_path(name) or not _safe_relative(name):
                        continue
                    info = entry.stat(follow_symlinks=False)
                    if _plain(info, directory=True):
                        names.append(name + "/")
                    elif _plain(info):
                        names.append(name)
        except OSError:
            raise APIError(409, "AI_ECO_PROJECT_UNSAFE") from None
        self._verify_root()
        return "\n".join(sorted(names)[:40])[:2_000]

    def _git_root(self):
        self._verify_root()
        git = self.project / ".git"
        try:
            if not _plain(git.lstat(), directory=True):
                raise APIError(409, "AI_ECO_GIT_UNSAFE")
            if not _plain((git / "objects").lstat(), directory=True):
                raise APIError(409, "AI_ECO_GIT_UNSAFE")
            targets = ("config", "config.worktree", "index", "HEAD", "commondir",
                       "gitdir", "objects/info", "objects/info/alternates")
            checked = {}
            for name in targets:
                try:
                    info = (git / name).lstat()
                except FileNotFoundError:
                    continue
                if (not _plain(info, directory=name == "objects/info")
                        or name in ("commondir", "gitdir", "objects/info/alternates")):
                    raise APIError(409, "AI_ECO_GIT_UNSAFE")
                if name in ("config", "config.worktree"):
                    if info.st_size > 64 * 1024:
                        raise APIError(409, "AI_ECO_GIT_UNSAFE")
                    checked[git / name] = _identity(info)
            if git / "config" not in checked:
                raise APIError(409, "AI_ECO_GIT_UNSAFE")
        except FileNotFoundError:
            raise APIError(409, "AI_ECO_GIT_REQUIRED") from None
        except OSError:
            raise APIError(409, "AI_ECO_GIT_UNSAFE") from None
        return git, checked

    def _path_allowed(self, value):
        if not _safe_relative(value) or _sensitive_path(value):
            return False
        path = self.project
        for part in value.rstrip("/").split("/"):
            path = path / part
            try:
                info = path.lstat()
            except FileNotFoundError:
                return True
            except OSError:
                return False
            if not (_plain(info) or _plain(info, directory=True)):
                return False
        return True

    def diff_context(self):
        git, configs = self._git_root()
        binary = shutil.which("git")
        if not binary:
            raise APIError(503, "AI_ECO_GIT_UNAVAILABLE")
        binary = Path(binary).resolve()
        if self.project in binary.parents or not binary.is_file():
            raise APIError(503, "AI_ECO_GIT_UNAVAILABLE")
        env = {key: value for key, value in os.environ.items() if not key.upper().startswith("GIT_")}
        env.update(GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull, GIT_OPTIONAL_LOCKS="0",
                   GIT_NO_LAZY_FETCH="1", GIT_ALLOW_PROTOCOL="", GIT_TERMINAL_PROMPT="0")
        common = [
            str(binary), "--no-pager", "--literal-pathspecs",
            "--git-dir=" + str(git), "--work-tree=" + str(self.project),
            "-c", "core.fsmonitor=false", "-c", "core.hooksPath=" + os.devnull,
            "-c", "core.attributesFile=" + os.devnull, "-c", "core.untrackedCache=false",
            "-c", "submodule.recurse=false", "-c", "color.ui=false",
        ]
        with _hold_config_files(configs):
            self._verify_git_config(configs)
            return self._build_diff(binary, configs, env, common)

    def _build_diff(self, binary, configs, env, common):
        for config_path in configs:
            output, cut, code = _git_read(
                [str(binary), "config", "--file", str(config_path), "--no-includes", "--name-only",
                 "--get-regexp", _UNSAFE_CONFIG],
                self.project, env, 1, success=(0, 1),
            )
            if code == 0 or output or cut:
                raise APIError(409, "AI_ECO_GIT_UNSAFE")
        self._verify_git_config(configs)
        raw, truncated, _code = _git_read(
            [*common, "status", "--porcelain=v1", "-z", "--untracked-files=normal", "--ignore-submodules=all"],
            self.project, env, 12_000,
        )
        status, paths, sensitive = self._status(raw)
        chunks = []
        for name, extra in (("暂存区", ["--cached"]), ("工作区", [])):
            if not paths:
                break
            self._verify_git_config(configs)
            raw, cut, _code = _git_read(
                [*common, "diff", "--no-ext-diff", "--no-textconv", "--no-color",
                 "--ignore-submodules=all", "--no-renames", *extra, "--", *paths],
                self.project, env, DIFF_LIMIT * 4,
            )
            if cut:
                raw = raw.rpartition(b"\n")[0]
            if raw:
                chunks.append("## " + name + "\n" + raw.decode("utf-8", errors="replace"))
            truncated |= cut
        self._verify_git_config(configs)
        diff = "\n".join(chunks)
        sensitive |= contains_secret(diff)
        local_paths = bool(_LOCAL_PATH.search(diff) or _LOCAL_PATH.search(status))
        diff = redact_local_paths(redact_secrets(diff))
        truncated |= len(diff) > DIFF_LIMIT or len(status) > 2_000
        return {"status": redact_local_paths(status[:2_000]), "diff": diff[:DIFF_LIMIT],
                "truncated": truncated, "sensitive": sensitive, "local_paths": local_paths}

    def _verify_git_config(self, previous):
        _git, current = self._git_root()
        if current != previous:
            raise APIError(409, "AI_ECO_GIT_UNSAFE")

    def _status(self, raw):
        entries = iter(raw.split(b"\0")[:-1])
        status, paths = [], {}
        sensitive = False
        for entry in entries:
            if len(entry) < 4 or entry[2:3] != b" ":
                continue
            code = entry[:2].decode("ascii", errors="replace")
            names = [entry[3:].decode("utf-8", errors="replace")]
            if "R" in code or "C" in code:
                original = next(entries, None)
                if original is None:
                    break
                names.append(original.decode("utf-8", errors="replace"))
            if not all(self._path_allowed(name) for name in names):
                sensitive = True
                continue
            display = " ← ".join(names)
            status.append(code + " " + display)
            if code not in ("??", "!!"):
                for name in names:
                    paths[name] = None
        return "\n".join(status), list(paths), sensitive


@contextmanager
def _hold_config_files(configs):
    if os.name != "nt":
        yield
        return
    import ctypes
    from ctypes import wintypes

    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    create = kernel.CreateFileW
    create.argtypes = (wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, wintypes.LPVOID,
                       wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE)
    create.restype = wintypes.HANDLE
    close = kernel.CloseHandle
    close.argtypes = (wintypes.HANDLE,)
    close.restype = wintypes.BOOL
    invalid_handle = wintypes.HANDLE(-1).value

    with ExitStack() as locks:
        for config in configs:
            # Keep Git config readable while Windows denies writes/replacements.
            handle = create(str(config), 0x80000000, 1, None, 3, 0x00200000, None)
            if handle is None or handle == invalid_handle:
                raise APIError(409, "AI_ECO_GIT_UNSAFE")
            locks.callback(close, handle)
        yield


def _git_read(command, cwd, env, limit, *, success=(0,)):
    output = []
    try:
        with subprocess.Popen(
            command, cwd=cwd, env=env, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL, shell=False,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        ) as process:
            def receive():
                try:
                    output.append(process.stdout.read(limit + 1))
                except OSError:
                    pass

            reader = Thread(target=receive, daemon=True)
            reader.start()
            reader.join(GIT_TIMEOUT)
            expired = reader.is_alive()
            cut = bool(output and len(output[0]) > limit)
            if (expired or cut) and process.poll() is None:
                process.kill()
            completion = process.wait(timeout=GIT_TIMEOUT)
            reader.join(GIT_TIMEOUT)
    except (OSError, subprocess.TimeoutExpired):
        raise APIError(409, "AI_ECO_GIT_FAILED") from None
    if expired:
        raise APIError(504, "AI_ECO_GIT_TIMEOUT")
    if not output or (completion not in success and not cut):
        raise APIError(409, "AI_ECO_GIT_FAILED")
    return output[0][:limit], cut, completion
