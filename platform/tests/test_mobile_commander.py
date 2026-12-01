"""Read-only 18767 mobile commander. These tests never dial 18767."""
import json
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import threading

import pytest

from pathlib import Path

from tools import evolution_client, jjh_mobile_commander_readonly as commander
from tools.jjh_mobile_commander_readonly import FailLoud


TOKEN = "operator-token-for-isolated-test"
VMS = ("VM-vm-alpha", "VM-vm-beta", "VM-vm-gamma")
PROVIDERS = ("antigravity_vm", "codex_local", "cursor_agent", "grokbot_bob", "grok")


class _Plane(BaseHTTPRequestHandler):
    def do_GET(self):
        self.server.calls.append(("GET", self.path, self.headers.get("Authorization")))
        body = self.server.routes.get(self.path)
        if body is None:
            self._send(404, {"error": "NOT_FOUND"})
            return
        self._send(200, body)

    def do_POST(self):
        self.server.calls.append(("POST", self.path, self.headers.get("Authorization")))
        self._send(500, {"error": "WRITE_NOT_EXPECTED"})

    def _send(self, status, body):
        raw = json.dumps(body).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def log_message(self, fmt, *args):
        return


@pytest.fixture
def plane():
    server = ThreadingHTTPServer(("127.0.0.1", 0), _Plane)
    server.calls = []
    server.routes = {}
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield server
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def _base(server):
    return f"http://127.0.0.1:{server.server_address[1]}"


def _run(monkeypatch, server, *args):
    monkeypatch.setenv("JJH_OPERATOR_TOKEN", TOKEN)
    monkeypatch.delenv("JJH_PLATFORM_BASE", raising=False)
    return commander.main([*args, "--base", _base(server), "--timeout", "2"])


def test_defaults_refuse_retired_port_and_do_not_dial():
    assert commander.DEFAULT_BASE == "http://127.0.0.1:18767"
    assert evolution_client.DEFAULT_BASE == "http://127.0.0.1:18767"
    with pytest.raises(FailLoud) as raised:
        commander.loopback_base("http://127.0.0.1:18765")
    assert raised.value.code == "BASE_RETIRED"
    with pytest.raises(FailLoud) as raised:
        commander.loopback_base("http://192.0.2.8:18767")
    assert raised.value.code == "BASE_NOT_LOOPBACK"


def test_evolution_receipt_points_at_the_studio_chronicle():
    source = (Path(__file__).resolve().parents[1] / "tools" / "jjh_evolution.py").read_text(encoding="utf-8")
    assert "/v24/#audit" not in source
    assert "/?chronicle" in source
    assert "18765" not in source


def test_status_reads_18767_snapshots_without_power_or_refresh(monkeypatch, plane, capsys):
    plane.routes["/healthz"] = {"status": "ok"}
    plane.routes["/v2/admin/health"] = {
        "status": "DEGRADED", "mock_execution": True, "real_channels": "BLOCKED",
        "metrics": {"uptime_seconds": 3.2},
    }
    for name in VMS:
        plane.routes[f"/v2/admin/local-vms/snapshots?name={name}"] = {
            "name": name, "powered_off": True,
            "snapshots": [{"id": "Role-Agent", "name": "Role-Agent"}],
        }
    assert _run(monkeypatch, plane, "/status") == 0
    card = capsys.readouterr().out
    assert "18767 /status" in card and "power=off" in card and "Role-Agent" in card
    methods = {call[0] for call in plane.calls}
    paths = [call[1] for call in plane.calls]
    assert methods == {"GET"}
    assert "/healthz" in paths
    assert not any("refresh=1" in path or "/v24" in path or "engines/antigravity_vm" in path for path in paths)
    health = next(call for call in plane.calls if call[1] == "/healthz")
    assert health[2] is None
    admin = next(call for call in plane.calls if call[1] == "/v2/admin/health")
    assert admin[2] == "Bearer " + TOKEN


def test_models_uses_provider_registry_shape(monkeypatch, plane, capsys):
    plane.routes["/api/providers"] = {"providers": [
        {"id": provider_id, "label": provider_id, "status": "reserved" if provider_id == "grok" else "active",
         "eligible": provider_id != "grok", "capability": "reserved" if provider_id == "grok" else "executor"}
        for provider_id in PROVIDERS
    ], "selected": "codex_local"}
    assert _run(monkeypatch, plane, "/models", "--json") == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["plane"] == "18767"
    assert payload["calls"][0]["path"] == "/api/providers"
    assert [item["id"] for item in payload["items"]] == list(PROVIDERS)
    assert "surface=engines" not in payload["calls"][0]["path"]


def test_logs_and_approvals_are_get_only(monkeypatch, plane, capsys):
    plane.routes["/v2/admin/audit?limit=20"] = [{
        "type": "evolution.approval_required", "task_id": None, "subject_id": "operator",
        "created_at": 1700000000, "event_id": "evt-1", "token": "must-not-leak",
    }]
    approval = "eva_" + "ab" * 16
    plane.routes["/v2/admin/evolution/approvals"] = {
        "enabled": True, "push": "disabled",
        "items": [{
            "approval_id": approval, "title": "独立复核", "status": "awaiting_approval",
            "push_status": "disabled", "approval_link": "/?chronicle#evolution-approval-" + approval,
        }],
    }
    assert _run(monkeypatch, plane, "/logs") == 0
    logs = capsys.readouterr().out
    assert "18767 /logs" in logs and "must-not-leak" not in logs
    assert _run(monkeypatch, plane, "/evolution-approvals") == 0
    card = capsys.readouterr().out
    assert f"POST /v2/admin/evolution/approvals/{approval}" in card
    assert "does not submit" in card
    assert "/v24/" not in card
    assert not any(call[0] == "POST" for call in plane.calls)


def test_radar_keeps_seven_axes_and_lists_pending_without_a_zero(monkeypatch):
    captured = {}

    def fake(base, path, headers, timeout):
        captured["path"] = path
        latest = captured["latest"]
        return {"path": path, "status": 200, "elapsed_ms": 1, "started": "t", "finished": "t",
                "body": {"latest": latest, "history": [], "push": "disabled", "background_error": None}}

    monkeypatch.setattr(commander, "request_json", fake)
    captured["latest"] = {
        "snapshot_id": 7, "computed_at": "2026-11-30T00:00:00+08:00",
        "axes": [{"id": "interaction", "label": "交互", "score": 76.2, "delta": None, "coverage": 40}],
    }
    card, payload = commander.cmd_evolution("radar", "http://127.0.0.1:9", "token", 1)
    assert captured["path"] == "/v2/admin/evolution/radar?limit=2"
    assert "交互  76.2  首次" in card and "待激活" not in card and "10d-v1" not in card
    captured["latest"] = {
        "snapshot_id": 8, "computed_at": "2026-12-01T00:00:00+08:00", "scoring_version": "10d-v1",
        "axes": [
            {"id": "interaction", "label": "交互", "score": 70, "delta": -6.2, "coverage": 40, "status": "已激活"},
            {"id": "local_bridge", "label": "本地桥接可靠性", "score": 80, "delta": 1, "coverage": 50, "status": "待复验"},
        ],
        "dimensions": [
            {"id": "interaction", "label": "交互", "status": "已激活"},
            {"id": "local_bridge", "label": "本地桥接可靠性", "status": "待复验"},
            {"id": "workflow_loop", "label": "工作流执行闭环", "status": "未采样"},
        ],
        "pending_dimensions": [{"id": "channel_metering", "label": "跨渠道计量质量", "status": "待激活"}],
    }
    card, _ = commander.cmd_evolution("radar", "http://127.0.0.1:9", "token", 1)
    assert "scoring  10d-v1" in card
    assert "本地桥接可靠性  80  +1  证据覆盖 50%  待复验" in card
    assert "工作流执行闭环  未采样" in card
    assert "跨渠道计量质量  待激活" in card
    assert "跨渠道计量质量  0" not in card
    captured["latest"] = None
    card, _ = commander.cmd_evolution("radar", "http://127.0.0.1:9", "token", 1)
    assert "未采样" in card
    assert payload["plane"] == "18767"


def test_missing_token_and_unknown_command_fail_before_network(monkeypatch, capsys):
    monkeypatch.delenv("JJH_OPERATOR_TOKEN", raising=False)
    monkeypatch.delenv("JJH_OPERATOR_TOKEN_FILE", raising=False)
    assert commander.main(["/status", "--base", "http://127.0.0.1:9"]) == 1
    assert json.loads(capsys.readouterr().err)["error"] == "AUTH_REQUIRED"
    monkeypatch.setenv("JJH_OPERATOR_TOKEN", TOKEN)
    assert commander.main(["/nope", "--base", "http://127.0.0.1:9"]) == 1
    assert json.loads(capsys.readouterr().err)["error"] == "UNKNOWN_COMMAND"


def test_healthz_handler_is_public_on_the_mainline():
    source = (Path(__file__).resolve().parents[1] / "core" / "http_api.py").read_text(encoding="utf-8")
    assert 'path == "/healthz"' in source
    assert '{"status": "ok"}' in source


def test_redact_hides_token_text():
    assert commander.redact({"token": "secret-value", "status": "ok"})["token"] == "<redacted>"
