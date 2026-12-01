"""PAI 资产记录校验与脱敏摘要（PAI-202611-013 / 015 / 016）。

边界
----
* 只读工作区内 `demo-repo/` 或 `inputs/` 下的 `.json` 文件；路径先在契约层做语法
  拒绝，再在执行层用 resolve 后的真实包含性校验（链接展开后仍须落在允许目录内）。
* 有界读取（≤ `ASSET_MAX_BYTES`）且只读一次；摘要与校验必须使用同一份读取内容
  （UTF-8 解码 + 通用换行归一后的文本摘要）。
* 不执行任何外部命令、不读环境变量或凭据、不联网、不改系统设置。
* 摘要只保留容量数值（资产事实本身）与哈希；自由文本字段只留长度 + sha256 前缀。
* 错误证据只写受信字段名、已知错误码与通用描述，不插入记录里的键名/值
  （未知键、违规键路径、schema 值、unit 值、withheld 自由文本都不回显）。
* 记录里一旦出现实例 ID / 地址 / 登录信息类字段或值，判脱敏违规，摘要不落盘。

本模块是资产字段契约的唯一权威源：`pai_worker.py` 与本目录测试都从这里取。
"""
import hashlib
import json
import re
from pathlib import Path

SCHEMA_RECORD = "pai.asset-record/v1"
SCHEMA_SUMMARY = "pai.asset-summary/v1"
SCHEMA_REPORT = "pai.asset-report/v1"
MASK_POLICY = "pai.asset-mask/v1"

DEFAULT_ASSET_PATH = "demo-repo/asset-record.json"
ASSET_ALLOWED_DIRS = ("demo-repo", "inputs")
ASSET_MAX_BYTES = 65536
ASSET_MAX_PATH_LEN = 200
ASSET_MAX_DEPTH = 16          # 记录嵌套深度上限（扫描期强制，避免递归过深）
MAX_ISSUES = 32
INVALID_UNICODE_RE = re.compile(r"[\ud800-\udfff]")
SAFE_PATH_SEGMENT = "<unlisted>"   # 不受信键名的固定占位符，绝不回显原键名

# 必填字段契约：单位固定，单位不符即错误；数值字段带闭区间范围。
FIELD_SPEC = {
    "os": {"unit": "text", "kind": "text", "min_len": 1, "max_len": 80},
    "cpu_vcpu": {"unit": "count", "kind": "int", "min": 1, "max": 512},
    "memory_allocated_gib": {"unit": "GiB", "kind": "number",
                             "min": 0.25, "max": 8192},
    "memory_visible_gib": {"unit": "GiB", "kind": "number",
                           "min": 0.25, "max": 8192},
    "memory_available_gib": {"unit": "GiB", "kind": "number",
                             "min": 0, "max": 8192},
    "swap_gib": {"unit": "GiB", "kind": "number", "min": 0, "max": 8192},
    "root_disk_gb": {"unit": "GB", "kind": "number", "min": 1, "max": 65536},
    "root_disk_available_gb": {"unit": "GB", "kind": "number",
                               "min": 0, "max": 65536},
    "root_disk_used_pct": {"unit": "percent", "kind": "number",
                           "min": 0, "max": 100},
    "net_bandwidth_mbps": {"unit": "Mbps", "kind": "number",
                           "min": 0.1, "max": 100000},
}
NUMERIC_FIELDS = tuple(name for name, spec in FIELD_SPEC.items()
                       if spec["kind"] != "text")
TEXT_FIELDS = tuple(name for name, spec in FIELD_SPEC.items()
                    if spec["kind"] == "text")

TOP_REQUIRED = ("schema", "record_id", "observed_at", "region", "fields")
TOP_OPTIONAL = ("source", "redaction")

# 错误证据里允许出现的键名：全部来自本契约常量，不来自待校验记录。
TRUSTED_PATH_KEYS = frozenset(TOP_REQUIRED) | frozenset(TOP_OPTIONAL) | frozenset(
    FIELD_SPEC) | frozenset({"value", "unit", "policy", "withheld"})

# 脱敏：键名命中即违规（这一段是"禁止实例 ID / 地址"的可执行版本）。
FORBIDDEN_KEY_RE = re.compile(
    r"(^|[_-])("
    r"instance[_-]?id|hostname|host[_-]?name|ipv4|ipv6|ip|ip[_-]?addr(?:ess)?|"
    r"public[_-]?ip|private[_-]?ip|mac[_-]?addr(?:ess)?|"
    r"serial(?:[_-]?(?:no|number))?|uuid|account[_-]?id|"
    r"user(?:name|[_-]?id)?|login|ssh[_-]?(?:key|user)|"
    r"password|passwd|secret|token|credential|cookie|authorization|"
    r"session[_-]?key|private[_-]?key|access[_-]?key"
    r")([_-]|$)",
    re.IGNORECASE,
)
VALUE_PATTERNS = (
    ("ipv4", re.compile(r"(?<![\d.])(?:\d{1,3}\.){3}\d{1,3}(?![\d.])")),
    ("mac", re.compile(
        r"(?i)(?<![0-9a-f])(?:[0-9a-f]{2}:){5}[0-9a-f]{2}(?![0-9a-f])")),
    ("cloud_id", re.compile(
        r"(?i)(?<![0-9a-z])(?:i|sg|vol|ami|eni|vpc|lt)-[0-9a-f]{8,17}"
        r"(?![0-9a-z])")),
    ("ipv6", re.compile(
        r"(?i)(?<![0-9a-f:])(?:[0-9a-f]{1,4}:){3,7}[0-9a-f]{1,4}"
        r"(?![0-9a-f:])")),
)
REGION_RE = re.compile(r"^[a-z]{2}-[a-z0-9-]{2,40}$")
RECORD_ID_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{2,63}$")
DATE_ONLY_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
ISO_UTC_RE = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(\.\d{1,6})?Z$")


class AssetRecordInvalid(Exception):
    """记录内容不满足契约；issues 为可审计的问题列表。"""

    def __init__(self, issues):
        self.issues = issues[:MAX_ISSUES]
        self.all_codes = sorted({issue["code"] for issue in self.issues})
        super().__init__("ASSET_INVALID:" + ",".join(self.all_codes))

    def codes(self):
        return list(self.all_codes)


class AssetPathError(Exception):
    """路径被拒绝或不可读（不含记录内容问题）。"""

    def __init__(self, code, detail=""):
        self.code = code
        self.detail = detail
        super().__init__(f"{code}: {detail}")


def _issue(code, field=None, detail=None):
    return {"code": code, "field": field, "detail": detail}


def sha256_prefix(text, size):
    return "sha256:" + hashlib.sha256(text.encode("utf-8")).hexdigest()[:size]


# ---------------------------------------------------------------- 路径边界
def check_rel_path(rel):
    """仅做与工作区无关的语法检查；返回规范化相对路径。"""
    if not isinstance(rel, str):
        raise AssetPathError("BAD_ASSET_PATH", "not-a-string")
    text = rel.strip()
    if not text or len(text) > ASSET_MAX_PATH_LEN:
        raise AssetPathError("BAD_ASSET_PATH", "length")
    text = text.replace("\\", "/")
    if text.startswith("/") or re.match(r"^[A-Za-z]:", text):
        raise AssetPathError("BAD_ASSET_PATH", "absolute")
    parts = text.split("/")
    if any(part in ("", ".", "..") for part in parts):
        raise AssetPathError("BAD_ASSET_PATH", "segment")
    if parts[0] not in ASSET_ALLOWED_DIRS:
        raise AssetPathError("BAD_ASSET_PATH", "dir-not-allowed")
    if not text.lower().endswith(".json"):
        raise AssetPathError("BAD_ASSET_PATH", "suffix")
    return text


def _is_link(path):
    """符号链接或 Windows 目录联接（junction）都视为链接。"""
    try:
        if path.is_symlink():
            return True
        checker = getattr(path, "is_junction", None)
        return bool(checker and checker())
    except OSError:
        return False


def _allowed_roots(root_path):
    roots = []
    for name in ASSET_ALLOWED_DIRS:
        base = root_path / name
        if _is_link(base):
            # 允许目录本身被链接到别处时边界不可信，直接拒绝。
            raise AssetPathError("BAD_ASSET_PATH", "allowed-dir-linked")
        base = base.resolve()
        if not base.is_relative_to(root_path):
            raise AssetPathError("BAD_ASSET_PATH", "outside-workspace")
        roots.append(base)
    return roots


def _within_allowed(target, roots):
    return any(target.is_relative_to(base) for base in roots)


def resolve_asset_path(root, rel):
    """语法检查 + 链接展开后的真实包含性检查 + 存在性/体积检查，返回绝对 Path。"""
    normalized = check_rel_path(rel)
    root_path = Path(root).resolve()
    allowed_roots = _allowed_roots(root_path)
    try:
        target = (root_path / normalized).resolve()
    except OSError:
        raise AssetPathError("BAD_ASSET_PATH", "unresolvable") from None
    if not target.is_relative_to(root_path):
        raise AssetPathError("BAD_ASSET_PATH", "outside-workspace")
    if not _within_allowed(target, allowed_roots):
        # 允许目录内的链接若指向工作区其它位置，展开后就会落到这里。
        raise AssetPathError("BAD_ASSET_PATH", "outside-allowed-dir")
    if not target.is_file():
        raise AssetPathError("ASSET_RECORD_NOT_FOUND", normalized)
    size = target.stat().st_size
    if size > ASSET_MAX_BYTES:
        raise AssetPathError("ASSET_TOO_LARGE", str(size))
    return target


def read_asset_bytes(path):
    """有界读取记录字节；调用方必须用同一份字节做摘要与校验。"""
    try:
        with Path(path).open("rb") as handle:
            data = handle.read(ASSET_MAX_BYTES + 1)
    except OSError:
        raise AssetPathError("ASSET_RECORD_UNREADABLE", "io") from None
    if len(data) > ASSET_MAX_BYTES:
        raise AssetPathError("ASSET_TOO_LARGE", "read-limit")
    return data


# ---------------------------------------------------------------- 内容校验
def _safe_child(path, key):
    """只在错误路径里保留受信键名；不受信键名折叠为固定占位符，不回显。"""
    if isinstance(key, str) and key in TRUSTED_PATH_KEYS:
        return path + "/" + key
    return path + "/" + SAFE_PATH_SEGMENT


def _scan_redaction(node, path, issues, depth=0):
    if depth > ASSET_MAX_DEPTH:
        # 深嵌套只报一个已知结构错误，不再递归，避免 RecursionError。
        issues.append(_issue("E_TOO_DEEP", None, "nesting"))
        return
    if isinstance(node, dict):
        for key, value in node.items():
            if INVALID_UNICODE_RE.search(key):
                issues.append(_issue("E_BAD_ENCODING", path or None, "unicode"))
            if FORBIDDEN_KEY_RE.search(key):
                # 违规键名本身不受信：只记录父位置的受信路径。
                issues.append(_issue("E_REDACTION_VIOLATION",
                                     path or None, "forbidden-key"))
            _scan_redaction(value, _safe_child(path, key), issues, depth + 1)
    elif isinstance(node, list):
        for index, value in enumerate(node):
            _scan_redaction(value, f"{path}[{index}]", issues, depth + 1)
    elif isinstance(node, str):
        if INVALID_UNICODE_RE.search(node):
            issues.append(_issue("E_BAD_ENCODING", path or None, "unicode"))
        for name, pattern in VALUE_PATTERNS:
            if pattern.search(node):
                issues.append(_issue("E_REDACTION_VIOLATION",
                                     path or None,
                                     "forbidden-value:" + name))


def _check_field(name, spec, entry, issues):
    if not isinstance(entry, dict) or set(entry) != {"value", "unit"}:
        issues.append(_issue("E_BAD_FIELD_SHAPE", name, "expect={value,unit}"))
        return None
    unit = entry["unit"]
    value = entry["value"]
    if unit != spec["unit"]:
        # 只回显契约里的期望单位（受信常量），不回显记录里的错误 unit。
        issues.append(_issue("E_UNIT_MISMATCH", name,
                             f"expected={spec['unit']!r}"))
        return None
    if spec["kind"] == "text":
        if not isinstance(value, str):
            issues.append(_issue("E_TYPE", name, "expect=string"))
            return None
        if not (spec["min_len"] <= len(value) <= spec["max_len"]):
            issues.append(_issue("E_RANGE", name,
                                 f"allowed_len={spec['min_len']}.."
                                 f"{spec['max_len']}"))
            return None
        if any(ch in value for ch in "\r\n\t"):
            issues.append(_issue("E_BAD_TEXT", name, "multiline"))
            return None
        return value
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        issues.append(_issue("E_TYPE", name, "expect=number"))
        return None
    if spec["kind"] == "int" and not isinstance(value, int):
        issues.append(_issue("E_TYPE", name, "expect=integer"))
        return None
    if not (spec["min"] <= value <= spec["max"]):
        issues.append(_issue("E_RANGE", name,
                             f"allowed={spec['min']}..{spec['max']}"))
        return None
    return value


def _check_cross(fields, issues):
    pairs = (
        ("memory_visible_gib", "memory_allocated_gib"),
        ("memory_available_gib", "memory_visible_gib"),
        ("root_disk_available_gb", "root_disk_gb"),
    )
    for lower_name, upper_name in pairs:
        if lower_name in fields and upper_name in fields:
            if fields[lower_name] > fields[upper_name]:
                issues.append(_issue(
                    "E_CROSS_INCONSISTENT", lower_name,
                    f"{lower_name}>{upper_name}"))


def validate_record(record):
    """校验记录；返回规范化字段值字典，失败抛 AssetRecordInvalid。"""
    issues = []
    if not isinstance(record, dict):
        raise AssetRecordInvalid([_issue("E_NOT_OBJECT", None, "top-level")])

    _scan_redaction(record, "", issues)

    unknown_top = set(record) - set(TOP_REQUIRED) - set(TOP_OPTIONAL)
    if unknown_top:
        # 未知键名不受信：只记录数量，不回显键名。
        issues.append(_issue("E_UNKNOWN_TOP_FIELD", None,
                             "count=" + str(len(unknown_top))))
    for key in TOP_REQUIRED:
        if key not in record:
            issues.append(_issue("E_MISSING_TOP_FIELD", key))

    if record.get("schema") != SCHEMA_RECORD:
        # 非法 schema 值不受信：只回显契约里的期望常量。
        issues.append(_issue("E_BAD_SCHEMA", "schema",
                             "expected=" + SCHEMA_RECORD))

    record_id = record.get("record_id")
    if not isinstance(record_id, str) or not RECORD_ID_RE.match(record_id):
        issues.append(_issue("E_BAD_RECORD_ID", "record_id"))

    observed_at = record.get("observed_at")
    if not isinstance(observed_at, str) or not (
            DATE_ONLY_RE.match(observed_at) or ISO_UTC_RE.match(observed_at)):
        issues.append(_issue("E_BAD_TIMESTAMP", "observed_at"))

    region = record.get("region")
    if not isinstance(region, str) or not REGION_RE.match(region):
        issues.append(_issue("E_BAD_REGION", "region"))

    source = record.get("source")
    if source is not None and not (isinstance(source, str) and
                                   1 <= len(source) <= 60):
        issues.append(_issue("E_BAD_SOURCE", "source"))

    redaction = record.get("redaction")
    if redaction is not None:
        if not isinstance(redaction, dict) or set(redaction) - {"policy", "withheld"}:
            issues.append(_issue("E_BAD_REDACTION_BLOCK", "redaction"))
        else:
            policy = redaction.get("policy")
            if policy is not None and policy != MASK_POLICY:
                issues.append(_issue("E_BAD_REDACTION_BLOCK", "redaction.policy"))
            withheld = redaction.get("withheld", [])
            if not (isinstance(withheld, list) and len(withheld) <= 20 and
                    all(isinstance(item, str) and 1 <= len(item) <= 40
                        for item in withheld)):
                issues.append(_issue("E_BAD_REDACTION_BLOCK",
                                     "redaction.withheld"))

    fields_node = record.get("fields")
    values = {}
    if not isinstance(fields_node, dict):
        issues.append(_issue("E_BAD_FIELDS", "fields", "expect=object"))
    else:
        missing = [name for name in FIELD_SPEC if name not in fields_node]
        for name in missing:
            issues.append(_issue("E_MISSING_FIELD", name))
        unknown = set(fields_node) - set(FIELD_SPEC)
        for _name in sorted(unknown):
            # 未知字段名不受信：不把它写进 field / detail。
            issues.append(_issue("E_UNKNOWN_FIELD", None, "unlisted-field"))
        for name in FIELD_SPEC:
            if name in fields_node:
                value = _check_field(name, FIELD_SPEC[name],
                                     fields_node[name], issues)
                if value is not None:
                    values[name] = value
        _check_cross(values, issues)

    if issues:
        raise AssetRecordInvalid(issues)
    return values


def mask_summary(record, values, record_digest):
    """生成脱敏摘要：数值容量保留，自由文本只留长度 + sha256 前缀。"""
    masked_text = {}
    for name in TEXT_FIELDS:
        text = values[name]
        masked_text[name] = {
            "unit": FIELD_SPEC[name]["unit"],
            "length": len(text),
            "digest": sha256_prefix(text, 16),
        }
    capacity = {name: values[name] for name in NUMERIC_FIELDS}
    redaction = record.get("redaction") or {}
    withheld = redaction.get("withheld") or []
    # withheld 是自由文本：摘要只留数量与哈希，不回显原文。
    withheld_digest = sha256_prefix(json.dumps(
        withheld, sort_keys=True, separators=(",", ":"),
        ensure_ascii=False), 16)
    return {
        "schema": SCHEMA_SUMMARY,
        "mask_policy": MASK_POLICY,
        "record_digest": record_digest,
        "record_id_digest": sha256_prefix(str(record["record_id"]), 16),
        "region_label": record["region"],
        "observed_at": record["observed_at"],
        "checked_fields": list(FIELD_SPEC),
        "field_total": len(FIELD_SPEC),
        "field_valid": len(values),
        "capacity": capacity,
        "masked_text_fields": masked_text,
        "redaction": {
            "policy": MASK_POLICY,
            "withheld_count": len(withheld),
            "withheld_digest": withheld_digest,
            "identifier_scan": "clean",
        },
    }


def record_digest(record):
    payload = json.dumps(record, sort_keys=True, separators=(",", ":"),
                         ensure_ascii=False).encode("utf-8")
    return "sha256:" + hashlib.sha256(payload).hexdigest()


def _unique_json_object(pairs):
    obj = {}
    for key, value in pairs:
        if key in obj:
            raise AssetRecordInvalid([_issue("E_BAD_JSON", None, "duplicate-key")])
        obj[key] = value
    return obj


def validate_asset_text(text):
    """校验已解码的同一份文本内容；返回脱敏摘要。"""
    try:
        record = json.loads(text, object_pairs_hook=_unique_json_object)
    except ValueError:
        raise AssetRecordInvalid([_issue("E_BAD_JSON", None, "parse")]) from None
    except RecursionError:
        # 解析器层面的深嵌套：转成明确的任务错误，不抛 traceback。
        raise AssetRecordInvalid([_issue("E_TOO_DEEP", None, "nesting")]) from None
    values = validate_record(record)
    return mask_summary(record, values, record_digest(record))


def decode_asset_bytes(data):
    """把同一份字节解码为规范文本（UTF-8 + 与 `Path.read_text` 一致的换行归一）。

    提交与执行都用这个函数产出的文本算摘要，保证是同一个「文本输入摘要」。
    """
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError:
        raise AssetRecordInvalid([_issue("E_BAD_ENCODING", None, "utf-8")]) from None
    return text.replace("\r\n", "\n").replace("\r", "\n")


def validate_asset_bytes(data):
    """对同一份字节做解码、解析、校验；返回脱敏摘要。"""
    return validate_asset_text(decode_asset_bytes(data))


def validate_asset_file(path):
    """读取并校验记录文件；摘要与校验基于同一份读取内容。"""
    data = read_asset_bytes(path)
    return validate_asset_text(decode_asset_bytes(data))
