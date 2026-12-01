import json
import socket
import subprocess
import sys
from pathlib import Path
from threading import Event
from time import monotonic
from unittest.mock import Mock, call

import httpx
import pytest
from playwright.sync_api import sync_playwright

from orchestrator.cli import main
from orchestrator.integrations.delivery import Delivery
from orchestrator.integrations.devpulse_client import DevPulseClient
from orchestrator.integrations.mobile_fix_parser import SCORES, apply_mobile_fix, visual_decision
from orchestrator.integrations.shipgate_bridge import ShipGateBridge


def response(verdict="PASS", severity=None, **updates):
    issue = dict(severity=severity, viewport="mobile", target="按钮", problem="文字溢出",
                 fix_hint="增加按钮宽度")
    issue.update(updates)
    return json.dumps(dict(verdict=verdict, scores=dict.fromkeys(SCORES, 4),
                           issues=[issue] if severity else []), ensure_ascii=False)


def audit(delivery):
    return delivery.audit("http://127.0.0.1:1", "desktop.png", "mobile.png", "before.png")


def setup_delivery(tmp_path, judge):
    pulse = DevPulseClient("", root=tmp_path)
    pulse.visual_diff = Mock(return_value=None)
    delivery = Delivery(tmp_path, ShipGateBridge(tmp_path), pulse, judge)
    return delivery


def test_devpulse_dead_port_is_nonfatal(tmp_path):
    screenshot = tmp_path / "image.png"
    screenshot.write_bytes(b"png")
    ledger = tmp_path / "ledger.log"
    ledger.write_text("ledger", encoding="utf-8")
    with socket.socket() as port:
        port.bind(("127.0.0.1", 0))
        pulse = DevPulseClient(f"http://127.0.0.1:{port.getsockname()[1]}", root=tmp_path)
        started = monotonic()
        assert pulse.heartbeat() is None
        assert pulse.sync_status("RUNNING") is None
        assert pulse.upload_ledger(ledger) is None
        assert pulse.visual_diff(screenshot, screenshot) is None
        assert monotonic() - started < 24


def test_shipgate_audit_failure_never_calls_paid_model(tmp_path, monkeypatch):
    calls = []

    def run(argv, **kwargs):
        calls.append(argv[1])
        assert "--json" in argv
        failed = argv[1] == "audit"
        return subprocess.CompletedProcess(
            argv, int(failed), json.dumps({"status": "FAIL" if failed else "PASS"}),
        )

    monkeypatch.setattr(subprocess, "run", run)
    judge = Mock()
    delivery = setup_delivery(tmp_path, judge)
    delivery.start("修复页面")
    assert audit(delivery)["verdict"] == "FAIL"
    assert calls == ["recall", "scan", "audit"]
    judge.assert_not_called()


def test_mobile_anchors_and_missing_or_corrupt_cache(tmp_path):
    regions = tmp_path / "state" / "latest_diff_regions.json"
    regions.parent.mkdir()
    regions.write_text(json.dumps([
        dict(id=1, x=30, y=40, w=50, h=60),
        dict(id=2, x=120, y=420, w=240, h=64),
    ]), encoding="utf-8")
    handoff = tmp_path / "HANDOFF.md"
    apply_mobile_fix("/fix #2 按钮太大", regions, handoff)
    text = handoff.read_text(encoding="utf-8")
    assert "[定位锚点 #2: x=120, y=420, w=240, h=64] 用户要求：按钮太大" in text
    assert "#1" not in text
    lines = apply_mobile_fix("/fix #1 #9 #1 请调整", regions, handoff)
    assert len(lines) == 2 and "无匹配框" in lines[1] and "请调整" in lines[1]
    regions.write_text("broken", encoding="utf-8")
    assert "无匹配框" in apply_mobile_fix("/fix #2 保留意见", regions, handoff)[0]
    with pytest.raises(ValueError):
        apply_mobile_fix("/fix", regions, handoff)


def test_second_repeat_minor_passes_and_notifies_with_report(tmp_path, monkeypatch):
    monkeypatch.setattr(ShipGateBridge, "_run", Mock(return_value=None))
    judge = Mock(side_effect=[response("FAIL", "minor"), response("FAIL", "minor", fix_hint="加宽")])
    delivery = setup_delivery(tmp_path, judge)
    report = tmp_path / "battle_report.png"
    delivery.pulse.visual_diff.return_value = report
    delivery.pulse.notify_review = Mock()
    delivery.webhook_url = "http://127.0.0.1:1"
    delivery.start("页面改版")
    assert audit(delivery)["verdict"] == "FAIL"
    delivery.pulse.notify_review.assert_not_called()
    assert audit(delivery)["verdict"] == "PASS_WITH_MINORS"
    delivery.pulse.notify_review.assert_called_once_with(delivery.webhook_url, report)


def test_blockers_override_and_new_minors_reset_comparison():
    verdict, blockers, previous = visual_decision(response("PASS", "blocker"))
    assert verdict == "FAIL" and blockers[0]["target"] == "按钮" and previous == []
    _, _, previous = visual_decision(response("FAIL", "minor"))
    assert visual_decision(response("FAIL", "minor", problem="颜色偏淡"), previous)[0] == "FAIL"
    with pytest.raises(ValueError):
        visual_decision('```json\n{}\n```')
    with pytest.raises(ValueError):
        visual_decision(response().replace('"mobile_layout": 4', '"mobile_layout": true'))


def test_resolved_lesson_is_appended_and_indexed(tmp_path, monkeypatch):
    delivery = setup_delivery(tmp_path, Mock(side_effect=[response("PASS", "blocker"), response()]))
    monkeypatch.setattr(delivery.bridge, "pre_audit", Mock(return_value=None))
    delivery.bridge.executable = str(Path(sys.executable).with_name("shipgate.exe")) if sys.platform == "win32" else "shipgate"
    delivery.start("修复导航按钮")
    assert audit(delivery)["verdict"] == "FAIL"
    handoff = delivery.handoff.read_text(encoding="utf-8")
    assert "按钮 | 文字溢出 | 增加按钮宽度" in handoff
    assert "blocker" not in handoff and "mobile" not in handoff
    assert audit(delivery)["verdict"] == "PASS"
    ledger = tmp_path / "history" / "lessons.jsonl"
    lesson, = map(json.loads, ledger.read_text(encoding="utf-8").splitlines())
    assert lesson["problem"] == "文字溢出" and lesson["verdict"] == "PASS"
    recalled = delivery.bridge.before_task("导航按钮", delivery.handoff)
    assert recalled["details"]["results"]
    assert "历史避坑提醒" in delivery.handoff.read_text(encoding="utf-8")
    delivery.bridge.on_fix_resolved(lesson)
    assert len(ledger.read_text(encoding="utf-8").splitlines()) == 1


def test_shipgate_unavailable_and_approval(tmp_path, monkeypatch):
    delivery = setup_delivery(tmp_path, Mock(return_value=response()))
    gateway = Mock(side_effect=[
        OSError(), subprocess.CompletedProcess([], 2, ""), subprocess.CompletedProcess([], 2, ""),
        subprocess.CompletedProcess([], 0, '{"status":"PASS"}'),
    ])
    monkeypatch.setattr(subprocess, "run", gateway)
    delivery.start("task")
    dist = tmp_path / "dist"
    dist.mkdir()
    with pytest.raises(ValueError):
        delivery.mobile("/ok", dist)
    assert audit(delivery)["verdict"] == "PASS"
    assert delivery.mobile("/ok", dist)["status"] == "PASS"
    assert gateway.call_args.args[0][1:] == ["deploy", str(dist), "--json"]
    with pytest.raises(ValueError):
        delivery.mobile("/ok", dist)


def test_devpulse_http_contract_and_diff_artifacts(tmp_path, monkeypatch):
    requests = []
    png = b"\x89PNG\r\n\x1a\nreport"
    regions = [dict(id=1, x=1, y=2, w=3, h=4)]
    client = httpx.Client

    def route(request):
        requests.append(request)
        assert request.headers["X-API-Key"] == "test-key"
        if request.url.path == "/api/visual/diff":
            assert b'name="before"' in request.content and b'name="after"' in request.content
            return httpx.Response(200, json={"battle_report_png": "/api/visual/report.png", "regions": regions})
        if request.url.path == "/api/visual/report.png":
            return httpx.Response(200, content=png)
        return httpx.Response(503)

    monkeypatch.setattr(httpx, "Client", lambda **kw: client(transport=httpx.MockTransport(route), **kw))
    pulse = DevPulseClient("http://127.0.0.1", "test-key", tmp_path)
    shot = tmp_path / "image.png"
    shot.write_bytes(png)
    assert pulse.visual_diff(shot, shot).read_bytes() == png
    assert json.loads(pulse.regions_path.read_text(encoding="utf-8")) == regions
    assert pulse.sync_status("RUNNING") is None
    for req, read in zip(requests, (15, 15, 5), strict=True):
        assert req.extensions["timeout"]["connect"] == 2
        assert req.extensions["timeout"]["read"] == read


def test_background_transition_and_heartbeat(tmp_path):
    pulse = DevPulseClient("http://127.0.0.1:1", root=tmp_path, heartbeat_interval=0.1)
    started, release = Event(), Event()
    ledger = tmp_path / "logs" / "run_ledger.log"
    ledger.parent.mkdir()
    ledger.touch()

    def heartbeat():
        started.set()
        release.wait(3)

    pulse.heartbeat = Mock(side_effect=heartbeat)
    pulse.sync_status = Mock()
    pulse.upload_ledger = Mock()
    try:
        pulse.transition("RUNNING", "worker", "task")
        assert started.wait(2)
        pulse.transition("PASS", "worker", "task")
        pulse.sync_status.assert_not_called()
    finally:
        release.set()
        pulse.close(timeout=3)
    assert pulse.sync_status.call_args_list == [
        call("RUNNING", "worker", "task"), call("PASS", "worker", "task"),
    ]
    assert pulse.upload_ledger.call_count == 2


def test_delivery_cli_coordinates(tmp_path, capsys, monkeypatch):
    for name in ("DEVPULSE_URL", "DEVPULSE_API_KEY", "JJH_VISUAL_REVIEW_WEBHOOK_URL"):
        monkeypatch.delenv(name, raising=False)
    base = ["delivery", "--repo", str(tmp_path)]
    assert main([*base, "start", "task"]) == 0
    assert main([*base, "mobile", "/fix #9 调整"]) == 0
    result = json.loads(capsys.readouterr().out.splitlines()[-1])
    assert "无匹配框" in result["anchors"][0]


def test_static_widget_in_browser():
    path = Path(__file__).resolve().parents[1] / "frontend_widgets" / "devpulse-client.js"
    assert path.stat().st_size < 3000
    responses = iter((200, 429, None))
    requests = []

    def route_request(route):
        path = route.request.url.split("/", 3)[-1]
        if path == "widget.js":
            route.fulfill(body=script, content_type="application/javascript; charset=utf-8")
        elif path == "index":
            route.fulfill(content_type="text/html; charset=utf-8", body=html)
        elif path == "api/status":
            route.fulfill(json={"state": "online"})
        elif path == "api/visit":
            requests.append(route.request.post_data_json)
            route.fulfill(json={"ok": True})
        elif path == "api/contact":
            requests.append(route.request.post_data_json)
            status = next(responses)
            if status is None:
                route.abort()
            else:
                route.fulfill(status=status, json={})
        else:
            route.abort()

    script = path.read_text(encoding="utf-8")
    html = """
        <script src="/widget.js" data-api-base="http://127.0.0.1"></script>
        <span data-devpulse-status></span>
        <form data-devpulse-contact><input name="name" value="A">
        <input name="contact" value="B"><input name="message" value="C">
        <button>Send</button></form>
    """
    with sync_playwright() as playwright, playwright.chromium.launch() as browser:
        page = browser.new_page()
        page.route("**/*", route_request)
        page.goto("http://127.0.0.1/index")
        page.wait_for_selector('[data-devpulse-status="online"]')
        assert page.locator('[name="website"]').is_hidden()
        for feedback in ("消息已发送", "发送过于频繁", "网络连接失败"):
            page.get_by_role("button").click()
            page.get_by_text(feedback, exact=False).wait_for(timeout=5000)
    assert requests == [{"path": "/index", "referrer": ""}] + [
        {"name": "A", "contact": "B", "message": "C", "website": ""},
    ] * 3
