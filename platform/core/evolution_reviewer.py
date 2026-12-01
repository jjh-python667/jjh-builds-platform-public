"""Enroll a local protected GrokBot identity for independent evolution reviews."""

from hashlib import sha256
import json
import re
import sqlite3

from .aggregation_probes import grokbot_token
from .service import APIError


REVIEW_SCOPE = "evolution.review"


def can_review(subject):
    scopes = subject["scopes"]
    return "approval.decide" in scopes or subject["subject_id"] == "grokbot" and REVIEW_SCOPE in scopes


def enroll_local_reviewer(gateway, runtime, *, disallowed_digests=()):
    token = grokbot_token(runtime / "secrets", lambda _: "")
    if not token:
        return False
    digest = sha256(token.encode("ascii")).hexdigest()
    if not re.fullmatch(r"[A-Za-z0-9_-]{32,128}", token) or digest in disallowed_digests:
        raise APIError(409, "GROKBOT_REVIEWER_CREDENTIAL_INVALID")
    try:
        with gateway.transaction() as db:
            row = db.execute("SELECT scopes,token_sha256,status FROM v24_subjects WHERE subject_id='grokbot'").fetchone()
            if row is None:
                raise APIError(503, "GROKBOT_REVIEWER_UNAVAILABLE")
            scopes = set(json.loads(row["scopes"]))
            if REVIEW_SCOPE in scopes and row["token_sha256"] == digest and row["status"] == "active":
                return True
            db.execute("""UPDATE v24_subjects SET token_sha256=?,status='active',scopes=?,updated_at=?
                WHERE subject_id='grokbot'""",
                (digest, json.dumps(sorted(scopes | {REVIEW_SCOPE})), gateway.clock()))
            gateway._event(db, "evolution.local_reviewer_enrolled", subject_id="system:evolution",
                           payload={"reviewer": "grokbot", "credential_storage": "dpapi"})
    except sqlite3.IntegrityError:
        raise APIError(409, "GROKBOT_REVIEWER_CREDENTIAL_CONFLICT") from None
    return True
