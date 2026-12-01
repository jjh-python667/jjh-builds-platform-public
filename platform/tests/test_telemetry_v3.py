from pathlib import Path
from shutil import copytree
import json
import sqlite3
from unittest.mock import patch

from core.telemetry_archive import Archive, encoded, stamp
from core.telemetry_console import completion, evidence, semantic

SECRETS = ("userMock:pwMock", "sk-<REDACTED>", "abc.dEf.gHi", "rawKey12345",
           "unit-test-private-token", "AQAAANCMnd8BFdERjHoAwE/Cl+sAAABBBCCC==")
TEXT = ("socks5://userMock:pwMock@localhost api_key=rawKey12345 Bearer abc.dEf.gHi "
        "sk-<REDACTED> token=unit-test-private-token "
        "AQAAANCMnd8BFdERjHoAwE/Cl+sAAABBBCCC==")


def test_sealed_copy_and_redaction(tmp_path):
    archive = Archive(tmp_path / "logs")
    ts = stamp()
    for i in range(201):
        archive.emit({"ts":ts-60001 if not i else ts,"message":TEXT,"component":"test",
                      "trace_id":"a"*32,"level":"ERROR" if i==200 else "INFO"})
    archive.close()
    assert archive.verify()["blocks"] == 3
    box = next(archive.boxes.glob("*.json"))
    frozen = json.loads(box.read_bytes())
    assert all(r["ts"] >= frozen["end"]-60000 for r in frozen["items"])
    dossier = evidence(archive, "", box.stem)
    prompts = []
    def model(path, payload, timeout):
        prompts.append(payload)
        yield {"done":True,"eval_count":1}
    with patch("core.telemetry_console.ollama",model):
        list(completion(archive, json.dumps(dossier), "qwen2.5-coder:7b"))
    blobs = [p.read_bytes() for p in archive.root.rglob("*") if p.is_file()]+[encoded(dossier),encoded(prompts)]
    assert not any(s.encode() in blob for s in SECRETS for blob in blobs)
    copytree(archive.root,tmp_path/"copy")
    copy = Archive(tmp_path/"copy")
    copy.close()
    damaged = copy.path(2)
    damaged.write_bytes(damaged.read_bytes().replace(b'"test"',b'"best"',1))
    assert copy.verify()=={"status":"INVALID","block":2}
    reopened=Archive(archive.root)
    reopened.close()
    assert reopened.search()["total"]==201
    assert reopened.verify()["status"]=="VALID"


def test_fts_fallback(tmp_path):
    archive = Archive(tmp_path/"offline")
    archive.emit({"component":"ollama","message":"retry"})
    archive.close()
    with patch("core.telemetry_console.ollama",side_effect=ConnectionRefusedError):
        result = semantic(archive,"哪次任务重试",{})
    assert result["mode"]=="fts5" and result["items"][0]["message"]=="retry"


def test_workspace_search_and_freeze_exclude_other_scope(tmp_path):
    from core.service import APIError
    from core.telemetry_console import read_box
    import pytest

    archive = Archive(tmp_path / "scopes")
    owned, other = "a" * 64, "b" * 64
    archive.emit({"component": "test", "scope": other, "message": "other activity"})
    archive.emit({"component": "test", "scope": owned, "message": "scoped fault", "level": "ERROR"})
    archive.close()
    assert [row["message"] for row in archive.search(scope=owned)["items"]] == ["scoped fault"]
    box = next(archive.boxes.glob("*.json")).stem
    assert [row["scope"] for row in read_box(archive, box, owned)["items"]] == [owned]
    with pytest.raises(APIError, match="NOT_FOUND"):
        read_box(archive, box, other)

