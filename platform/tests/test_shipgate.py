import hashlib
import json
import re
import sys
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path, PurePosixPath
from threading import Thread
from types import SimpleNamespace
from unittest.mock import MagicMock, Mock, patch

import httpx
import pytest
from click.testing import CliRunner
from typer.main import get_command

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tools" / "shipgate"))

from shipgate.cli import app
from shipgate.core import deployer, scanner


def invoke(*args, code=0):
    result = CliRunner().invoke(get_command(app), [*map(str, args), "--json"])
    assert result.exit_code == code, (result.output, result.exception)
    payload = json.loads(result.stdout)
    assert set(payload) == {"command", "status", "exit_code", "summary", "details"}
    assert payload["exit_code"] == code
    assert isinstance(payload["details"], dict)
    return payload


def write(path, text):
    path.write_text(text, encoding="utf-8")
    return path


def test_scan_redacts_key_and_entropy_and_ignores_uuid(tmp_path):
    fake_key = "sk-" + "test_only_0123456789"
    random_value = "aB7vQ2ZnY4XhM9R3fkT6eLsP1oW5"
    uuid = "123e4567-e89b-12d3-a456-426614174000"
    write(tmp_path / "settings.py",
          f'key = "{fake_key}"\nvalue = "{random_value}"\nidentifier = "{uuid}"\n')
    write(tmp_path / ".shipgateignore", "ignored.py\n")
    write(tmp_path / "ignored.py", fake_key)
    (tmp_path / "binary.bin").write_bytes(b"\x00" + fake_key.encode("utf-8"))
    payload = invoke("scan", tmp_path, code=1)
    assert payload["status"] == "FAIL"
    findings = payload["details"]["findings"]
    assert [(item["file"], item["line"], item["rule_type"]) for item in findings] == [
        ("settings.py", 1, "llm"), ("settings.py", 2, "high_entropy")
    ]
    for value, finding in zip((fake_key, random_value), findings, strict=True):
        assert value not in json.dumps(payload)
        assert finding["snippet"] == f"{value[:4]}****{value[-4:]}"
        assert finding["entropy"] > 0


def test_staged_scan_and_hook_backup(tmp_path):
    scanner.git(tmp_path, "init", "-q")
    tracked = write(tmp_path / "settings.py", 'key = "sk-' + 'synthetic0123456789"\n')
    scanner.git(tmp_path, "add", "settings.py")
    write(tracked, 'key = ""\n')
    assert invoke("scan", tmp_path)["status"] == "PASS"
    assert invoke("scan", tmp_path, "--staged", code=1)["status"] == "FAIL"
    hook = tmp_path / ".git" / "hooks" / "pre-commit"
    write(hook, "#!/usr/bin/env sh\nexit 0\n")
    paths = invoke("install-hook", tmp_path)["details"]
    assert Path(paths["backup"]).read_text(encoding="utf-8") == "#!/usr/bin/env sh\nexit 0\n"
    assert "shipgate scan . --staged" in hook.read_text(encoding="utf-8")
    assert invoke("install-hook", tmp_path)["details"]["backup"] is None


@contextmanager
def serve(routes):
    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            status, kind, body = routes.get(self.path, (404, "text/plain", b"missing"))
            self.send_response(status)
            self.send_header("Content-Type", kind)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *_):
            return None

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        thread = Thread(target=server.serve_forever)
        thread.start()
        try:
            yield f"http://127.0.0.1:{server.server_port}"
        finally:
            server.shutdown()
            thread.join()


def test_audit_real_chromium_catches_faults():
    html = b"""<!doctype html><html><body>
    <div class="hero-banner" style="width:600px">Overflow</div>
    <img src="/missing.png"><a href="/dead#anchor">dead</a><a href="/dead">duplicate</a>
    <script>console.error('audit fixture'); setTimeout(() => {throw Error('page fixture')}, 10)</script>
    </body></html>"""
    with serve({"/": (200, "text/html", html)}) as url:
        result = invoke("audit", url, code=1)
    assert result["status"] == "FAIL"
    details = result["details"]
    assert details["viewports"]["desktop"]["overflow"] == []
    mobile = details["viewports"]["mobile"]
    assert any(item["selector"] == "div.hero-banner" and item["pixels"] >= 210 for item in mobile["overflow"])
    assert {"url": f"{url}/missing.png", "status": 404} in mobile["network_errors"]
    assert mobile["images"][0]["url"] == f"{url}/missing.png"
    assert "audit fixture" in mobile["console_errors"]
    assert any("page fixture" in error for error in mobile["page_errors"])
    assert details["dead_links"] == [{"url": f"{url}/dead", "status": 404}]


def test_audit_large_asset_warns_without_blocking():
    routes = {
        "/": (200, "text/html", b'<!doctype html><link rel="stylesheet" href="/large.css">'),
        "/large.css": (200, "text/css", b"/*" + b" " * 2048 + b"*/"),
    }
    with serve(routes) as url:
        result = invoke("audit", url, "--viewports", "desktop", "--max-asset-kb", 1)
    assert result["status"] == "WARN"
    assert result["details"]["viewports"]["desktop"]["large_assets"] == [
        {"url": f"{url}/large.css", "bytes": 2052}
    ]


def test_pack_dependency_depth_and_budget(tmp_path):
    write(tmp_path / ".gitignore", "ignored.py\n")
    entry = write(tmp_path / "main.py", "import middle\nimport ignored\n")
    write(tmp_path / "ignored.py", "def ignored(): ...\n")
    write(tmp_path / "middle.py", "import leaf\ndef middle():\n    return 'MIDDLE_BODY'\n" + "# padding\n" * 200)
    write(tmp_path / "leaf.py", "def leaf(value: int) -> int:\n    return value * 42\n")
    output = tmp_path / "context.md"
    result = invoke("pack", entry, "--depth", 1, "--output", output)["details"]
    assert result["files"] == [
        {"file": "main.py", "distance": 0, "mode": "full"},
        {"file": "middle.py", "distance": 1, "mode": "full"},
        {"file": "leaf.py", "distance": 2, "mode": "skeleton"},
    ]
    context = output.read_text(encoding="utf-8")
    assert "MIDDLE_BODY" in context and "def leaf(value: int) -> int:" in context
    assert "return value * 42" not in context
    limited = invoke("pack", entry, "--depth", 1, "--max-tokens", 20, "--output", output)["details"]
    context = output.read_text(encoding="utf-8")
    assert limited["estimated_tokens"] == len(context) / 3.5 <= 20
    assert "MIDDLE_BODY" not in context


def test_memory_chinese_recall_and_idempotent_import(tmp_path):
    source = write(tmp_path / "memory.md", "# 页面故障\n移动端横向溢出可用 max-width 修复。\n"
                   "§ 数据库诊断\nSQLite WAL resolves database locks.\n")
    lesson = write(tmp_path / "lessons.jsonl",
                   '{"lesson":"Restart the reverse proxy after certificate rotation","tags":["tls"]}\n')
    db = tmp_path / "memory.db"
    assert invoke("memory", "add", source, "--db", db)["details"] == {"inserted": 2, "duplicates": 0}
    assert invoke("memory", "add", source, "--db", db)["details"] == {"inserted": 0, "duplicates": 2}
    assert invoke("memory", "add", lesson, "--db", db)["details"]["inserted"] == 1
    hit, = invoke("recall", "移动端横向溢出怎么修", "--top-k", 1, "--db", db)["details"]["results"]
    assert "max-width" in hit["content"]
    assert hit["source_path"] == str(source.resolve())
    assert hit["score"] == 2 / 61
    english, = invoke("recall", "certificate rotation", "--top-k", 1, "--db", db)["details"]["results"]
    assert english["tags"] == ["tls"]


@pytest.fixture
def release_fixture(tmp_path, monkeypatch):
    config = write(tmp_path / "shipgate.yaml", "remote_root: /srv/site\nkeep_releases: 2\n")
    write(tmp_path / ".env", "SSH_HOST=127.0.0.1\nSSH_USER=test\nVERIFY_URL=http://127.0.0.1/\n")
    for field in ("SSH_HOST", "SSH_USER", "VERIFY_URL", "REMOTE_ROOT", "KEEP_RELEASES", "HISTORY_PATH"):
        monkeypatch.delenv(field, raising=False)
    dist = tmp_path / "dist"
    dist.mkdir()
    write(dist / "index.html", "<html>Test</html>")
    root = PurePosixPath("/srv/site")
    previous = root / "releases" / "20000101_010101_aabbcc"
    sftp = Mock()
    sftp.readlink.return_value = str(previous)
    sftp.listdir_attr.return_value = [SimpleNamespace(filename=previous.name, st_mode=0o40755)]
    ssh = Mock()
    output = MagicMock()
    output.channel.recv_exit_status.return_value = 0
    output.__enter__ = Mock(return_value=output)
    output.__exit__ = Mock(return_value=False)
    ssh.exec_command.return_value = (Mock(), output, output)
    remote = deployer.Remote(ssh, sftp, root)

    @contextmanager
    def connect(_settings):
        yield remote

    monkeypatch.setattr(deployer, "connection", connect)
    return config, dist, previous, ssh, sftp


def test_deploy_dry_run_and_health_failure_rolls_back(release_fixture):
    config, dist, previous, ssh, sftp = release_fixture
    plan = invoke("deploy", dist, "--config", config, "--dry-run")["details"]
    assert not ssh.exec_command.called and not sftp.put.called
    assert re.fullmatch(r"\d{8}_\d{6}_[0-9a-f]{6}", plan["release_id"])
    assert plan["manifest"]["index.html"] == hashlib.sha256((dist / "index.html").read_bytes()).hexdigest()
    client = httpx.Client(transport=httpx.MockTransport(lambda request: httpx.Response(500)))
    with patch.object(deployer.httpx, "Client", return_value=client), patch.object(deployer.time, "sleep"):
        details = invoke("deploy", dist, "--config", config, code=1)["details"]
    assert details["verify_status"] == 500 and details["rolled_back"]
    assert details["restored_release"] == previous.name
    target = f"/srv/site/releases/{details['release_id']}"
    switches = [call.args[0] for call in ssh.exec_command.call_args_list if call.args[0].startswith("ln ")]
    assert switches == [
        f"ln -sfn {source} /srv/site/current_tmp && mv -Tf /srv/site/current_tmp /srv/site/current"
        for source in (target, previous)
    ]
    sftp.put.assert_called_once()
    assert sftp.put.call_args.args[1] == f"{target}/.shipgate.tar.gz"
    assert not (config.parent / "state" / "shipgate-releases.jsonl").exists()


def test_deploy_success_history_and_manual_rollback(release_fixture):
    config, dist, previous, _, sftp = release_fixture
    client = httpx.Client(transport=httpx.MockTransport(lambda request: httpx.Response(200, text="<html>")))
    with patch.object(deployer.httpx, "Client", return_value=client), patch.object(deployer.time, "sleep"):
        identifier = invoke("deploy", dist, "--config", config)["details"]["release_id"]
    target = previous.parent / identifier
    sftp.readlink.return_value = str(target)
    sftp.listdir_attr.return_value.append(SimpleNamespace(filename=identifier, st_mode=0o40755))
    assert invoke("history", "--config", config)["details"] == {
        "current": identifier, "releases": [identifier, previous.name]
    }
    assert invoke("rollback", "--config", config)["details"]["release_id"] == previous.name
    records = (config.parent / "state" / "shipgate-releases.jsonl").read_text(encoding="utf-8").splitlines()
    assert [json.loads(line)["action"] for line in records] == ["deploy", "rollback"]


def test_json_errors(tmp_path):
    assert invoke("pack", tmp_path / "missing.py", code=2)["status"] == "ERROR"
    assert invoke("recall", "test", "--top-k", 0, code=2)["status"] == "ERROR"
