"""Invariants shared by migration and verification of a published candidate."""

import json

from worker.worker import pai_worker as worker


class MigrationError(ValueError):
    pass


IMMUTABLE_TASK = ("schema", "task_id", "request_key", "created_at", "action",
                  "max_attempts", "credential_ref", "approval_ref")
IMMUTABLE_APPROVAL = ("schema", "approval_id", "task_id", "action_digest", "scope", "single_use")
# Only original rows are verified. State snapshots may advance through Worker events.
EXACT_KEYS = {
    "meta": ("key",), "events": ("task_id", "seq"), "logs": ("task_id", "seq"),
    "artifacts": ("task_id", "name"), "artifact_lines": ("task_id", "name", "seq"),
    "idem": ("key_hash",), "nonces": ("nonce",), "demo_tasks": ("task_id",),
    "demo_dispatches": ("project", "agent", "request_key"),
}


def _binding_error():
    return MigrationError("SUBMISSION_BINDING_INVALID")


def validate_submission_bindings(conn, tasks):
    indexed = set()
    for key_hash, task_id, stored_key in conn.execute(
            "SELECT key_hash,task_id,request_key FROM idem"):
        task = tasks.get(task_id)
        if (task is None or task_id in indexed or stored_key != task["request_key"]
                or key_hash != worker.sha256_hex(stored_key.encode("ascii"))[:32]):
            raise _binding_error()
        indexed.add(task_id)
    if indexed != tasks.keys():
        raise _binding_error()
    created = set()
    for task_id, raw in conn.execute("SELECT task_id,body FROM events WHERE seq=1"):
        event = json.loads(raw)
        if (event.get("task_id") != task_id or event.get("type") != "task.created"
                or event.get("payload_digest") != worker.digest(
                    {"request_key": tasks[task_id]["request_key"]})):
            raise _binding_error()
        created.add(task_id)
    if created != tasks.keys():
        raise _binding_error()


def _same_identity(original, current, names):
    return all(original.get(name) == current.get(name) for name in names)


def _verify_task(target, raw_previous, raw_current):
    previous, current = json.loads(raw_previous), json.loads(raw_current)
    if not _same_identity(previous, current, IMMUTABLE_TASK):
        return False
    if current["revision"] == previous["revision"]:
        return raw_current == raw_previous
    if (current["revision"] < previous["revision"] or current["attempt"] < previous["attempt"]
            or (previous["state"] in worker.TERMINAL and previous["state"] != current["state"])):
        return False
    for (raw_event,) in target.execute("SELECT body FROM events WHERE task_id=?",
                                        (current["task_id"],)):
        event = json.loads(raw_event)
        if event.get("revision") == current["revision"] and event.get("to") == current["state"]:
            return True
    return False


def _verify_approval(backup, target, raw_previous, raw_current):
    if raw_current == raw_previous:
        return True
    previous, current = json.loads(raw_previous), json.loads(raw_current)
    next_state = {"APPROVED": "QUEUED", "REJECTED": "FAILED"}.get(current["state"])
    if (previous["state"] != "PENDING" or next_state is None
            or not _same_identity(previous, current, IMMUTABLE_APPROVAL)):
        return False
    task_id = current["task_id"]
    (cutoff,) = backup.execute("SELECT MAX(seq) FROM events WHERE task_id=?", (task_id,)).fetchone()
    for (raw_event,) in target.execute(
            "SELECT body FROM events WHERE task_id=? AND seq>?", (task_id, cutoff)):
        event = json.loads(raw_event)
        if event.get("from") == "AWAITING_APPROVAL" and event.get("to") == next_state:
            return True
    return False


def verify_history(backup, target, source_format):
    """Require all original records, allowing legitimate new records and state transitions."""
    for table, keys in EXACT_KEYS.items():
        if not source_format and table in {"demo_tasks", "demo_dispatches"}:
            continue
        columns = [row[1] for row in backup.execute(f"PRAGMA table_info({table})")]
        positions = [columns.index(key) for key in keys]
        condition = " AND ".join(f"{key}=?" for key in keys)
        for original in backup.execute(f"SELECT * FROM {table}"):
            current = target.execute(f"SELECT * FROM {table} WHERE {condition}",
                                     tuple(original[index] for index in positions)).fetchone()
            if current != original:
                raise MigrationError("HISTORY_INTEGRITY_FAILED:" + table)
    for task_id, original in backup.execute("SELECT task_id,body FROM tasks"):
        current = target.execute("SELECT body FROM tasks WHERE task_id=?", (task_id,)).fetchone()
        if current is None or not _verify_task(target, original, current[0]):
            raise MigrationError("HISTORY_INTEGRITY_FAILED:tasks")
    for approval_id, original in backup.execute("SELECT approval_id,body FROM approvals"):
        current = target.execute("SELECT body FROM approvals WHERE approval_id=?",
                                 (approval_id,)).fetchone()
        if current is None or not _verify_approval(backup, target, original, current[0]):
            raise MigrationError("HISTORY_INTEGRITY_FAILED:approvals")
