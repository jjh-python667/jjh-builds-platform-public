from fastapi import APIRouter, Depends, Request
from pydantic import BaseModel, Field

from ..auth import require_api_key

router = APIRouter()


class Status(BaseModel):
    state: str = Field(min_length=1, max_length=32)
    worker: str = Field("", max_length=100)
    task: str = Field("", max_length=140)


class Heartbeat(BaseModel):
    node_id: str = Field(pattern=r"^[A-Za-z0-9_-]{1,64}$")
    mem_free_mb: int = Field(ge=0, le=2**40)


@router.get("/api/status")
def status(request: Request):
    with request.app.state.db.connect() as db:
        return dict(db.execute(
            "SELECT state, worker, task, updated_at FROM system_status WHERE id=1"
        ).fetchone())


@router.post("/api/status", dependencies=[Depends(require_api_key)])
def set_status(request: Request, payload: Status):
    with request.app.state.db.connect() as db:
        db.execute("""
            UPDATE system_status SET state=?, worker=?, task=?, updated_at=CURRENT_TIMESTAMP WHERE id=1
        """, (payload.state, payload.worker, payload.task))
        updated = db.execute("SELECT state, worker, task, updated_at FROM system_status WHERE id=1").fetchone()
    return {"ok": True, **dict(updated)}


@router.post("/api/heartbeat", dependencies=[Depends(require_api_key)])
def heartbeat(request: Request, payload: Heartbeat):
    with request.app.state.db.connect() as db:
        db.execute("""
            INSERT INTO heartbeats(node_id, mem_free_mb) VALUES (?, ?)
            ON CONFLICT(node_id) DO UPDATE
            SET mem_free_mb=excluded.mem_free_mb, last_seen_at=CURRENT_TIMESTAMP
        """, (payload.node_id, payload.mem_free_mb))
    return {"ok": True}
