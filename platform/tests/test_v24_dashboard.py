"""V2.4 control-center dashboard + admin HTTP checks (loopback only).

These tests start the real ``LocalServer`` with a persistent ``PlatformV24``
gateway in a temporary state directory. They make no network requests outside
127.0.0.1, create no listeners beyond the test server, and use only synthetic
random legacy keys plus the deterministic V2.4 subject tokens supplied to the
platform bootstrap.
"""
from contextlib import contextmanager
from http.client import HTTPConnection
import json
from pathlib import Path
import re
from secrets import token_urlsafe
from tempfile import TemporaryDirectory
from threading import Thread
import unittest

from playwright.sync_api import expect, sync_playwright

from core.http_api import LocalServer
from core.service import Platform
from core.v24_platform import PlatformV24


SUBJECTS = ("grokbot", "codex", "deepseek", "claude-cage", "mock-agent",
            "chatgpt-review", "operator")
WEB = Path(__file__).resolve().parent.parent / "core" / "web"

MODULE_IDS = (
    "overview", "projects", "agents", "tasks", "executions", "approvals", "handoffs",
    "messages", "services", "alerts", "models", "costs", "audit", "locks", "outbox",
    "health", "config", "local-vms", "browser", "dual-track", "dispatch", "ai-eco",
)

OVERVIEW_KEYS = {"project", "tasks", "agents_online", "executions_running", "outbox",
                 "workspace_locks_held", "handoffs_offered", "models", "health",
                 "real_integrations", "mock_label"}
HEALTH_KEYS = {"status", "checks", "mock_execution", "real_channels"}
COST_KEYS = {"currency", "cost_source", "items"}
CONFIG_KEYS = {"project", "state_root", "database", "limits", "scopes", "channels",
               "real_integrations", "models"}

# path -> required top-level keys for a JSON object, or "list" for a JSON array
ADMIN_ENDPOINTS = {
    "/v2/admin/overview": OVERVIEW_KEYS,
    "/v2/projects": "list",
    "/v2/admin/budgets": "list",
    "/v2/admin/tasks": "list",
    "/v2/admin/executions": "list",
    "/v2/admin/approvals": "list",
    "/v2/admin/handoffs": "list",
    "/v2/admin/messages": {"items", "page", "page_size", "total"},
    "/v2/admin/services": "list",
    "/v2/admin/alerts": "list",
    "/v2/admin/models": "list",
    "/v2/admin/costs": COST_KEYS,
    "/v2/admin/audit": "list",
    "/v2/admin/locks": "list",
    "/v2/admin/outbox": "list",
    "/v2/admin/health": HEALTH_KEYS,
    "/v2/admin/config": CONFIG_KEYS,
}
AGENT_ENDPOINT = "/v2/agents"
AGENT_KEYS = {"agent_id", "subject_id", "name", "kind", "provider", "model_id",
              "capabilities", "project_grants", "status"}


class DashboardHTTPTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        platform = Platform(temp.name)
        self.addCleanup(platform.close)
        self.operator_key, self.reviewer_key = token_urlsafe(32), token_urlsafe(32)
        self.tokens = {subject: (subject.replace("-", "_") + "x" * 40)[:40]
                       for subject in SUBJECTS}
        self.gateway = PlatformV24(platform, tokens=self.tokens)
        self.server = LocalServer(0, platform, self.operator_key, self.reviewer_key,
                                  platform_v24=self.gateway)
        self.addCleanup(self.server.server_close)
        thread = Thread(target=self.server.serve_forever, kwargs={"poll_interval": 0.01})
        thread.start()
        self.addCleanup(thread.join)
        self.addCleanup(self.server.shutdown)

    # ---------------------------------------------------------------- helper
    def request(self, method, path, status, token=None, data=None):
        client = HTTPConnection("127.0.0.1", self.server.server_port, timeout=5)
        headers = {}
        if token is not None:
            headers["Authorization"] = "Bearer " + token
        if data is not None:
            headers["Content-Type"] = "application/json"
        try:
            client.request(method, path, json.dumps(data) if data is not None else None,
                           headers)
            response = client.getresponse()
            raw = response.read()
            self.assertEqual(response.status, status, raw)
            mime = response.getheader("Content-Type") or ""
            if "application/json" in mime:
                return json.loads(raw)
            return {"body": raw, "type": mime}
        finally:
            client.close()

    def admin(self, path):
        return self.request("GET", path, 200, token=self.tokens["operator"])

    @contextmanager
    def browser_page(self):
        with sync_playwright() as playwright, playwright.chromium.launch() as browser:
            page = browser.new_page()
            errors = []
            page.on("pageerror", lambda error: errors.append(str(error)))
            page.goto(f"http://127.0.0.1:{self.server.server_port}/legacy")
            yield page
            self.assertEqual(errors, [])

    # ---------------------------------------------------------------- static
    def test_static_dashboard_assets_are_served(self):
        for path, mime in (("/legacy/", "text/html; charset=utf-8"),
                           ("/legacy", "text/html; charset=utf-8"),
                           ("/v24.css", "text/css; charset=utf-8"),
                           ("/v24.js", "text/javascript; charset=utf-8")):
            response = self.request("GET", path, 200)
            self.assertEqual(response["type"], mime, path)
            self.assertTrue(response["body"], path)
        html = self.request("GET", "/legacy", 200)["body"].decode("utf-8")
        for ident in MODULE_IDS:
            self.assertIn(f'data-module="{ident}"', html)
        primary = re.search(r'<div class="primary-nav">(.*?)</div>', html, flags=re.S)
        self.assertIsNotNone(primary)
        self.assertEqual(re.findall(r'data-module="([^"]+)"', primary[1]),
                         ["overview", "local-vms", "browser", "dual-track", "dispatch", "ai-eco"])
        self.assertRegex(html, r'<details id="ops-nav-group"[^>]*\bclass="ops-nav-group">')
        self.assertIn("SCOPE-CHECKED", html)
        self.assertIn('/v24.js', html)
        self.assertIn('/v24.css', html)
        # static assets and the shell are readable without a token (login happens in JS)
        self.request("GET", "/legacy", 200, token=None)

    def test_frontend_contract_uses_real_endpoints_only(self):
        js = (WEB / "v24.js").read_text(encoding="utf-8")
        html = (WEB / "v24.html").read_text(encoding="utf-8")
        css = (WEB / "v24.css").read_text(encoding="utf-8")
        claimed = set(re.findall(r'"(/v2/[a-z/]+)"', js))
        expected = set(ADMIN_ENDPOINTS) | {AGENT_ENDPOINT}
        self.assertTrue(expected <= claimed,
                        "missing real endpoints in JS: " + str(sorted(expected - claimed)))
        self.assertTrue(all(path.startswith("/v2/") for path in claimed), claimed)
        self.assertNotIn("/v1/", js)
        # real mutation affordances exist (still server-authorised, never faked)
        for label in ("Next →", "Approve", "Reject", "Cancel", "Priority", "Ack",
                      "Create project", "Add member", "Edit", "SCOPE-CHECKED"):
            self.assertIn(label, js if label != "SCOPE-CHECKED" else html)
        for text in (html, css):
            self.assertNotIn("http://", text)
            self.assertNotIn("https://", text)
        self.assertNotIn("https://", js)
        # Allow only non-routable UI placeholder syntax hints in JS, never real external URLs.
        js_without_placeholders = re.sub(r'placeholder:\s*"[^"]*"', "", js)
        self.assertNotIn("http://", js_without_placeholders)
        # DOM safety: no innerHTML, backend values go through textContent.
        self.assertNotIn("innerHTML", js)
        self.assertIn("textContent", js)
        self.assertIn("replaceChildren", js)
        # token is memory-only.
        self.assertNotIn("localStorage", js)
        self.assertNotIn("sessionStorage", js)
        self.assertIn("Bearer", js)
        # refresh + auto-refresh exist as real behaviour.
        self.assertIn("setInterval", js)
        self.assertIn("Auto-refresh", js)
        self.assertIn("MOCK", js)
        self.assertIn("BLOCKED", js)
        self.assertIn("admin.read", js)
        self.assertIn("admin.write", js)

    # -------------------------------------------------------------- authz
    def test_admin_endpoints_and_permission_matrix(self):
        for path, expected in ADMIN_ENDPOINTS.items():
            payload = self.admin(path)
            if expected == "list":
                self.assertIsInstance(payload, list, path)
            else:
                self.assertIsInstance(payload, dict, path)
                self.assertTrue(expected <= set(payload), (path, sorted(payload)))
            # authenticated but non-admin subject
            self.request("GET", path, 403, token=self.tokens["grokbot"])
            # no credential at all
            self.request("GET", path, 401, token=None)
            # reader-only reviewer identity carries admin.read
            self.request("GET", path, 200, token=self.tokens["chatgpt-review"])
        agents = self.request("GET", AGENT_ENDPOINT, 200,
                              token=self.tokens["operator"])
        self.assertIsInstance(agents, list)
        self.assertTrue(agents)
        self.assertTrue(AGENT_KEYS <= set(agents[0]), sorted(agents[0]))
        self.assertEqual({agent["subject_id"] for agent in agents},
                         {"codex", "deepseek", "claude-cage", "mock-agent",
                          "chatgpt-review"})
        self.request("GET", AGENT_ENDPOINT, 403, token=self.tokens["grokbot"])
        self.request("GET", AGENT_ENDPOINT, 401, token=None)

    def test_model_and_config_labels_are_honest(self):
        models = self.admin("/v2/admin/models")
        labels = {item["label"] for item in models}
        self.assertIn("MOCK", labels)
        self.assertTrue(all(item["label"].startswith(("MOCK", "REAL"))
                            for item in models), labels)
        self.assertEqual({item["status"] for item in models if item["kind"] == "mock"},
                         {"available"})
        overview = self.admin("/v2/admin/overview")
        self.assertEqual(overview["real_integrations"], "BLOCKED")
        self.assertIn("MOCK", overview["mock_label"])
        config = self.admin("/v2/admin/config")
        self.assertEqual(config["real_integrations"].split(" ")[0], "BLOCKED")
        self.assertEqual(config["channels"], {"qq": "MOCK", "bilibili": "MOCK"})
        self.assertEqual(set(config["scopes"]), set(SUBJECTS))
        self.assertIn("admin.read", config["scopes"]["operator"])
        self.assertNotIn("admin.read", config["scopes"]["grokbot"])
        health = self.admin("/v2/admin/health")
        self.assertIn(health["status"], {"HEALTHY", "DEGRADED"})
        self.assertIs(health["mock_execution"], True)
        self.assertEqual(health["real_channels"], "BLOCKED")
        self.assertTrue(all("name" in check and "ok" in check
                            for check in health["checks"]))

    # --------------------------------------------------------------- live data
    def test_v25_admin_actions_pagination_and_reviewer_approval(self):
        for index in range(3):
            self.gateway.submit_task(self.tokens["grokbot"],
                                     {"title": "V2.5 console %d" % index},
                                     "console-page-%04d" % index)
        page = self.admin("/v2/admin/tasks?page=1&page_size=2")
        self.assertEqual((page["page"], page["page_size"], page["total"]), (1, 2, 3))
        cursor_page = self.admin("/v2/admin/tasks?cursor=&limit=2")
        self.assertIn("items", cursor_page)
        self.assertIn("has_more", cursor_page)
        status = self.request("POST", "/v2/admin/agents/agent-mock/status", 200,
                              token=self.tokens["operator"], data={"status": "offline"})
        self.assertEqual(status["status"], "offline")
        status = self.request("POST", "/v2/admin/agents/agent-mock/status", 200,
                              token=self.tokens["operator"], data={"status": "online"})
        self.assertEqual(status["status"], "online")
        priority = self.request("POST", "/v2/admin/models/mock-deterministic/priority", 200,
                                token=self.tokens["operator"], data={"priority": 33})
        self.assertEqual(priority["priority"], 33)
        project = self.request("POST", "/v2/projects", 201, token=self.tokens["operator"],
                               data={"project_id": "consolelab", "name": "Console Lab"})
        self.assertEqual(project["project_id"], "consolelab")
        member = self.request("POST", "/v2/projects/consolelab/members", 200,
                              token=self.tokens["operator"],
                              data={"subject_id": "codex", "role": "member"})
        self.assertIn("codex", {item["subject_id"] for item in member["members"]})
        removed = self.request("DELETE", "/v2/projects/consolelab/members/codex", 200,
                               token=self.tokens["operator"])
        self.assertNotIn("codex", {item["subject_id"] for item in removed["members"]})
        budget = self.request("POST", "/v2/admin/budgets", 200, token=self.tokens["operator"],
                              data={"project_id": "consolelab", "monthly_micros": 1000,
                                    "per_task_micros": 100})
        self.assertTrue(any(item["project_id"] == "consolelab" for item in budget))
        export = self.request("GET", "/v2/admin/audit/export", 200,
                              token=self.tokens["operator"])
        self.assertIn("text/csv", export["type"])
        self.assertIn(b"event_id", export["body"])
        # reviewer can decide approval; operator cannot.
        task, _ = self.gateway.submit_task(self.tokens["grokbot"],
                                           {"title": "needs approval",
                                            "approval_required": True},
                                           "console-approval-01")
        detail = self.gateway.get_task(self.tokens["grokbot"], task["task_id"])
        pending = self.admin("/v2/admin/approvals")
        self.assertIn(task["task_id"], {item["task_id"] for item in pending})
        self.request("POST", "/v2/tasks/" + task["task_id"] + "/approval", 403,
                     token=self.tokens["operator"],
                     data={"approved": True, "revision": detail["revision"]})
        approved = self.request("POST", "/v2/tasks/" + task["task_id"] + "/approval", 200,
                                token=self.tokens["chatgpt-review"],
                                data={"approved": True, "revision": detail["revision"]})
        self.assertEqual(approved["state"], "queued")

    def test_dashboard_reflects_real_task_lifecycle(self):
        task, replay = self.gateway.submit_task(
            self.tokens["grokbot"], {"title": "V2.4 dashboard probe", "channel": "api"},
            "dashboard-probe-0001")
        self.assertFalse(replay)
        task_id = task["task_id"]
        work = self.gateway.claim_step(self.tokens["mock-agent"],
                                       workspace="v2.4-dashboard")
        self.assertIsNotNone(work)
        self.assertEqual(work["task_id"], task_id)
        self.assertEqual(work["phase"], "write")
        finished = self.gateway.finish_step(
            self.tokens["mock-agent"], work["attempt_id"], work["generation"],
            output="print('dashboard')", accepted=True)
        self.assertEqual(finished["state"], "awaiting_review")

        overview = self.admin("/v2/admin/overview")
        self.assertEqual(overview["tasks"]["awaiting_review"], 1)
        self.assertEqual(sum(overview["tasks"].values()), 1)
        self.assertEqual(overview["executions_running"], 0)
        self.assertEqual(overview["workspace_locks_held"], 0)
        self.assertEqual(overview["real_integrations"], "BLOCKED")

        tasks = self.admin("/v2/admin/tasks")
        self.assertIn(task_id, {item["task_id"] for item in tasks})
        record = next(item for item in tasks if item["task_id"] == task_id)
        self.assertEqual(record["state"], "awaiting_review")
        self.assertEqual(record["channel"], "api")
        self.assertEqual(record["source_subject"], "grokbot")
        self.assertTrue(record["title"].startswith("V2.4 dashboard probe"))

        executions = self.admin("/v2/admin/executions")
        attempts = [item for item in executions if item["task_id"] == task_id]
        self.assertEqual(len(attempts), 1)
        self.assertEqual(attempts[0]["state"], "succeeded")
        self.assertEqual(attempts[0]["agent_id"], "agent-mock")
        self.assertEqual(attempts[0]["phase"], "write")

        audit = self.admin("/v2/admin/audit")
        audit_types = {item["type"] for item in audit}
        self.assertIn("task.submitted", audit_types)
        self.assertIn("execution.claimed", audit_types)
        self.assertIn("execution.finished", audit_types)
        self.assertEqual(len(self.admin("/v2/admin/executions")), 1)

    def test_ai_eco_concurrent_config_and_memory_reads_do_not_conflict(self):
        from concurrent.futures import ThreadPoolExecutor
        from core.local_vm import LocalVMs

        self.server.local_vms = LocalVMs(Path(self.gateway.store.db_path).parent)
        with ThreadPoolExecutor(max_workers=2) as pool:
            cfg_fut = pool.submit(self.admin, "/v2/admin/ai-eco/config")
            mem_fut = pool.submit(self.admin, "/v2/admin/ai-eco/memory")
            cfg, mem = cfg_fut.result(), mem_fut.result()
        self.assertIn("primary", cfg)
        self.assertIn("projects", mem)

    def test_fleet_polling_keeps_existing_rows_and_bounds_buffers(self):
        with self.browser_page() as page:
            result = page.evaluate(r"""() => {
                state.token = "session-fixture";
                const fixture = {
                    config: {
                        vm_id: "vm_1", vm_name: "<review-marker>", priority: 1,
                        proxy_uri_masked: "socks5:" + "//demo:proxy-fixture@proxy.invalid:1080",
                    },
                    reported: {lifecycle_stage: "QUARANTINED", latency_ms: 42},
                    incident: {code: "AUTH_CHALLENGE", severity: "CRITICAL",
                        message: "<review-marker> password=incident-fixture",
                        screenshot_path: "${FIXTURE_ROOT}\\missing.png"},
                };
                const fleet = {items: [fixture], telemetry: {memory_available_gib: 8}, incidents: []};
                const root = fleetPanel(fleet);
                content.replaceChildren(root);
                const card = root.querySelector(".fleet-card");
                const evidence = card.querySelector(".evidence-box");
                for (let i = 0; i < 220; i++) {
                    fixture.reported.latency_ms += 1;
                    patchFleetPanelInPlace(root, fleet);
                    updateHud(fleet);
                    pushBlackbox("VM_1", "INFO", "log fixture " + i, "log-" + i);
                }
                const oldRow = blackboxStream.querySelectorAll(".bb-line")[198];
                pushBlackbox("VM_1", "WARN", "Bearer <REDACTED> password=log-fixture");
                const logRows = [...blackboxStream.querySelectorAll(".bb-line")];
                evidence.click();
                return {
                    counts: [root.querySelectorAll(".fleet-card").length, state.memHistory.length,
                        state.vmLatencyHistory.get("vm_1").length, state.blackbox.entries.length,
                        logRows.length, new Set(logRows.map(row => row.dataset.bbId)).size],
                    stable: root.querySelector(".fleet-card") === card
                        && card.querySelector(".evidence-box") === evidence
                        && logRows[197] === oldRow,
                    literal: content.textContent.includes("<review-marker>")
                        && !document.querySelector("review-marker"),
                    safe: !/session-fixture|proxy-fixture|incident-fixture|log-fixture/.test(document.body.textContent)
                        && !card.querySelector(".evidence-host").hasAttribute("data-ev-sig"),
                };
            }""")
        self.assertEqual(result, {"counts": [1, 24, 16, 200, 200, 200],
                                  "stable": True, "literal": True, "safe": True})

    def test_fleet_config_omits_unchanged_redacted_display_fields(self):
        with self.browser_page() as page:
            page.evaluate("""() => {
                state.token = "session-fixture";
                window.fetch = (_path, options) => {
                    window.savedConfig = JSON.parse(options.body);
                    return Promise.resolve(new Response("{}", {
                        headers: {"Content-Type": "application/json"},
                    }));
                };
                openFleetConfigDrawer("vm_1", {config: {
                    vm_name: "node token=name-fixture", node_label: "region password=label-fixture",
                    priority: 1, timezone: "UTC",
                }});
            }""")
            drawer = page.locator(".fleet-drawer-form")
            expect(drawer.locator("[name=vm_name]")).to_have_value("node token=[REDACTED]")
            expect(drawer.locator("[name=node_label]")).to_have_value("region password=[REDACTED]")
            drawer.locator("[name=priority]").fill("2")
            drawer.locator("[type=submit]").click()
            result = page.evaluate("savedConfig")
        self.assertEqual(result["priority"], 2)
        self.assertTrue({"vm_name", "node_label", "timezone", "proxy_uri"}.isdisjoint(result))

    def test_arm_requires_distinct_confirmation_and_escape_clears_it(self):
        with self.browser_page() as page:
            page.clock.install()
            page.evaluate("""() => {
                window.executions = 0;
                window.mountArm = () => content.replaceChildren(createArmedButton({
                    armKey: "test", label: "fixture action", onExecute: () => {
                        window.executions++;
                        return new Promise((_resolve, reject) => { window.rejectAction = reject; });
                    },
                }));
                mountArm();
            }""")
            button = page.locator("[data-arm-key=test]")
            button.dblclick()
            expect(button).to_have_attribute("aria-pressed", "true")
            self.assertEqual(page.evaluate("executions"), 0)
            page.evaluate("evidenceLightbox.hidden = false")
            page.keyboard.press("Escape")
            expect(button).to_have_attribute("aria-pressed", "false")
            expect(page.locator("#evidence-lightbox")).to_be_hidden()
            button.press("Space")
            expect(button).to_have_attribute("aria-pressed", "true")
            page.clock.fast_forward(3100)
            expect(button).to_have_attribute("aria-pressed", "false")
            button.click()
            button.click()
            expect(button).to_be_disabled()
            page.evaluate("mountArm()")
            button.dblclick()
            expect(button).to_have_attribute("aria-pressed", "false")
            self.assertEqual(page.evaluate("executions"), 1)
            page.evaluate("rejectAction(new Error('fixture rejection'))")
            expect(page.locator("#blackbox-stream")).to_contain_text("COMMAND FAILED :: fixture action")
            self.assertEqual(page.evaluate("state.armedExecutions.size"), 0)
            button.click()
            expect(button).to_have_attribute("aria-pressed", "true")

    def test_reconnect_recovers_from_gateway_errors_and_non_json(self):
        with self.browser_page() as page:
            page.clock.install()
            responses = iter(((502, "text/html", "<p>bad gateway</p>"),
                              (504, "text/html", "<p>gateway timeout</p>"),
                              (200, "text/html", "<p>unexpected proxy response</p>"),
                              (200, "application/json", "{invalid json")))

            def auth(route):
                response = next(responses, None)
                if response is None:
                    route.continue_()
                    return
                status, content_type, body = response
                route.fulfill(status=status, content_type=content_type, body=body)

            page.route("**/v2/me", auth)
            page.locator("#token").fill(self.tokens["chatgpt-review"])
            page.locator("#connect button[type=submit]").click()
            banner = page.locator("#signal-banner-text")
            for delay in (2, 4, 8, 16):
                expect(banner).to_contain_text(f"RECONNECTING IN {delay}s")
                page.clock.run_for(delay * 1000)
            expect(page.locator("#signal-banner")).to_be_hidden()
            expect(page.locator("#session-actions")).to_be_visible()
            page.locator("#auto").check()
            page.evaluate("dispatchEvent(new PageTransitionEvent('pagehide', {persisted: true}))")
            self.assertTrue(page.evaluate("state.timer === null && cooldownTimer === null"))
            resumed = page.evaluate("""() => {
                dispatchEvent(new PageTransitionEvent("pageshow", {persisted: true}));
                return state.timer !== null && cooldownTimer !== null && state.loadController !== null;
            }""")
            self.assertTrue(resumed)
            expect(page.locator("#meta")).to_have_text(re.compile(r"^(同步|Synced) .+"))
            self.assertTrue(page.evaluate("state.loadController === null"))

    def test_cancelled_load_and_evidence_cannot_update_later_session(self):
        with self.browser_page() as page:
            result = page.evaluate("""async () => {
                const pending = [];
                window.fetch = (path, request) => new Promise(resolve => {
                    pending.push({path, request, resolve});
                });
                const respond = (payload, status = 200) => new Response(JSON.stringify(payload), {
                    status, headers: {"Content-Type": "application/json"},
                });
                state.token = "fixture-one";
                const first = load();
                state.module = "health";
                const second = load();
                const cancelled = pending[0].request.signal.aborted;
                pending[1].resolve(respond({subject_id: "reviewer", kind: "reviewer"}));
                while (pending.length < 3) await new Promise(resolve => setTimeout(resolve, 0));
                pending[2].resolve(respond({checks: []}));
                await second;
                pending[0].resolve(respond({subject_id: "operator", kind: "gateway"}));
                await first;
                const current = state.me.subject_id;
                const image = "a".repeat(32) + ".png";
                const evidence = fetchEvidenceBlob(image);
                const duplicate = fetchEvidenceBlob(image);
                const requests = pending.length;
                endSession("notice.disconnected");
                state.token = "fixture-two";
                pending[3].resolve(new Response(new Uint8Array([
                    137,80,78,71,13,10,26,10,0,0,0,13,73,72,68,82,0,0,0,1,0,0,0,1,
                ]), {headers: {"Content-Type": "image/png"}}));
                return [cancelled, current, requests, pending[3].request.signal.aborted,
                    await evidence, await duplicate, state.evidenceCache.size, state.blackbox.entries.length];
            }""")
        self.assertEqual(result, [True, "reviewer", 4, True, None, None, 0, 1])

    def test_me_endpoint_reports_fleet_enabled_contract(self):
        me_off = self.admin("/v2/me")
        self.assertIs(me_off["fleet_enabled"], False)
        rev_off = self.request("GET", "/v2/me", 200, token=self.tokens["chatgpt-review"])
        self.assertIs(rev_off["fleet_enabled"], False)
        self.server.fleet = object()
        try:
            me_on = self.admin("/v2/me")
            self.assertIs(me_on["fleet_enabled"], True)
        finally:
            delattr(self.server, "fleet")

        with TemporaryDirectory() as v40_dir:
            plat_v40 = Platform(v40_dir)
            try:
                gw_v40 = PlatformV24(plat_v40, tokens=self.tokens, enable_v40=True)
                srv_v40 = LocalServer(0, plat_v40, self.operator_key, self.reviewer_key, platform_v24=gw_v40)
                th = Thread(target=srv_v40.serve_forever, kwargs={"poll_interval": 0.01})
                th.start()
                try:
                    conn = HTTPConnection("127.0.0.1", srv_v40.server_port, timeout=5)
                    try:
                        conn.request("GET", "/v2/me", headers={"Authorization": "Bearer " + self.tokens["operator"]})
                        body_off = json.loads(conn.getresponse().read())
                    finally:
                        conn.close()
                    self.assertIs(body_off["fleet_enabled"], False)
                    srv_v40.fleet = object()
                    conn = HTTPConnection("127.0.0.1", srv_v40.server_port, timeout=5)
                    try:
                        conn.request("GET", "/v2/me", headers={"Authorization": "Bearer " + self.tokens["operator"]})
                        body_on = json.loads(conn.getresponse().read())
                    finally:
                        conn.close()
                    self.assertIs(body_on["fleet_enabled"], True)
                finally:
                    srv_v40.shutdown()
                    th.join()
                    srv_v40.server_close()
            finally:
                plat_v40.close()


if __name__ == "__main__":
    unittest.main()
