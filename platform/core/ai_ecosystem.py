"""Host-only model settings and bounded OpenAI-compatible requests."""
from base64 import b64decode, b64encode
from binascii import Error as Base64Error
from contextlib import suppress
import ctypes
from ctypes import wintypes
import json
import os
from pathlib import Path
from queue import Empty, Queue
import re
import socket
import stat
from threading import BoundedSemaphore, Lock, Thread
from time import monotonic
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
import urllib.request
from uuid import uuid4

from .service import APIError


DEFAULTS = {
    "primary": {"base_url": "https://dashscope.aliyuncs.com/compatible-mode/v1", "model": "deepseek-v3"},
    "backup": {"base_url": "https://api.deepseek.com/v1", "model": "deepseek-chat"},
}
TIMEOUT_SECONDS = 45.0
MAX_CONFIG_BYTES = 32 * 1024
MAX_PROMPT_CHARS = 64 * 1024
MAX_RESPONSE_BYTES = 512 * 1024
MODEL_ID = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9._:/-]{0,127}")
API_KEY = re.compile(r"[a-zA-Z0-9._~+/=:-]{8,512}")
BAILIAN_WORKSPACE = re.compile(
    r"[a-z0-9][a-z0-9-]{0,62}\."
    r"(?:cn-beijing|ap-southeast-1|us-east-1|eu-central-1|ap-northeast-1|cn-hongkong)\.maas\.aliyuncs\.com"
)
SECRET_SHAPE = re.compile(
    r"-----BEGIN [A-Z ]*PRIVATE KEY-----"
    r"|\b(?:sk-|gh[pousr]_|github_pat_|AKIA|ASIA)[A-Za-z0-9_-]{16,}"
    r"|\bBearer\s+[A-Za-z0-9._~+/-]{12,}"
    r"|(?:socks5h?|socks4|https?)://[^/\s:@]+:[^/\s@]+@",
    re.IGNORECASE,
)


class _Blob(ctypes.Structure):
    _fields_ = [("size", wintypes.DWORD), ("data", ctypes.POINTER(ctypes.c_ubyte))]


def _dpapi(value, *, encrypt, entropy=None):
    if os.name != "nt":
        raise OSError("Windows user encryption unavailable")
    crypt32 = ctypes.WinDLL("crypt32", use_last_error=True)
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    crypt = crypt32.CryptProtectData if encrypt else crypt32.CryptUnprotectData
    crypt.argtypes = (
        ctypes.POINTER(_Blob), ctypes.c_void_p, ctypes.POINTER(_Blob), ctypes.c_void_p,
        ctypes.c_void_p, wintypes.DWORD, ctypes.POINTER(_Blob),
    )
    crypt.restype = wintypes.BOOL
    kernel32.LocalFree.argtypes = (ctypes.c_void_p,)
    kernel32.LocalFree.restype = ctypes.c_void_p
    buffer = ctypes.create_string_buffer(value)
    source = _Blob(len(value), ctypes.cast(buffer, ctypes.POINTER(ctypes.c_ubyte)))
    entropy_buffer = ctypes.create_string_buffer(entropy) if entropy is not None else None
    optional = (_Blob(len(entropy), ctypes.cast(entropy_buffer, ctypes.POINTER(ctypes.c_ubyte)))
                if entropy_buffer is not None else None)
    result = _Blob()
    try:
        # Legacy vault reads are noninteractive. Versioned guest blobs use CurrentUser flags=0.
        flags = 0 if optional is not None else 0x01
        if not crypt(ctypes.byref(source), None, optional, None, None, flags, ctypes.byref(result)):
            raise OSError("Windows user encryption failed")
        return ctypes.string_at(result.data, result.size)
    finally:
        ctypes.memset(buffer, 0, len(buffer))
        if entropy_buffer is not None:
            ctypes.memset(entropy_buffer, 0, len(entropy_buffer))
        if result.data:
            ctypes.memset(result.data, 0, result.size)
            kernel32.LocalFree(result.data)


def _valid_endpoint(channel, value):
    if (not isinstance(value, str) or len(value) > 300
            or any(char.isspace() or not char.isascii() or not char.isprintable() for char in value)):
        raise APIError(400, "AI_INVALID_CONFIG")
    try:
        parsed = urlsplit(value)
        host = parsed.hostname
    except ValueError:
        raise APIError(400, "AI_INVALID_CONFIG") from None
    if (parsed.scheme != "https" or not host or parsed.netloc.lower() != host
            or "?" in value or "#" in value):
        raise APIError(400, "AI_INVALID_CONFIG")
    path = parsed.path.rstrip("/")
    if channel == "primary":
        allowed = (
            host in {"dashscope.aliyuncs.com", "dashscope-intl.aliyuncs.com", "token-plan.cn-beijing.maas.aliyuncs.com"}
            or BAILIAN_WORKSPACE.fullmatch(host)
        )
        valid = allowed and path == "/compatible-mode/v1"
    else:
        valid = host == "api.deepseek.com" and path in {"", "/v1"}
    if not valid:
        raise APIError(400, "AI_INVALID_CONFIG")
    return "https://" + host + path


def _valid_model(model):
    return isinstance(model, str) and MODEL_ID.fullmatch(model) and not SECRET_SHAPE.search(model)


def _key_hint(key):
    if not key:
        return ""
    prefix = "sk-" if key.startswith("sk-") else ""
    return prefix + "****" + (key[-4:] if len(key) >= 12 else "")


def _file_identity(info):
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns


def _plain(info, *, directory):
    matches = stat.S_ISDIR(info.st_mode) if directory else stat.S_ISREG(info.st_mode) and info.st_nlink == 1
    return matches and not (getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT)


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _open_verified(request, *, timeout):
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirect())
    return opener.open(request, timeout=timeout)


class _ChannelError(APIError):
    def __init__(self, status, code, *, retryable=False):
        super().__init__(status, code)
        self.retryable = retryable


def _http_failure(status):
    if status in (401, 403):
        return _ChannelError(502, "AI_CHANNEL_AUTH_FAILED")
    if status == 408:
        return _ChannelError(504, "AI_CHANNEL_TIMEOUT", retryable=True)
    if status == 429:
        return _ChannelError(503, "AI_CHANNEL_RATE_LIMITED", retryable=True)
    if 500 <= status <= 599:
        return _ChannelError(503, "AI_CHANNEL_UNAVAILABLE", retryable=True)
    return _ChannelError(502, "AI_CHANNEL_REJECTED")


def _timed_out(error):
    return (isinstance(error, (socket.timeout, TimeoutError))
            or getattr(error, "winerror", None) == 10060)


class AIProviders:
    """A user-encrypted local file and a primary/backup model connection."""

    def __init__(self, path, guard=None, *, protect=None, unprotect=None, opener=None):
        self._path = Path(path).absolute()
        self._guard = guard
        self._protect = protect or (lambda data: _dpapi(data, encrypt=True))
        self._unprotect = unprotect or (lambda data: _dpapi(data, encrypt=False))
        self._opener = opener or _open_verified
        self._lock = Lock()
        self._slots = BoundedSemaphore(4)

    def _check_directories(self, *, create=False):
        if self._guard is not None:
            self._guard()
        try:
            for directory in reversed(self._path.parents):
                try:
                    info = directory.lstat()
                except FileNotFoundError:
                    if not create:
                        return None
                    directory.mkdir(mode=0o700, exist_ok=True)
                    info = directory.lstat()
                if not _plain(info, directory=True):
                    raise APIError(409, "AI_SECRETS_UNSAFE")
            return info.st_dev, info.st_ino
        except OSError:
            raise APIError(503, "AI_SECRETS_UNAVAILABLE") from None

    def _read(self):
        records = {channel: {**defaults, "protected_key": ""} for channel, defaults in DEFAULTS.items()}
        if self._check_directories() is None:
            return records
        try:
            before = self._path.lstat()
        except FileNotFoundError:
            return records
        except OSError:
            raise APIError(503, "AI_SECRETS_UNAVAILABLE") from None
        if not _plain(before, directory=False) or before.st_size > MAX_CONFIG_BYTES:
            raise APIError(409, "AI_SECRETS_UNSAFE")
        try:
            with self._path.open("rb") as file:
                opened = os.fstat(file.fileno())
                if not _plain(opened, directory=False) or _file_identity(opened) != _file_identity(before):
                    raise APIError(409, "AI_SECRETS_UNSAFE")
                raw = file.read(MAX_CONFIG_BYTES + 1)
                if len(raw) > MAX_CONFIG_BYTES or _file_identity(self._path.lstat()) != _file_identity(before):
                    raise APIError(409, "AI_SECRETS_UNSAFE")
            document = json.loads(raw)
            if set(document) != {"version", *DEFAULTS} or type(document["version"]) is not int or document["version"] != 1:
                raise ValueError
            for channel in DEFAULTS:
                record = document[channel]
                if (set(record) != {"base_url", "model", "protected_key"}
                        or not _valid_model(record["model"]) or not isinstance(record["protected_key"], str)):
                    raise ValueError
                records[channel] = {**record, "base_url": _valid_endpoint(channel, record["base_url"])}
        except (APIError, OSError, KeyError, TypeError, ValueError, RecursionError):
            raise APIError(503, "AI_SECRETS_UNAVAILABLE") from None
        return records

    def _keys(self, records):
        keys = {}
        for channel, record in records.items():
            protected = record["protected_key"]
            if not protected:
                keys[channel] = ""
                continue
            try:
                key = self._unprotect(b64decode(protected, validate=True)).decode("ascii")
                if not API_KEY.fullmatch(key):
                    raise ValueError
            except (OSError, Base64Error, TypeError, ValueError):
                raise APIError(503, "AI_SECRETS_UNAVAILABLE") from None
            keys[channel] = key
        return keys

    @staticmethod
    def _guard_content(text, keys, *, status=400):
        if SECRET_SHAPE.search(text) or any(key and key in text for key in keys.values()):
            raise APIError(status, "AI_SECRET_DETECTED")

    def ensure_no_keys(self, text):
        with self._lock:
            self._guard_content(text, self._keys(self._read()))

    def _public_config(self, records, keys):
        public = {}
        for channel, record in records.items():
            for field in ("model", "base_url"):
                self._guard_content(record[field], keys)
            public[channel] = {"base_url": record["base_url"], "model": record["model"],
                               "configured": bool(keys[channel]), "key_hint": _key_hint(keys[channel])}
        return public

    def config(self):
        with self._lock:
            records = self._read()
            return self._public_config(records, self._keys(records))

    def _write(self, records):
        parent = self._check_directories(create=True)
        temporary = self._path.with_name(self._path.name + ".tmp-" + uuid4().hex)
        created = False
        try:
            with temporary.open("xb") as file:
                created = True
                file.write(json.dumps({"version": 1, **records}, ensure_ascii=True).encode("utf-8"))
                file.flush()
                os.fsync(file.fileno())
            if self._check_directories() != parent:
                raise APIError(409, "AI_SECRETS_UNSAFE")
            try:
                before = self._path.lstat()
            except FileNotFoundError:
                before = None
            if before is not None and not _plain(before, directory=False):
                raise APIError(409, "AI_SECRETS_UNSAFE")
            temporary.replace(self._path)
        except OSError:
            raise APIError(503, "AI_SECRETS_UNAVAILABLE") from None
        finally:
            if created:
                with suppress(OSError):
                    temporary.unlink(missing_ok=True)

    def save(self, body):
        if not isinstance(body, dict) or not body or set(body) - DEFAULTS.keys():
            raise APIError(400, "AI_INVALID_CONFIG")
        with self._lock:
            existing = self._read()
            records = {channel: dict(record) for channel, record in existing.items()}
            keys = self._keys(existing)
            for channel, update in body.items():
                if not isinstance(update, dict) or set(update) - {"base_url", "model", "api_key", "clear_key"}:
                    raise APIError(400, "AI_INVALID_CONFIG")
                clear, key = update.get("clear_key", False), update.get("api_key", "")
                if (type(clear) is not bool or not isinstance(key, str) or (clear and key)
                        or (key and not API_KEY.fullmatch(key))):
                    raise APIError(400, "AI_INVALID_CONFIG")
                record = records[channel]
                record["base_url"] = _valid_endpoint(channel, update.get("base_url", record["base_url"]))
                model = update.get("model", record["model"])
                if not _valid_model(model):
                    raise APIError(400, "AI_INVALID_CONFIG")
                record["model"] = model
                if clear:
                    record["protected_key"] = keys[channel] = ""
                elif key and key != keys[channel]:
                    try:
                        ciphertext = self._protect(key.encode("ascii"))
                        if not isinstance(ciphertext, bytes) or not ciphertext or len(ciphertext) > 4096:
                            raise ValueError
                        record["protected_key"] = b64encode(ciphertext).decode("ascii")
                    except (OSError, TypeError, ValueError):
                        raise APIError(503, "AI_SECRETS_UNAVAILABLE") from None
                    keys[channel] = key
            public = self._public_config(records, keys)
            if records != existing:
                self._write(records)
            return public

    def _fetch(self, channel, record, keys, messages, max_tokens, deadline, require_content):
        body = json.dumps({"model": record["model"], "messages": messages,
                           "max_tokens": max_tokens, "stream": False}, ensure_ascii=False).encode("utf-8")
        request = urllib.request.Request(
            record["base_url"] + "/chat/completions", data=body, method="POST",
            headers={"Authorization": "Bearer " + keys[channel], "Content-Type": "application/json",
                     "Accept": "application/json"},
        )
        remaining = deadline - monotonic()
        if remaining <= 0:
            raise _ChannelError(504, "AI_CHANNEL_TIMEOUT", retryable=True)
        try:
            with self._opener(request, timeout=remaining) as response:
                status = getattr(response, "status", 200)
                if not 200 <= status < 300:
                    raise _http_failure(status)
                raw = response.read(MAX_RESPONSE_BYTES + 1)
        except HTTPError as error:
            with suppress(OSError, AttributeError):
                error.close()
            raise _http_failure(error.code) from None
        except (OSError, URLError) as error:
            if _timed_out(getattr(error, "reason", error)):
                raise _ChannelError(504, "AI_CHANNEL_TIMEOUT", retryable=True) from None
            raise _ChannelError(502, "AI_CHANNEL_UNAVAILABLE") from None
        if monotonic() >= deadline:
            raise _ChannelError(504, "AI_CHANNEL_TIMEOUT", retryable=True)
        try:
            if len(raw) > MAX_RESPONSE_BYTES:
                raise ValueError
            result = json.loads(raw)
            choice = result["choices"][0]
            item = choice["message"]
            if not isinstance(item, dict):
                raise ValueError
            content = item.get("content")
            if require_content and (not isinstance(content, str) or not content.strip()):
                raise ValueError
            model = result.get("model") or record["model"]
            if not _valid_model(model):
                raise ValueError
        except (AttributeError, IndexError, KeyError, TypeError, ValueError, RecursionError):
            raise _ChannelError(502, "AI_CHANNEL_BAD_RESPONSE") from None
        self._guard_content(model, keys, status=502)
        if require_content:
            self._guard_content(content, keys, status=502)
        summary = {"channel": channel, "model": model}
        return {**summary, "content": content.strip()} if require_content else summary

    def _call(self, channel, records, keys, messages, max_tokens, *, require_content):
        if not self._slots.acquire(blocking=False):
            raise APIError(429, "AI_CHANNEL_BUSY")
        replies = Queue(maxsize=1)
        deadline = monotonic() + TIMEOUT_SECONDS

        def run():
            try:
                replies.put(self._fetch(channel, records[channel], keys, messages, max_tokens, deadline, require_content))
            except APIError as error:
                replies.put(error)
            except Exception:
                # Untrusted provider diagnostics never enter the web response or service logs.
                replies.put(_ChannelError(502, "AI_CHANNEL_BAD_RESPONSE"))
            finally:
                self._slots.release()

        try:
            Thread(target=run, daemon=True).start()
        except RuntimeError:
            self._slots.release()
            raise APIError(503, "AI_CHANNEL_UNAVAILABLE") from None
        try:
            outcome = replies.get(timeout=max(0, deadline - monotonic()))
        except Empty:
            raise _ChannelError(504, "AI_CHANNEL_TIMEOUT", retryable=True) from None
        if isinstance(outcome, APIError):
            # Build a fresh error so transport details and authorization are not retained by a traceback.
            if isinstance(outcome, _ChannelError):
                raise _ChannelError(outcome.status, outcome.code, retryable=outcome.retryable)
            raise APIError(outcome.status, outcome.code)
        return outcome

    def _snapshot(self):
        with self._lock:
            records = self._read()
            keys = self._keys(records)
            self._public_config(records, keys)
            return records, keys

    def test(self, channel):
        if not isinstance(channel, str) or channel not in DEFAULTS:
            raise APIError(400, "AI_INVALID_CONFIG")
        records, keys = self._snapshot()
        if not keys[channel]:
            raise APIError(409, "AI_CHANNEL_NOT_CONFIGURED")
        return self._call(channel, records, keys, [{"role": "user", "content": "Reply OK."}],
                          128, require_content=False)

    def complete(self, messages, max_tokens=2048):
        if (not isinstance(messages, (list, tuple)) or not 1 <= len(messages) <= 8
                or type(max_tokens) is not int or not 1 <= max_tokens <= 8192
                or any(not isinstance(message, dict) or set(message) != {"role", "content"}
                       or message["role"] not in ("system", "user", "assistant")
                       or not isinstance(message["content"], str) for message in messages)
                or sum(len(message["content"]) for message in messages) > MAX_PROMPT_CHARS):
            raise APIError(400, "AI_INVALID_REQUEST")
        records, keys = self._snapshot()
        for message in messages:
            self._guard_content(message["content"], keys)
        if keys["primary"]:
            try:
                return self._call("primary", records, keys, messages, max_tokens, require_content=True)
            except _ChannelError as error:
                if not error.retryable or not keys["backup"]:
                    raise
        if not keys["backup"]:
            raise APIError(409, "AI_CHANNEL_NOT_CONFIGURED")
        return self._call("backup", records, keys, messages, max_tokens, require_content=True)
