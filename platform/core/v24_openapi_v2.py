"""OpenAPI 3 contract for the V2.4 unified gateway and control center.

The operation registry below is the single source of truth for the document;
``tests/test_v24_platform.py`` asserts the published contract matches the
operations served by ``core.v24_http`` and the dashboard endpoints.
"""

TEXT = {"type": "string"}
INTEGER = {"type": "integer"}
NUMBER = {"type": "number"}
BOOL = {"type": "boolean"}
NULLABLE_TEXT = {**TEXT, "nullable": True}


def ref(name):
    return {"$ref": "#/components/schemas/" + name}


def enum(*values):
    return {"type": "string", "enum": list(values)}


def array(items):
    return {"type": "array", "items": items}


def record(fields, required=None):
    return {"type": "object", "additionalProperties": False, "properties": fields,
            "required": list(fields) if required is None else required}


def content(schema):
    return {"content": {"application/json": {"schema": schema}}}


def operation(operation_id, response, *, role="subject bearer", body=None,
              optional_body=False, success=(200,), errors=(400, 401, 403, 404, 409, 500, 503),
              identifier=None, idempotency=False):
    responses = {}
    for code in success:
        responses[str(code)] = {"description": "OK" if code == 200 else "Created",
                                **(content(response) if code != 204 else {})}
    for code in sorted(set(errors)):
        responses[str(code)] = {"description": "Error", **content(ref("Error"))}
    result = {"operationId": operation_id, "security": [{"subjectBearer": []}],
              "x-permission": role, "responses": responses}
    if body:
        result["requestBody"] = {"required": not optional_body, **content(ref(body))}
    parameters = []
    if identifier:
        parameters.append({"in": "path", "name": "id", "required": True,
                           "schema": {"type": "string", "pattern": identifier}})
    if idempotency:
        parameters.append({"in": "header", "name": "Idempotency-Key", "required": True,
                           "schema": {"type": "string",
                                      "pattern": "^[A-Za-z0-9_.-]{8,128}$"}})
    if parameters:
        result["parameters"] = parameters
    return result

def decision_operation(operation_id, *, deck=False, body=None, success=(200,)):
    value = operation(
        operation_id, {"type": "object"}, role="operator bearer",
        body=body, identifier=r"^tsk_[0-9a-f]{16}$", success=success,
        errors=(400, 401, 403, 404, 409, 429, 500, 503),
    )
    if deck:
        value["parameters"].append({"in": "path", "name": "deck", "required": True,
                                    "schema": {"type": "string", "pattern": r"^[0-9a-f]{32}$"}})
    return value


def audit_parameters(export=False):
    params = [{"in": "query", "name": name, "schema": TEXT}
              for name in ("project", "type", "task_id", "subject_id", "q")]
    params[0]["description"] = "Project authorization required; defaults to demo."
    size = {**INTEGER, "minimum": 1}
    if export:
        size.update(maximum=1000, default=1000)
    params.append({"in": "query", "name": "limit", "schema": size})
    if not export:
        params.extend({"in": "query", "name": name, "schema": schema}
                      for name, schema in (("cursor", TEXT), ("page", INTEGER), ("page_size", INTEGER)))
    return params


def audit_export_operation():
    route = operation("v24AuditExport", TEXT, role="admin.read within the selected project")
    route["parameters"] = audit_parameters(export=True)
    route["responses"]["200"] = {"description": "Complete CSV, newest event ID first",
                                 "content": {"text/csv": {"schema": TEXT}}}
    route["responses"]["409"]["description"] = "More matches than limit; no CSV is returned"
    route["responses"]["409"]["content"]["application/json"]["example"] = {
        "error": "AUDIT_EXPORT_LIMIT_EXCEEDED"}
    return route


def ingress_operation():
    result = operation("v24Ingress", ref("Message"),
                       role="task.submit and project/channel grant; synthetic HMAC",
                       identifier="^(qq|bilibili|api)$", body="IngressMessage",
                       success=(200, 201))
    result["parameters"][0]["name"] = "channel"
    result["parameters"].extend(
        {"in": "header", "name": name, "required": True,
         "schema": {"type": "string", "pattern": pattern}}
        for name, pattern in (("X-JJH-Timestamp", "^[0-9]{1,12}$"),
                              ("X-JJH-Signature", "^[a-f0-9]{64}$")))
    result["description"] = "Local signed Mock ingress; maximum absolute clock skew 300 seconds."
    return result


def task_list_operation(operation_id, role):
    result = operation(operation_id, {"oneOf": [array(ref("Task")), ref("TaskOffsetPage"),
                                                 ref("TaskCursorPage")]}, role=role)
    result["parameters"] = [
        {"in": "query", "name": name, "schema": schema}
        for name, schema in (("cursor", TEXT), ("limit", INTEGER), ("page", INTEGER),
                             ("page_size", INTEGER), ("state", TEXT))]
    result["description"] = "Cursor selects a keyset page, page selects an offset page; default is a list."
    return result


def local_vm_get(operation_id, schema):
    result = operation(operation_id, ref(schema), role="operator",
                       errors=(400, 401, 403, 404, 409, 502, 503, 504))
    result["parameters"] = [{"name": "name", "in": "query", "required": True,
                             "schema": {"type": "string", "pattern": "^VM-acc[0-9]{1,12}$"}}]
    return result


OPERATIONS = {
    "/v2/admin/ai-eco/config": {
        "get": operation("aiEcoReadConfig", ref("AIProviderConfig"), role="operator"),
        "post": operation("aiEcoSaveConfig", ref("AIProviderConfig"), role="operator and same origin",
                          body="AIProviderConfigPatch"),
    },
    "/v2/admin/ai-eco/memory": {
        "get": {**operation("aiEcoReadMemory", {"oneOf": [ref("AIProjectList"), ref("AIMemory")]},
                           role="operator"),
                "parameters": [{"name": "vm_name", "in": "query", "required": False, "schema": TEXT}]},
    },
    **{
        "/v2/admin/ai-eco/" + path: {"post": operation(
            operation_id, ref(response), role="operator and same origin",
            body=body, errors=(400, 401, 403, 404, 409, 413, 415, 422, 429, 500, 502, 503, 504),
        )}
        for path, operation_id, body, response in (
            ("test", "aiEcoTestProvider", "AIProviderTest", "AIModelUsed"),
            ("memory/init", "aiEcoInitMemory", "AIProject", "AIMemory"),
            ("memory/save", "aiEcoSaveMemory", "AIMemorySave", "AIMemoryFile"),
            ("plan", "aiEcoPlan", "AIPlanRequest", "AIPlanResult"),
            ("auto-handoff", "aiEcoHandoffDraft", "AIProject", "AIHandoffDraft"),
            ("pre-review", "aiEcoReview", "AIProject", "AIReviewResult"),
        )
    },
    "/v2/admin/codex-dual-open": {
        "get": operation("codexDualOpenStatus", ref("CodexDualStatus"), role="operator",
                         errors=(401, 403, 503)),
        "post": operation("codexDualOpenLaunch", ref("CodexDualStatus"), role="operator and same origin",
                          body="CodexDualRequest", optional_body=True, success=(202,),
                          errors=(400, 401, 403, 503)),
    },
    "/v2/admin/codex-dual-open/guest-setup": {
        "get": operation("codexDualGuestSetup", record({"script": TEXT}), role="operator",
                         errors=(401, 403, 503)),
    },
    "/v2/admin/dual-track": {"get": operation("dualTrackInventory", {"type": "object"}, role="operator")},
    "/v2/admin/dual-track/backup": {
        "get": operation("dualTrackBackup", ref("AssetMetadataBackup"), role="operator",
                         errors=(400, 401, 403, 409, 503)),
    },
    "/v2/admin/dual-track/proxy-ping": {
        "post": operation("dualTrackProxyPing", ref("ProxyPingResult"), role="operator and same origin",
                          body="ProxyPingRequest", errors=(400, 401, 403, 409, 413, 415, 503)),
    },
    "/v2/admin/dual-track/asset-settings": {
        "post": operation("dualTrackUpdateAssetSettings", {"type": "object"},
                          role="operator and same origin", body="AssetQuickSettings",
                          errors=(400, 401, 403, 404, 409, 502, 503)),
    },
    "/v2/admin/dual-track/proxy-presets": {
        "post": operation("dualTrackSaveProxyPreset", record({"proxy_presets": array(ref("ProxyPreset"))}),
                          role="operator and same origin", body="ProxyPreset",
                          errors=(400, 401, 403, 409, 503)),
    },
    "/v2/admin/dual-track/managed-profile": {
        "post": operation("dualTrackSaveManagedProfile", {"type": "object"},
                          role="operator and same origin", body="ManagedBrowserProfile",
                          errors=(400, 401, 403, 404, 409, 502, 503)),
    },
    "/v2/admin/local-vms": {"get": operation("localVMInventory", {"type": "object"}, role="operator")},
    "/v2/admin/local-vms/handoff-plan": {"get": local_vm_get("localVMHandoffPlan", "VMHandoffPlan")},
    "/v2/admin/local-vms/handoff-note": {
        "get": local_vm_get("localVMHandoffRead", "VMHandoffNote"),
        "post": operation("localVMHandoffSave", ref("VMHandoffNote"), role="operator and same origin",
                          body="VMHandoffNoteWrite", errors=(400, 401, 403, 404, 409, 503)),
    },
    "/v2/admin/local-vms/handoff-run": {
        "get": operation("localVMHandoffProgress", ref("VMHandoffProgress"), role="operator",
                         errors=(401, 403, 503)),
        "post": operation("localVMHandoffBegin", ref("VMHandoffProgress"), role="operator and same origin",
                          body="VMHandoffRequest", success=(202,), errors=(400, 401, 403, 409, 503)),
    },
    "/v2/admin/local-vms/snapshots": {"get": local_vm_get("localVMSnapshotList", "VMSnapshots")},
    "/v2/admin/local-vms/snapshots/take": {
        "post": operation("localVMSnapshotTake", ref("VMSnapshots"), role="operator and same origin",
                          body="VMSnapshotTake", errors=(400, 401, 403, 404, 409, 502, 503, 504)),
    },
    "/v2/admin/local-vms/snapshots/restore": {
        "post": operation("localVMSnapshotRestore", ref("VMSnapshots"), role="operator and same origin",
                          body="VMSnapshotRestore", errors=(400, 401, 403, 404, 409, 502, 503, 504)),
    },
    **{
        "/v2/admin/local-vms/" + action: {"post": operation(
            operation_id, {"type": "object"}, role="operator and same origin",
            body=body, success=(201,) if action == "create" else (200,),
            errors=(400, 401, 403, 404, 409, 502, 503, 504),
        )}
        for action, operation_id, body in (
            ("create", "localVMCreate", "LocalVMCreate"),
            ("start", "localVMStart", "LocalVMAction"),
            ("shutdown", "localVMShutdown", "LocalVMAction"),
            ("refresh", "localVMRefresh", None),
            ("settings", "localVMSettings", "LocalVMSettings"),
            ("handoff", "localVMHandoff", "LocalVMHandoff"),
            ("share-preview", "localVMSharePreview", "LocalVMSharePreview"),
        )
    },
    "/v2/tasks": {
        "post": operation("v24SubmitTask", ref("Task"), role="task.submit",
                          body="TaskSubmit", success=(200, 201), idempotency=True),
        "get": task_list_operation("v24ListTasks", "task.read"),
    },
    "/v2/tasks/{id}": {
        "get": operation("v24GetTask", ref("TaskDetail"), role="task.read",
                         identifier="^tsk_[0-9a-f]{16}$"),
    },
    "/v2/tasks/{id}/result": {
        "get": operation("v24GetResult", ref("TaskResult"), role="task.read",
                         identifier="^tsk_[0-9a-f]{16}$"),
    },
    "/v2/tasks/{id}/summary": {
        "get": operation("v40GetTaskSummary", {"type": "object"}, role="task.read",
                         identifier="^tsk_[0-9a-f]{16}$"),
    },
    "/v2/tasks/{id}/cancel": {
        "post": operation("v24CancelTask", ref("Task"), role="task.cancel",
                          identifier="^tsk_[0-9a-f]{16}$", body="CancelRequest",
                          optional_body=True),
    },
    "/v2/tasks/{id}/approval": {
        "post": operation("v24DecideApproval", ref("Task"), role="approval.decide",
                          identifier="^tsk_[0-9a-f]{16}$", body="ApprovalRequest"),
    },
    "/v2/tasks/{id}/trigger": {
        "post": operation("v24Trigger", ref("TaskDetail"), role="task.trigger",
                          identifier="^tsk_[0-9a-f]{16}$", success=(200, 204)),
    },
    "/v2/tasks/{id}/reconciliation": {
        "post": operation("v24Reconcile", ref("Task"), role="admin.write",
                          identifier="^tsk_[0-9a-f]{16}$", body="ReconciliationRequest"),
    },
    "/v2/execution/claim": {
        "post": operation("v24ClaimStep", ref("Assignment"), role="execution.write",
                          body="ClaimRequest", optional_body=True, success=(200, 204)),
    },
    "/v2/execution/{id}/renew": {
        "post": operation("v24RenewStep", ref("Lease"), role="execution.write",
                          identifier="^[0-9a-f]{32}$", body="RenewRequest"),
    },
    "/v2/execution/{id}/finish": {
        "post": operation("v24FinishStep", ref("TaskDetail"), role="execution.write",
                          identifier="^[0-9a-f]{32}$", body="FinishRequest"),
    },
    "/v2/execution/{id}/effect": {
        "post": operation("v24RecordEffect", ref("Effect"), role="execution.write",
                          identifier="^[0-9a-f]{32}$", body="EffectRequest"),
    },
    "/v2/notifications": {
        "get": operation("v24Notifications", array(ref("Notification")), role="task.notify"),
    },
    "/v2/notifications/{id}/ack": {
        "post": operation("v24AckNotification", ref("Notification"), role="task.notify",
                          identifier="^ntf_[0-9a-f]{32}$"),
    },
    "/v2/handoffs": {
        "get": operation("v24ListHandoffs", array(ref("Handoff")), role="handoff.read"),
        "post": operation("v24CreateHandoff", ref("Handoff"), role="handoff.write",
                          body="HandoffCreate", success=(201,)),
    },
    "/v2/handoffs/{id}/accept": {
        "post": operation("v24AcceptHandoff", ref("Handoff"), role="handoff.write",
                          identifier="^hnd_[0-9a-f]{32}$", optional_body=True),
    },
    "/v2/handoffs/{id}/reject": {
        "post": operation("v24RejectHandoff", ref("Handoff"), role="handoff.write",
                          identifier="^hnd_[0-9a-f]{32}$", optional_body=True),
    },
    "/v2/agents": {"get": operation("v24Agents", array(ref("Agent")), role="admin.read")},
    "/v2/admin/overview": {"get": operation("v24Overview", ref("Overview"), role="admin.read")},
    "/v2/admin/tasks": {"get": task_list_operation("v24AdminTasks", "admin.read")},
    "/v2/admin/executions": {"get": operation("v24AdminExecutions",
                                              array(ref("Execution")), role="admin.read")},
    "/v2/admin/approvals": {"get": operation("v24AdminApprovals",
                                             array(ref("Approval")), role="admin.read")},
    "/v2/admin/models": {"get": operation("v24AdminModels", array(ref("Model")),
                                          role="admin.read")},
    "/v2/admin/costs": {"get": {
        **operation("v24AdminCosts", ref("CostSummary"), role="admin.read"),
        "parameters": [{"in": "query", "name": "group",
                        "schema": enum("subject", "model", "source", "day", "month")}],
    }},
    "/v2/admin/audit": {"get": {
        **operation("v24AdminAudit", {"oneOf": [array(ref("Event")), ref("AuditCursorPage"),
                                                ref("AuditOffsetPage")]},
                    role="admin.read within the selected project"),
        "parameters": audit_parameters(),
    }},
    "/v2/admin/locks": {"get": operation("v24AdminLocks", array(ref("Lock")),
                                         role="admin.read")},
    "/v2/admin/outbox": {"get": operation("v24AdminOutbox", array(ref("Notification")),
                                          role="admin.read")},
    "/v2/admin/handoffs": {"get": operation("v24AdminHandoffs", array(ref("Handoff")),
                                            role="admin.read")},
    "/v2/admin/health": {"get": operation("v24Health", ref("Health"), role="admin.read")},
    "/v2/admin/config": {"get": operation("v24Config", ref("Config"), role="admin.read")},
    "/v2/admin/budgets": {
        "get": operation("v24Budgets", array(ref("Budget")), role="admin.read"),
        "post": operation("v24SetBudget", array(ref("Budget")), role="admin.write",
                          body="BudgetUpdate"),
    },
    "/v2/admin/messages": {"get": operation("v24Messages", ref("MessagePage"),
                                            role="admin.read")},
    "/v2/admin/services": {"get": operation("v24Services", array(ref("Service")),
                                            role="admin.read")},
    "/v2/admin/sends": {"get": operation("v24SendRecords",
                                        array({"type": "object"}), role="admin.read")},
    "/v2/admin/sends/{id}/confirm": {
        "post": operation("v24ConfirmSend", {"type": "object"}, role="admin.write",
                          identifier="^[0-9]+$", body="SendConfirmation"),
    },
    "/v2/admin/alerts": {"get": operation("v24Alerts", array(ref("Alert")),
                                          role="admin.read")},
    "/v2/admin/antigravity": {"get": operation("v40AntigravityDashboard", {"type": "object"},
                                               role="admin.read")},
    "/v2/admin/antigravity/tasks": {"post": operation("v40CreateTask", {"type": "object"},
                                                      role="task.submit",
                                                      success=(200, 201))},
    "/v2/admin/antigravity/tasks/{id}/execute": {"post": operation("v40ExecuteMockAttempt", {"type": "object"},
                                                                   role="task.trigger or admin.write",
                                                                   identifier="^tsk_[0-9a-f]{16}$",
                                                                   optional_body=True)},
    "/v2/admin/antigravity/tasks/{id}/timeline": {"get": operation("v40TaskTimeline", {"type": "object"},
                                                                   role="task.read within project",
                                                                   identifier="^tsk_[0-9a-f]{16}$")},
    "/v2/admin/antigravity/tasks/{id}/timeline/note": {"post": operation("v40AddTimelineNote", {"type": "object"},
                                                                         role="project member write",
                                                                         identifier="^tsk_[0-9a-f]{16}$",
                                                                         success=(201,))},
    "/v2/admin/antigravity/tasks/{id}/timeline/export": {"get": operation("v40ExportTimeline", {"type": "object"},
                                                                          role="task.read within project",
                                                                          identifier="^tsk_[0-9a-f]{16}$")},
    "/v2/admin/antigravity/tasks/{id}/transcript/import": {"post": operation("v40ImportTranscript", {"type": "object"},
                                                                             role="project member write",
                                                                             identifier="^tsk_[0-9a-f]{16}$",
                                                                             optional_body=True)},
    "/v2/admin/antigravity/evidence/{id}": {"get": operation("v40AntigravityEvidence", {"type": "object"},
                                                             role="admin.read or task.read",
                                                             identifier="^[0-9a-f]{32}$")},
    "/v2/admin/antigravity/reconcile/{id}": {"post": operation("v40AntigravityReconcile", {"type": "object"},
                                                               role="admin.write",
                                                               identifier="^[0-9a-f]{32}$",
                                                               body="V40ReconcileRequest")},
    "/v2/admin/antigravity/accept/{id}": {"post": operation("v40AntigravityAccept", {"type": "object"},
                                                            role="approval.decide",
                                                            identifier="^tsk_[0-9a-f]{16}$",
                                                            body="V40AcceptRequest")},
    "/v2/admin/browser": {"get": operation("v40BrowserDashboard", {"type": "object"},
                                           role="admin.read")},
    "/v2/admin/browser/profiles": {
        "get": operation("v40ListBrowserProfiles", array({"type": "object"}), role="task.read"),
        "post": operation("v40CreateBrowserProfile", {"type": "object"}, role="project member write", success=(201,)),
    },
    "/v2/admin/browser/profiles/{id}": {
        "get": operation("v40GetBrowserProfile", {"type": "object"}, role="task.read", identifier="^[0-9a-f]{32}$"),
        "post": operation("v40UpdateBrowserProfile", {"type": "object"}, role="project member write", identifier="^[0-9a-f]{32}$"),
    },
    "/v2/admin/browser/profiles/{id}/launch": {"post": operation("v40LaunchBrowserProfile", {"type": "object"},
                                                                 role="project member write",
                                                                 identifier="^[0-9a-f]{32}$",
                                                                 optional_body=True)},
    "/v2/admin/browser/profiles/{id}/focus": {"post": operation("v40FocusBrowserProfile", {"type": "object"},
                                                                role="task.read",
                                                                identifier="^[0-9a-f]{32}$",
                                                                optional_body=True)},
    "/v2/admin/browser/profiles/{id}/close": {"post": operation("v40CloseBrowserProfile", {"type": "object"},
                                                                role="project member write",
                                                                identifier="^[0-9a-f]{32}$",
                                                                optional_body=True)},
    "/v2/admin/browser/reconcile": {"post": operation("v40ReconcileBrowserRuntime", {"type": "object"},
                                                      role="task.read",
                                                      optional_body=True)},
    "/v2/admin/browser/profiles/{id}/template": {"get": operation("v40ExportBrowserTemplate", {"type": "object"},
                                                                  role="task.read",
                                                                  identifier="^[0-9a-f]{32}$")},
    "/v2/admin/browser/templates": {
        "get": operation("v40ListBrowserTemplates", array({"type": "object"}), role="task.read"),
        "post": operation("v40CreateBrowserTemplate", {"type": "object"}, role="project member write", success=(201,)),
    },
    "/v2/admin/browser/templates/{id}/instantiate": {"post": operation("v40InstantiateBrowserTemplate", {"type": "object"},
                                                                       role="project member write",
                                                                       identifier="^btpl_[0-9a-f]{20}$",
                                                                       success=(201,))},
    "/v2/admin/browser/qa": {"post": operation("v40BrowserQACheck", {"type": "object"},
                                               role="task.read")},
    "/v2/admin/browser/verify-isolation": {"post": operation("v40BrowserVerifyIsolation", {"type": "object"},
                                                             role="project member write",
                                                             optional_body=True)},
    "/v2/admin/cage": {"get": operation("v40CageDashboard", {"type": "object"},
                                        role="admin.read")},
    "/v2/admin/cage/workspaces": {
        "get": operation("v40ListCageWorkspaces", array({"type": "object"}), role="task.read"),
        "post": operation("v40CreateCageWorkspace", {"type": "object"}, role="project member write", success=(201,)),
    },
    "/v2/admin/cage/workspaces/{id}": {"get": operation("v40GetCageWorkspace", {"type": "object"},
                                                        role="task.read",
                                                        identifier="^cws_[0-9a-f]{20}$")},
    "/v2/admin/cage/workspaces/{id}/start": {"post": operation("v40StartCageWorkspace", {"type": "object"},
                                                               role="project member write",
                                                               identifier="^cws_[0-9a-f]{20}$",
                                                               optional_body=True)},
    "/v2/admin/cage/workspaces/{id}/stop": {"post": operation("v40StopCageWorkspace", {"type": "object"},
                                                              role="project member write",
                                                              identifier="^cws_[0-9a-f]{20}$",
                                                              optional_body=True)},
    "/v2/admin/cage/workspaces/{id}/cleanup": {"post": operation("v40CleanupCageWorkspace", {"type": "object"},
                                                                 role="project member write",
                                                                 identifier="^cws_[0-9a-f]{20}$",
                                                                 optional_body=True)},
    "/v2/admin/antigravity/tasks/{id}/claim": {"post": operation("v40ClaimManualHandoff", {"type": "object"},
                                                                 role="executor or operator",
                                                                 identifier="^tsk_[0-9a-f]{16}$",
                                                                 optional_body=True)},
    "/v2/admin/antigravity/tasks/{id}/decisions": {
        "post": decision_operation("studioPrepareRelayDecision", body="StudioDecisionPlan", success=(202,))
    },
    "/v2/admin/antigravity/tasks/{id}/decisions/{deck}": {
        "get": decision_operation("studioReadRelayDecision", deck=True)
    },
    "/v2/admin/antigravity/tasks/{id}/decisions/{deck}/select": {
        "post": decision_operation("studioSelectRelayDecision", deck=True, body="StudioDecisionSelection")
    },
    "/v2/admin/antigravity/tasks/{id}/deliver": {"post": operation("v40SubmitManualDelivery", {"type": "object"},
                                                                   role="executor or operator",
                                                                   identifier="^tsk_[0-9a-f]{16}$")},
    "/v2/admin/antigravity/tasks/{id}/deepseek": {"post": operation("v40RunDeepSeekHarness", {"type": "object"},
                                                                    role="project member write",
                                                                    identifier="^tsk_[0-9a-f]{16}$",
                                                                    optional_body=True)},
    "/v2/admin/antigravity/tasks/{id}/review-packet": {"get": operation("v40GetReviewPacket", {"type": "object"},
                                                                        role="task.read",
                                                                        identifier="^tsk_[0-9a-f]{16}$")},
    "/v2/admin/antigravity/review/{id}": {"post": operation("v40SubmitCodexReview", {"type": "object"},
                                                            role="approval.decide",
                                                            identifier="^tsk_[0-9a-f]{16}$")},
    "/v2/admin/backends/status": {"get": operation("v40ListBackendStatuses", array({"type": "object"}),
                                                   role="admin.read")},
    "/v2/admin/backends/refresh": {"post": operation("v40RefreshBackendStatuses", array({"type": "object"}),
                                                     role="admin.read", optional_body=True)},
    "/v2/admin/bridge/smoke": {"post": operation("v40RunBridgeContractSmoke", {"type": "object"},
                                                 role="admin.write", optional_body=True)},
    "/v2/admin/alerts/{id}/ack": {
        "post": operation("v24AckAlert", ref("Alert"), role="admin.write",
                          identifier="^[0-9]+$"),
    },
    "/v2/admin/audit/export": {"get": audit_export_operation()},
    "/v2/admin/agents/{id}": {"get": operation("v24AgentDetail", {"type": "object"},
                                               role="admin.read",
                                               identifier="^[A-Za-z0-9_-]{1,64}$")},
    "/v2/admin/projects/{id}/stats": {"get": operation("v24ProjectStats",
                                                       {"type": "object"},
                                                       role="admin.read",
                                                       identifier="^[a-z0-9][a-z0-9-]{1,31}$")},
    "/v2/admin/agents/{id}/status": {
        "post": operation("v24AgentStatus", ref("Agent"), role="admin.write",
                          identifier="^[A-Za-z0-9_-]{1,64}$", body="StatusUpdate"),
    },
    "/v2/admin/models/{id}/status": {
        "post": operation("v24ModelStatus", ref("Model"), role="admin.write",
                          identifier="^[A-Za-z0-9_-]{1,64}$", body="StatusUpdate"),
    },
    "/v2/admin/models/{id}/priority": {
        "post": operation("v24ModelPriority", ref("Model"), role="admin.write",
                          identifier="^[A-Za-z0-9_-]{1,64}$", body="PriorityUpdate"),
    },
    "/v2/projects": {
        "get": operation("v24Projects", array(ref("Project")), role="admin.read"),
        "post": operation("v24CreateProject", ref("Project"), role="admin.write",
                          body="ProjectCreate", success=(201,)),
    },
    "/v2/projects/{id}": {
        "get": operation("v24Project", ref("Project"), role="admin.read",
                         identifier="^[a-z0-9][a-z0-9-]{1,31}$"),
        "post": operation("v24UpdateProject", ref("Project"), role="admin.write",
                          identifier="^[a-z0-9][a-z0-9-]{1,31}$"),
    },
    "/v2/projects/{id}/members": {
        "post": operation("v24AddMember", ref("Project"), role="admin.write",
                          identifier="^[a-z0-9][a-z0-9-]{1,31}$", body="MemberUpdate"),
    },
    "/v2/projects/{id}/members/{subject}": {
        "delete": operation("v24RemoveMember", ref("Project"), role="admin.write",
                            identifier="^[a-z0-9][a-z0-9-]{1,31}$"),
    },
    "/v2/ingress/{channel}": {"post": ingress_operation()},
    "/v2/me": {"get": operation("v24SubjectMe", {"type": "object"}, role="authenticated subject")},
    "/v2/workspace/snapshot": {"get": operation("v40WorkspaceSnapshot", {"type": "object"},
                                                role="task.read for non-gateway role")},
    "/v2/openapi.json": {"get": operation("v24OpenAPI", {"type": "object"},
                                          role="public", success=(200,),
                                          errors=())},
}


def build_schemas():
    model_used = {"channel": enum("primary", "backup"), "model": TEXT}
    provider_patch = record({"base_url": TEXT, "model": TEXT, "api_key": {**TEXT, "writeOnly": True},
                             "clear_key": BOOL}, [])
    provider_status = record({"base_url": TEXT, "model": TEXT, "configured": BOOL, "key_hint": TEXT})
    memory_names = ("PROJECT_RULES.md", "TASKS.md", "HANDOFF.md")
    confirmation = {"allow_parallel": BOOL, "confirmed_vms": array(TEXT)}
    vm_step = enum("pending", "running", "done", "skipped", "failed")
    asset_metadata = {"id": TEXT, "name": TEXT, "source": TEXT, "purpose": TEXT,
                      "proxy_address": TEXT, "endpoint": TEXT, "region": TEXT,
                      "conflict": BOOL, "proxy_expires_on": TEXT}
    vm_metadata = {"proxy_note": TEXT, "proxy_endpoint": TEXT, "proxy_region": TEXT,
                   "purpose": TEXT, "timezone": TEXT, "share_path": TEXT, "force_proxy_conflict": BOOL,
                   "software": array(TEXT), "cooldown_until": {**INTEGER, "nullable": True},
                   "proxy_expires_on": TEXT}
    return {
        "AIProviderConfig": record({"primary": provider_status, "backup": provider_status}),
        "AIProviderConfigPatch": record({"primary": provider_patch, "backup": provider_patch}, []),
        "AIProviderTest": record({"channel": enum("primary", "backup")}),
        "AIModelUsed": record(model_used),
        "AIProject": record({"vm_name": TEXT}),
        "AIProjectList": record({"projects": array(record({"vm_name": TEXT, "label": TEXT}))}),
        "AIMemoryFile": record({"exists": BOOL, "available": BOOL, "content": TEXT, "revision": TEXT,
                                "updated_at": {**INTEGER, "nullable": True}, "stale": BOOL},
                               ["exists", "content", "revision", "updated_at", "stale"]),
        "AIMemory": record({"files": record({name: ref("AIMemoryFile") for name in memory_names})}),
        "AIMemorySave": record({"vm_name": TEXT, "filename": enum(*memory_names), "revision": TEXT, "content": TEXT}),
        "AIPlanRequest": record({"vm_name": TEXT, "requirement": {**TEXT, "maxLength": 400},
                                 "target": enum("Codex", "Antigravity")}),
        "AIPlanResult": record({**model_used, "tasks": TEXT, "prompt": TEXT}),
        "AIHandoffDraft": record({**model_used, "content": {**TEXT, "maxLength": 300}, "truncated": BOOL}),
        "AIReviewResult": record({**model_used, "severity": enum("red", "yellow", "green"),
                                  "summary": TEXT, "truncated": BOOL}),
        "CodexDualRequest": record({}),
        "CodexDualAccount": record({
            "status": enum("idle", "opening_local", "starting_vm", "waiting_guest", "requested", "setup_required", "failed"),
            "code": TEXT,
        }, ["status"]),
        "CodexDualStatus": record({"attempt_id": NULLABLE_TEXT, "vm_name": TEXT, "busy": BOOL,
                                   "a": ref("CodexDualAccount"), "b": ref("CodexDualAccount")}),
        "LocalVMCreate": record({"account_id": TEXT, **vm_metadata, **confirmation}, ["account_id"]),
        "LocalVMSettings": record({"name": TEXT, **vm_metadata}, ["name"]),
        "LocalVMAction": record({"name": TEXT, "cache_checked": BOOL, **confirmation}, ["name"]),
        "LocalVMHandoff": record({"name": TEXT, "from_name": TEXT, "cache_checked": BOOL}),
        "LocalVMSharePreview": record({"account_id": TEXT, "share_path": TEXT}),
        "VMHandoffNote": record({"available": BOOL, "exists": BOOL, "content": TEXT,
                                 "updated_at": {**INTEGER, "nullable": True}, "stale": BOOL, "revision": TEXT}),
        "VMHandoffNoteWrite": record({"name": TEXT, "revision": TEXT, "content": {**TEXT, "maxLength": 300}}),
        "VMHandoffPlan": record({
            "name": TEXT, "recommended": TEXT, "cleanup_available": BOOL, "note": ref("VMHandoffNote"),
            "note_error": TEXT, "options": array(record({"name": TEXT, "matched_software": array(TEXT),
                                                        "same_project": BOOL})),
        }),
        "VMHandoffRequest": record({"name": TEXT, "next_name": TEXT, "clean_cache": BOOL, "confirmed": BOOL,
                                    "cooldown": enum("none", "2h", "3h", "5h", "tomorrow")}),
        "VMHandoffProgress": record({
            "id": NULLABLE_TEXT, "name": TEXT, "next_name": TEXT, "code": TEXT,
            "status": enum("idle", "running", "completed", "failed"),
            "steps": record({step: vm_step for step in ("cache", "cooldown", "shutdown", "start")}),
        }, ["id", "status", "steps"]),
        "VMSnapshots": record({"name": TEXT, "powered_off": BOOL,
                               "snapshots": array(record({"id": TEXT, "name": TEXT}))}),
        "VMSnapshotTake": record({"name": TEXT, "snapshot_name": TEXT}, ["name"]),
        "VMSnapshotRestore": record({"name": TEXT, "snapshot_id": TEXT, "confirm_vm": TEXT, "confirmed": BOOL}),
        "AssetMetadataBackup": record({
            "schema_version": INTEGER, "exported_at": INTEGER,
            "vms": array(record({**asset_metadata, "timezone": TEXT, "software": array(TEXT),
                                  "cooldown_until": {**INTEGER, "nullable": True}, "share_configured": BOOL})),
            "fingerprints": array(record({**asset_metadata, "archived": BOOL})),
            "proxy_presets": array(ref("ProxyPreset")),
        }),
        "ProxyPingRequest": record({"proxy_address": {**TEXT, "maxLength": 1024,
            "description": "A registered public proxy endpoint with an explicit port; URL userinfo is discarded."}}),
        "ProxyPingResult": record({"reachable": BOOL, "latency_ms": {**INTEGER, "minimum": 0, "nullable": True},
                                    "status": enum("ok", "timeout", "invalid"), "message": TEXT}),
        "AssetQuickSettings": {"oneOf": [
            record({"asset_id": TEXT, "note": {**TEXT, "maxLength": 240}}),
            record({"asset_id": TEXT, "proxy_expires_on": TEXT}),
            record({"asset_id": TEXT, "proxy_address": {**TEXT, "description": "Proxy URL without credentials, including port."},
                    "force_proxy_conflict": BOOL}, ["asset_id", "proxy_address"]),
        ]},
        "ProxyPreset": record({"name": {**TEXT, "minLength": 1, "maxLength": 48},
                               "address": {**TEXT, "description": "Proxy URL without credentials, including port."}}),
        "ManagedBrowserProfile": record({
            "profile_key": TEXT, "name": TEXT, "purpose": TEXT, "proxy_endpoint": TEXT,
            "proxy_port": INTEGER, "proxy_expires_on": TEXT, "force_proxy_conflict": BOOL,
        }, []),
        "TaskCursorPage": record({"items": array(ref("Task")), "next_cursor": NULLABLE_TEXT,
                                  "has_more": BOOL, "page_size": INTEGER}),
        "TaskOffsetPage": record({"items": array(ref("Task")), "page": INTEGER,
                                  "page_size": INTEGER, "total": INTEGER}),
        "AuditCursorPage": record({"items": array(ref("Event")), "next_cursor": NULLABLE_TEXT,
                                   "has_more": BOOL, "page_size": INTEGER}),
        "AuditOffsetPage": record({"items": array(ref("Event")), "page": INTEGER,
                                   "page_size": INTEGER, "total": INTEGER}),
        "Error": record({"error": TEXT, "detail": {"description": "Operation-specific error details"}},
                        ["error"]),
        "StatusUpdate": record({"status": TEXT}),
        "SendConfirmation": record({"resolution": enum("sent", "not_sent")}),
        "V40ReconcileRequest": record({"resolution": enum("allow_retry", "confirm_failed", "confirm_success"),
                                       "note": TEXT}, ["resolution"]),
        "V40AcceptRequest": record({"accepted": BOOL, "note": TEXT}, ["accepted"]),
        "PriorityUpdate": record({"priority": {**INTEGER, "minimum": 0, "maximum": 1000}}),
        "ProjectCreate": record({"project_id": TEXT, "name": TEXT,
                                 "description": TEXT}, ["project_id", "name"]),
        "Project": record({"project_id": TEXT, "name": TEXT, "mode": TEXT,
                           "description": TEXT, "created_at": NUMBER,
                           "updated_at": NUMBER, "members": array({"type": "object"})}),
        "MemberUpdate": record({"subject_id": TEXT,
                                "role": enum("owner", "operator", "member", "viewer")}),
        "Budget": record({"project_id": TEXT, "name": TEXT,
                          "monthly_micros": INTEGER, "per_task_micros": INTEGER,
                          "spent_micros": INTEGER, "monthly_remaining_micros": INTEGER,
                          "updated_at": NUMBER, "attribution": TEXT}),
        "BudgetUpdate": record({"project_id": TEXT, "monthly_micros": INTEGER,
                                "per_task_micros": INTEGER}, ["project_id"]),
        "IngressMessage": record({"platform_message_id": TEXT, "sender": TEXT,
                                  "text": TEXT}, ["platform_message_id", "sender", "text"]),
        "Message": record({"message_id": TEXT, "channel": TEXT,
                           "platform_message_id": TEXT, "sender": TEXT, "text": TEXT,
                           "state": TEXT, "attempts": INTEGER,
                           "task_id": NULLABLE_TEXT, "reply_text": NULLABLE_TEXT,
                           "error": NULLABLE_TEXT, "created_at": NUMBER,
                           "updated_at": NUMBER}),
        "MessagePage": record({"items": array(ref("Message")), "page": INTEGER,
                               "page_size": INTEGER, "total": INTEGER}),
        "Service": record({"service_id": TEXT, "name": TEXT, "kind": TEXT,
                           "dependencies": array(TEXT), "status": TEXT,
                           "started_at": {"type": "number", "nullable": True},
                           "heartbeat_at": {"type": "number", "nullable": True},
                           "restart_count": INTEGER, "last_error": NULLABLE_TEXT}),
        "Alert": record({"alert_id": INTEGER, "severity": TEXT, "source": TEXT,
                         "message": TEXT, "state": TEXT, "created_at": NUMBER,
                         "acked_at": {"type": "number", "nullable": True}}),
        "TaskSubmit": record({
            "project": enum("demo"), "title": {"type": "string", "minLength": 1,
                                               "maxLength": 120},
            "task_type": enum("python"), "approval_required": BOOL,
            "scenario": enum("standard", "failure_once"),
            "priority": {**INTEGER, "minimum": 0, "maximum": 100},
            "channel": enum("api", "qq", "bilibili"), "goal": {"type": "string",
                                                              "maxLength": 500}},
            ["title"]),
        "CancelRequest": record({"reason": {"type": "string", "minLength": 1,
                                            "maxLength": 64}}, []),
        "StudioDecisionPlan": record({"path": TEXT, "symbol": TEXT, "cases": {"type": "array",
                                        "items": {"type": "array", "items": INTEGER, "minItems": 2, "maxItems": 2}},
                                      "revision": INTEGER}),
        "StudioDecisionSelection": record({"kind": enum("minimal_surgical", "architectural_fix", "safe_replan_or_reject"),
                                           "fence": {"type": "object"}, "sha256": TEXT}),
        "ApprovalRequest": record({"approved": BOOL,
                                   "revision": {**INTEGER, "minimum": 1,
                                                "maximum": 2147483647}}),
        "ReconciliationRequest": record({"resolution": enum("applied", "not_applied")}),
        "ClaimRequest": record({"workspace": {"type": "string", "maxLength": 64}}, []),
        "RenewRequest": record({"generation": {**INTEGER, "minimum": 1},
                                "extend": {**NUMBER, "minimum": 1, "maximum": 3600}},
                               ["generation"]),
        "FinishRequest": record({"generation": {**INTEGER, "minimum": 1}, "output": {"type": "string"},
                                 "accepted": BOOL, "error": TEXT}, ["generation"]),
        "EffectRequest": record({"generation": {**INTEGER, "minimum": 1}, "effect_key": TEXT, "kind": TEXT,
                                 "idempotent": BOOL, "detail": TEXT},
                                ["generation", "effect_key", "kind"]),
        "HandoffCreate": record({
            "task_id": TEXT, "to_subject": TEXT, "reason": TEXT,
            "completed_work": {"type": "array", "items": TEXT},
            "pending_work": {"type": "array", "items": TEXT},
            "modified_files": {"type": "array", "items": TEXT},
            "test_results": {"type": "array", "items": TEXT},
            "restrictions": {"type": "array", "items": TEXT},
            "current_commit": NULLABLE_TEXT, "current_attempt_id": NULLABLE_TEXT,
            "detail": {"type": "object"}}),
        "Task": record({"task_id": TEXT, "title": TEXT, "project": enum("demo"),
                        "state": enum("queued", "awaiting_approval", "awaiting_reassignment",
                                      "running", "awaiting_review", "rework",
                                      "needs_reconciliation", "succeeded", "failed",
                                      "cancelled"),
                        "task_type": enum("python"), "cycle": INTEGER,
                        "created_at": NUMBER, "updated_at": NUMBER, "revision": INTEGER,
                        "approval_required": BOOL, "result": NULLABLE_TEXT,
                        "error": NULLABLE_TEXT, "source_subject": TEXT,
                        "channel": enum("api", "qq", "bilibili"), "priority": INTEGER,
                        "last_notified_state": TEXT}),
        "TaskDetail": record({"task_id": TEXT, "title": TEXT, "project": enum("demo"),
                              "state": TEXT, "task_type": enum("python"),
                              "cycle": INTEGER, "created_at": NUMBER, "updated_at": NUMBER,
                              "revision": INTEGER, "approval_required": BOOL,
                              "result": NULLABLE_TEXT, "error": NULLABLE_TEXT,
                              "executions": array({"type": "object"}),
                              "audit": array({"type": "object"}),
                              "handoffs": array({"type": "object"}),
                              "blocker": NULLABLE_TEXT, "source_subject": TEXT,
                              "channel": TEXT, "priority": INTEGER}),
        "TaskResult": record({"task_id": TEXT, "state": TEXT, "result": NULLABLE_TEXT}),
        "Assignment": record({"attempt_id": TEXT, "generation": {**INTEGER, "minimum": 1},
                              "task_id": TEXT, "project": enum("demo"), "agent_id": TEXT,
                              "phase": enum("write", "review"), "cycle": INTEGER,
                              "attempt": INTEGER, "deadline": NUMBER, "scenario": TEXT,
                              "code": TEXT, "workspace_lock": TEXT}),
        "Lease": record({"attempt_id": TEXT, "task_id": TEXT, "agent_id": TEXT,
                         "phase": enum("write", "review"), "generation": {**INTEGER, "minimum": 1},
                         "state": TEXT, "deadline": NUMBER, "renewals": INTEGER}),
        "Effect": record({"effect_id": TEXT, "attempt_id": TEXT, "task_id": TEXT,
                          "effect_key": TEXT, "kind": TEXT, "idempotent": BOOL,
                          "state": TEXT, "detail": TEXT}),
        "Notification": record({"notification_id": TEXT, "channel": TEXT, "target": TEXT,
                                "state": TEXT, "attempts": INTEGER,
                                "payload": {"type": "object"}, "created_at": NUMBER,
                                "delivered_at": {"type": "number", "nullable": True}}),
        "Handoff": record({"handoff_id": TEXT, "task_id": TEXT, "project": enum("demo"),
                           "from_subject": TEXT, "to_subject": TEXT, "reason": TEXT,
                           "current_commit": NULLABLE_TEXT,
                           "current_attempt_id": NULLABLE_TEXT,
                           "completed_work": array(TEXT), "pending_work": array(TEXT),
                           "modified_files": array(TEXT), "test_results": array(TEXT),
                           "restrictions": array(TEXT), "state": TEXT,
                           "created_at": NUMBER, "accepted_at": {"type": "number",
                                                                 "nullable": True},
                           "detail": {"type": "object"}}),
        "Agent": record({"agent_id": TEXT, "subject_id": TEXT, "name": TEXT,
                         "kind": TEXT, "provider": TEXT, "model_id": NULLABLE_TEXT,
                         "capabilities": array(TEXT), "project_grants": array(TEXT),
                         "status": enum("online", "offline", "disabled")}),
        "Approval": record({"task_id": TEXT, "title": TEXT, "project": enum("demo"),
                            "state": TEXT, "revision": INTEGER}),
        "Execution": record({"attempt_id": TEXT, "task_id": TEXT, "agent_id": TEXT,
                             "phase": enum("write", "review"), "cycle": INTEGER,
                             "attempt": INTEGER, "state": TEXT, "started_at": NUMBER,
                             "deadline": NUMBER, "finished_at": {"type": "number",
                                                                 "nullable": True},
                             "error": NULLABLE_TEXT}),
        "Model": record({"model_id": TEXT, "provider": TEXT, "model": TEXT,
                         "kind": enum("mock", "real"), "capabilities": array(TEXT),
                         "status": TEXT, "quota_source": TEXT,
                         "remaining_calls": {**INTEGER, "nullable": True},
                         "priority": INTEGER,
                         "cost_per_1k_micros": {**INTEGER, "nullable": True},
                         "label": TEXT}),
        "CostSummary": record({"currency": TEXT, "cost_source": TEXT,
                               "group": enum("subject", "model", "source", "day", "month"),
                               "items": array({"type": "object"})},
                              ["currency", "cost_source", "items"]),
        "Event": record({"event_id": TEXT, "type": TEXT, "task_id": NULLABLE_TEXT,
                         "subject_id": NULLABLE_TEXT, "payload": {"type": "object"},
                         "created_at": NUMBER}),
        "Lock": record({"lock_key": TEXT, "project": TEXT, "subject_id": TEXT,
                        "attempt_id": NULLABLE_TEXT, "acquired_at": NUMBER,
                        "heartbeat_at": NUMBER, "expires_at": NUMBER, "state": TEXT}),
        "Health": record({"status": enum("HEALTHY", "DEGRADED"),
                          "checks": array({"type": "object"}),
                          "mock_execution": BOOL, "real_channels": TEXT}),
        "Config": record({"project": TEXT, "state_root": TEXT, "database": TEXT,
                          "limits": {"type": "object"}, "scopes": {"type": "object"},
                          "channels": {"type": "object"},
                          "real_integrations": TEXT, "models": TEXT}),
        "Overview": record({"project": enum("demo"), "tasks": {"type": "object"},
                            "agents_online": INTEGER, "executions_running": INTEGER,
                            "outbox": {"type": "object"},
                            "workspace_locks_held": INTEGER,
                            "handoffs_offered": INTEGER, "models": INTEGER,
                            "health": TEXT, "real_integrations": TEXT,
                            "mock_label": TEXT}),
    }


def build_document():
    return {
        "openapi": "3.0.3",
        "info": {"title": "JJH Builds V2.4 Unified Platform API",
                 "version": "2.4.0-mock",
                 "description": "SQLite-persisted unified gateway, execution plane and "
                                "control center. Real QQ/Bilibili/provider transports are "
                                "BLOCKED; execution backend and notifications are MOCK."},
        "servers": [{"url": "http://127.0.0.1:{port}", "description": "local loopback"}],
        "x-mock-only": True,
        "x-blocked": ["real QQ/Bilibili delivery", "real provider credentials",
                      "production deployment"],
        "components": {
            "securitySchemes": {"subjectBearer": {"type": "http", "scheme": "bearer",
                                                  "description": "V2.4 subject token"}},
            "schemas": build_schemas(),
        },
        "paths": OPERATIONS,
    }
