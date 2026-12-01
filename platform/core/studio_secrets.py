"""User-bound DPAPI storage for the Studio-owned agent credential file."""

from base64 import b64encode
import json
import os
from pathlib import Path
import re
import subprocess
from tempfile import mkstemp
from threading import RLock

from .ai_ecosystem import _dpapi, _plain
from .quota_router import checked_quota_path, validate_runtime_dir
from .service import APIError
from .studio_storage import canonical, read_plain


KEY_PROVIDERS = frozenset({"deepseek", "openai"})
KEY = re.compile(r"sk-[A-Za-z0-9_-]{12,512}")
FILENAME = "agent_keys.dpapi"
MAX_VAULT_BYTES = 16 * 1024

_ACL_SCRIPT = """
$ErrorActionPreference = 'Stop'
$target = $env:JJH_STUDIO_ACL_TARGET
$sid = [Security.Principal.WindowsIdentity]::GetCurrent().User
if ($env:JJH_STUDIO_ACL_SET -eq '1') {
    $acl = [Security.AccessControl.FileSecurity]::new()
    $acl.SetOwner($sid)
    $acl.SetAccessRuleProtection($true, $false)
    $rule = [Security.AccessControl.FileSystemAccessRule]::new($sid, 'FullControl', 'Allow')
    $acl.AddAccessRule($rule)
    Set-Acl -LiteralPath $target -AclObject $acl
}
$acl = Get-Acl -LiteralPath $target
$rules = @($acl.GetAccessRules($true, $true, [Security.Principal.SecurityIdentifier]))
if (-not $acl.AreAccessRulesProtected -or $acl.GetOwner([Security.Principal.SecurityIdentifier]) -ne $sid -or
    $rules.Count -ne 1 -or $rules[0].IdentityReference -ne $sid -or $rules[0].IsInherited -or
    $rules[0].AccessControlType -ne 'Allow' -or $rules[0].FileSystemRights -ne 'FullControl') { exit 2 }
"""


def _private_acl(path, *, apply=False):
    if os.name != "nt":
        raise OSError("Windows file ACLs unavailable")
    shell = Path(os.environ["SystemRoot"]) / "System32/WindowsPowerShell/v1.0/powershell.exe"
    result = subprocess.run(
        [str(shell), "-NoProfile", "-NonInteractive", "-EncodedCommand",
         b64encode(_ACL_SCRIPT.encode("utf-16-le")).decode("ascii")],
        env={**os.environ, "JJH_STUDIO_ACL_TARGET": str(path), "JJH_STUDIO_ACL_SET": "1" if apply else "0"},
        creationflags=subprocess.CREATE_NO_WINDOW, capture_output=True, timeout=10, check=False,
    )
    if result.returncode:
        raise OSError("Agent key ACL validation failed")


class AgentVault:
    def __init__(self, directory, *, protect=_dpapi, acl=_private_acl):
        self._path = validate_runtime_dir(directory) / FILENAME
        self._protect = protect
        self._acl = acl
        self._lock = RLock()

    def read(self):
        with self._lock:
            try:
                path = checked_quota_path(self._path)
                try:
                    info = path.lstat()
                except FileNotFoundError:
                    return {}
                if not _plain(info, directory=False):
                    raise ValueError("Unsafe vault path")
                self._acl(path)
                doc = json.loads(self._protect(read_plain(path, MAX_VAULT_BYTES), encrypt=False))
                if (not isinstance(doc, dict) or not doc.keys() <= KEY_PROVIDERS
                        or any(not isinstance(key, str) or not KEY.fullmatch(key) for key in doc.values())):
                    raise ValueError("Invalid agent vault")
                return doc
            except (OSError, KeyError, TypeError, ValueError, subprocess.SubprocessError):
                raise APIError(503, "STUDIO_VAULT_UNAVAILABLE") from None

    def set_key(self, provider, key):
        if (not isinstance(provider, str) or provider not in KEY_PROVIDERS
                or not isinstance(key, str) or (key and not KEY.fullmatch(key))):
            raise APIError(400, "STUDIO_INVALID_KEY")
        with self._lock:
            keys = self.read()
            if not key and provider not in keys:
                return
            if key:
                keys[provider] = key
            else:
                del keys[provider]
            try:
                path = checked_quota_path(self._path)
                path.parent.mkdir(parents=True, exist_ok=True)
                checked_quota_path(path)
                ciphertext = self._protect(canonical(keys), encrypt=True)
                if len(ciphertext) > MAX_VAULT_BYTES:
                    raise ValueError("Agent vault is oversized")
                fd, name = mkstemp(prefix=".agent-keys-", dir=path.parent)
                pending = Path(name)
                try:
                    os.close(fd)
                    self._acl(pending, apply=True)
                    with pending.open("r+b") as file:
                        file.write(ciphertext)
                        file.flush()
                        os.fsync(file.fileno())
                    # Replace the file with the staging file's protected DACL intact.
                    os.replace(pending, checked_quota_path(path))
                    self._acl(path)
                finally:
                    pending.unlink(missing_ok=True)
            except (OSError, KeyError, TypeError, ValueError, subprocess.SubprocessError):
                raise APIError(503, "STUDIO_VAULT_UNAVAILABLE") from None
