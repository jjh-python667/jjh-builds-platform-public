import asyncio
import hashlib
import io
import json
import re
import subprocess
import sys
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from PIL import Image, ImageDraw

ROOT = Path(__file__).resolve().parents[1]
SERVICE = ROOT / "services" / "devpulse"
sys.path.insert(0, str(SERVICE))

from app.config import Settings
from app.main import create_app
from app.services import monitor

KEY = {"X-API-Key": "devpulse-test-key"}
CLIENT = {"X-Forwarded-For": "192.0.2.23, 192.0.2.42"}


@pytest.fixture
def client(tmp_path):
    settings = Settings(
        _env_file=None, api_key=KEY["X-API-Key"], ip_hash_salt="test-salt",
        data_dir=tmp_path, monitor_url="http://monitor.invalid", webhook_url=None,
        origins=("https://site.example.invalid",), trusted_proxies=("testclient",),
    )
    with TestClient(create_app(settings, schedule=False)) as client:
        yield client


def test_visit_counts_and_stores_only_salted_hash(client):
    for path in ("/", "/docs"):
        assert client.post("/api/visit", json={"path": path}, headers=CLIENT).status_code == 200
    stats = client.get("/api/stats").json()
    assert stats == {
        "total_pv": 2, "total_uv": 1, "today_pv": 2, "today_uv": 1,
        "top_paths": [{"path": "/", "visits": 1}, {"path": "/docs", "visits": 1}],
    }
    with client.app.state.db.connect() as db:
        expected = hashlib.sha256(b"test-salt192.0.2.23").hexdigest()
        assert {row[0] for row in db.execute("SELECT ip_hash FROM visits")} == {expected}
        assert "192.0.2.23" not in "\n".join(db.iterdump())
        assert db.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
        assert db.execute("PRAGMA synchronous").fetchone()[0] == 1
        assert db.execute("PRAGMA busy_timeout").fetchone()[0] == 5000


def test_contact_honeypot_and_per_ip_rate_limit(client, monkeypatch):
    messages = []

    async def notify(url, event, target):
        messages.append((event, target))

    monkeypatch.setattr("app.routers.site.notify", notify)
    payload = {"name": "Tester", "contact": "tester@example.invalid", "message": "Hi"}
    response = client.post("/api/contact", json={**payload, "website": "bot"}, headers=CLIENT)
    assert response.status_code == 200
    with client.app.state.db.connect() as db:
        assert db.execute("SELECT count(*) FROM contacts").fetchone()[0] == 0
    assert messages == []
    assert [
        client.post("/api/contact", json=payload, headers=CLIENT).status_code
        for _ in range(3)
    ] == [200, 200, 429]
    with client.app.state.db.connect() as db:
        assert db.execute("SELECT count(*) FROM contacts").fetchone()[0] == 2
    assert messages == [("contact_received", "site")] * 2
    assert client.post(
        "/api/contact", json=payload, headers={"X-Forwarded-For": "192.0.2.24"}
    ).status_code == 200


def test_monitor_alerts_once_and_recovers(client, monkeypatch):
    statuses = iter([503, 503, 503, 200])
    messages = []

    async def probe(url):
        return next(statuses), 12.5

    async def notify(url, event, target):
        messages.append((event, target))

    monkeypatch.setattr(monitor, "probe", probe)
    monkeypatch.setattr(monitor, "notify", notify)

    async def run():
        observer = client.app.state.monitor
        await observer.check_once()
        assert messages == []
        await observer.check_once()
        await observer.check_once()
        assert messages == [("failure", "site:http://monitor.invalid/")]
        await observer.check_once()

    asyncio.run(run())
    assert messages == [("failure", "site:http://monitor.invalid/"), ("recovered", "site:http://monitor.invalid/")]
    with client.app.state.db.connect() as db:
        assert tuple(db.execute("SELECT fail_count, is_alerting FROM alert_states").fetchone()) == (0, 0)
    summary = client.get("/api/ledger/summary").json()
    assert summary["latest_check"]["status_code"] == 200
    assert len(summary["recent_checks"]) == 4


def test_ledger_upload_deduplicates_and_aggregates(client):
    line = "2026-11-25 09:30:00 | worker-a | build | abc123 | 185s | ¥0.12"
    payload = (line + "\nmalformed\n").encode("utf-8")
    for inserted in (1, 0):
        response = client.post("/api/ledger/upload", content=payload, headers=KEY)
        assert response.status_code == 200
        assert response.json() == {"inserted": inserted, "duplicated": 1 - inserted, "skipped": 1}
    summary = client.get("/api/ledger/summary").json()
    assert summary["total_cost_cny"] == summary["by_node"][0]["total_cost_cny"] == 0.12
    assert summary["total_duration_sec"] == 185
    assert summary["task_count"] == summary["by_day"][0]["task_count"] == 1
    assert summary["recent_entries"][0]["commit_id"] == "abc123"
    assert summary["totals"] == {"runs": 1, "duration_sec": 185, "cost_cny": 0.12}
    assert summary["recent"] == summary["recent_entries"]
    assert summary["workers"] == [{"worker": "worker-a", "runs": 1}]
    assert summary["days"] == [{"day": "2026-11-25", "runs": 1}]
    assert summary["nodes"] == summary["active_nodes"]


def screenshots(tmp_path):
    before = Image.new("RGB", (800, 600), "#1E242B")
    after = Image.new("RGB", (800, 720), "#1E242B")
    draw = ImageDraw.Draw(after)
    draw.rectangle((90, 75, 190, 150), fill="#FFFF60")
    draw.rectangle((540, 470, 690, 530), fill="#90EFFF")
    paths = [tmp_path / "before.png", tmp_path / "after.png"]
    for image, path in zip((before, after), paths):
        image.save(path)
    return paths


def test_visual_diff_returns_two_numbered_regions_and_battle_report(client, tmp_path):
    before, after = screenshots(tmp_path)
    response = client.post("/api/visual/diff", headers=KEY, files={
        "before": ("before.png", before.read_bytes(), "image/png"),
        "after": ("after.png", after.read_bytes(), "image/png"),
    })
    assert response.status_code == 200, response.text
    report = response.json()
    assert report["image_size"] == {"width": 800, "height": 720}
    assert [region["id"] for region in report["regions"]] == [1, 2]
    for region, (center_x, center_y) in zip(report["regions"], [(140, 110), (615, 500)]):
        x, y, w, h = (region[key] for key in ("x", "y", "w", "h"))
        assert 0 <= x <= center_x < x + w <= 800
        assert 0 <= y <= center_y < y + h <= 720
        assert region["area"] == w * h
    png = client.get(report["battle_report_png"], headers=KEY)
    assert png.status_code == 200 and png.content
    with Image.open(io.BytesIO(png.content)) as image:
        assert image.format == "PNG"
        assert image.size == (1604, 800)
    assert client.get(report["report_json"], headers=KEY).json()["regions"] == report["regions"]
    assert client.get(report["battle_report_png"]).status_code == 401
    assert re.fullmatch(r"/api/visual/[a-f0-9]{32}/battle_report\.png", report["image_url"])
    assert client.get(report["image_url"], headers=KEY).content == png.content
    assert client.get(report["image_url"]).status_code == 401
    assert client.get(report["report_url"], headers=KEY).json()["regions"] == report["regions"]


def test_visual_cli(tmp_path):
    before, after = screenshots(tmp_path)
    output = tmp_path / "cli"
    result = subprocess.run(
        [sys.executable, "-m", "app.services.diff_engine", str(before), str(after), "--out", str(output)],
        cwd=SERVICE, capture_output=True, encoding="utf-8", errors="replace", timeout=30,
    )
    assert result.returncode == 0, result.stderr
    assert len(json.loads((output / "report.json").read_text(encoding="utf-8"))["regions"]) == 2
    assert (output / "battle_report.png").stat().st_size > 0


def test_status_heartbeat_auth_and_dashboard(client):
    assert client.get("/api/status").json()["state"] == "idle"
    assert client.post("/api/status", headers={"X-API-Key": "wrong"}, json={"state": "busy"}).status_code == 401
    payload = {"state": "busy", "worker": "worker-a", "task": "build"}
    response = client.post("/api/status", headers=KEY, json=payload)
    assert response.status_code == 200
    assert response.json() == {"ok": True, **client.get("/api/status").json()}
    duplicate = [("X-API-Key", KEY["X-API-Key"])] * 2
    assert client.post("/api/status", headers=duplicate, json=payload).status_code == 401
    assert client.get("/api/status").json()["task"] == "build"
    heartbeat = {"node_id": "worker-a", "mem_free_mb": 240}
    assert client.post("/api/heartbeat", json=heartbeat).status_code == 401
    assert client.post("/api/heartbeat", headers=KEY, json=heartbeat).status_code == 200
    assert client.post("/api/heartbeat", headers=KEY, json={**heartbeat, "mem_free_mb": 320}).status_code == 200
    nodes = client.get("/api/ledger/summary").json()["active_nodes"]
    assert [(node["node_id"], node["mem_free_mb"]) for node in nodes] == [("worker-a", 320)]
    response = client.get("/api/status", headers={"Origin": "https://site.example.invalid"})
    assert response.headers["access-control-allow-origin"] == "https://site.example.invalid"
    response = client.get("/api/status", headers={"Origin": "https://foreign.example.invalid"})
    assert "access-control-allow-origin" not in response.headers
    assert "Recent ledger entries" in client.get("/dashboard").text

def test_untrusted_forwarded_header_and_referrer_privacy(tmp_path):
    settings = Settings(_env_file=None, api_key="test", ip_hash_salt="test-salt", data_dir=tmp_path)
    with TestClient(create_app(settings, schedule=False)) as client:
        for ip in ("192.0.2.20", "192.0.2.21"):
            response = client.post("/api/visit", headers={"X-Forwarded-For": ip}, json={
                "path": "/", "referrer": "https://user:private@site.example.invalid/private?token=hidden"
            })
            assert response.status_code == 200
        assert client.get("/api/stats").json()["total_uv"] == 1
        with client.app.state.db.connect() as db:
            assert {row[0] for row in db.execute("SELECT referrer FROM visits")} == {"site.example.invalid"}
        payload = {"name": "Tester", "contact": "private", "message": "private"}
        for number, result in enumerate((200, 200, 429)):
            response = client.post("/api/contact", json=payload, headers={
                "X-Forwarded-For": f"192.0.2.{number + 20}"
            })
            assert response.status_code == result


def test_legacy_configuration_names(tmp_path, monkeypatch):
    for variable in ("API_KEY", "DATA_DIR", "CORS_ORIGINS", "TRUSTED_PROXIES"):
        monkeypatch.delenv(variable, raising=False)
    monkeypatch.setenv("DEVPULSE_API_KEY", "legacy")
    monkeypatch.setenv("DEVPULSE_DATA", str(tmp_path))
    monkeypatch.setenv("DEVPULSE_ORIGINS", "https://example.invalid, https://site.example.invalid")
    monkeypatch.setenv("DEVPULSE_TRUSTED_PROXIES", "127.0.0.1")
    monkeypatch.setenv("IP_HASH_SALT", "salt")
    settings = Settings(_env_file=None)
    assert settings.api_key.get_secret_value() == "legacy"
    assert settings.data_dir == tmp_path
    assert len(settings.origins) == 2 and settings.trusted_proxies == ("127.0.0.1",)
    monkeypatch.setenv("API_KEY", "current")
    assert Settings(_env_file=None).api_key.get_secret_value() == "current"


def test_upload_limits(client):
    assert client.post(
        "/api/ledger/upload", headers=KEY, content=b"x" * 256_001
    ).status_code == 413

    def image(size):
        stream = io.BytesIO()
        Image.new("RGB", size).save(stream, format="PNG")
        return stream.getvalue()

    small = image((10, 10))
    large = image((3000, 3000))
    wide = image((4000, 100))
    tall = image((100, 4000))
    for before, after in ((small, b"x" * 8_000_001), (small, large), (wide, tall)):
        assert client.post("/api/visual/diff", headers=KEY, files={
            "before": ("before.png", before), "after": ("after.png", after)
        }).status_code == 413


def test_diff_detects_equal_luma_color_change(client):
    images = []
    for color in ((255, 0, 0), (0, 130, 0)):
        picture = Image.new("RGB", (100, 100), "#1E242B")
        ImageDraw.Draw(picture).rectangle((20, 20, 65, 65), fill=color)
        stream = io.BytesIO()
        picture.save(stream, format="PNG")
        images.append(stream.getvalue())
    result = client.post("/api/visual/diff", headers=KEY, files={
        "before": ("before.png", images[0]), "after": ("after.png", images[1])
    })
    assert result.status_code == 200
    assert len(result.json()["regions"]) == 1
