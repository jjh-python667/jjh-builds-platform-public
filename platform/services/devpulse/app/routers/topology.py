"""Run snapshots, SSE subscriptions and atomic wake consumption."""

import asyncio
import json
from collections.abc import AsyncIterator
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field
from starlette.concurrency import run_in_threadpool

from ..auth import require_api_key

router = APIRouter(prefix="/api/topology")
AUTH = [Depends(require_api_key)]


class Node(BaseModel):
    node_id: str
    run_id: str
    parent_id: str | None = None
    name: str = Field(min_length=1, max_length=200)
    node_type: Literal["root", "workflow", "subagent", "tool"]
    role_tag: str = Field("", max_length=100)
    status: Literal["pending", "running", "waiting", "done", "failed", "paused"] = "pending"
    message: str = Field("", max_length=4000)
    progress_text: str = Field("", max_length=100)
    model_name: str = Field("", max_length=200)
    detail: dict = Field(default_factory=dict)
    started_at: str | None = None
    updated_at: str | None = None
    finished_at: str | None = None


class RunId(BaseModel):
    run_id: str


class Subscriptions:
    def __init__(self):
        self.listeners = set()

    def publish(self, run_id):
        for selected, queue in self.listeners:
            if selected in ("latest", run_id) and not queue.full():
                queue.put_nowait(run_id)

    async def stream(self, store, run_id) -> AsyncIterator[str]:
        queue = asyncio.Queue(maxsize=1)
        subscription = (run_id, queue)
        self.listeners.add(subscription)
        try:
            yield await self.snapshot(store, run_id)
            while True:
                try:
                    await asyncio.wait_for(queue.get(), timeout=10)
                except TimeoutError:
                    yield "event: heartbeat\ndata: {}\n\n"
                else:
                    yield await self.snapshot(store, run_id)
        finally:
            self.listeners.discard(subscription)

    @staticmethod
    async def snapshot(store, run_id):
        data = await run_in_threadpool(store.tree, run_id)
        return "event: topology\ndata: " + json.dumps(data, ensure_ascii=False) + "\n\n"


@router.post("/node/upsert", dependencies=AUTH)
async def upsert(request: Request, payload: Node):
    try:
        data = payload.model_dump(exclude_unset=True)
        node = await run_in_threadpool(request.app.state.topology.upsert, **data)
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc
    request.app.state.subscriptions.publish(node["run_id"])
    return node


@router.get("/runs")
def runs(request: Request):
    return {"runs": request.app.state.topology.runs()}


@router.get("/tree")
def tree(request: Request, run_id: str = "latest"):
    return request.app.state.topology.tree(run_id)


@router.get("/stream")
async def stream(request: Request, run_id: str = "latest"):
    return StreamingResponse(
        request.app.state.subscriptions.stream(request.app.state.topology, run_id),
        media_type="text/event-stream", headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


@router.post("/node/{node_id}/wake", dependencies=AUTH)
async def wake(request: Request, node_id: str):
    try:
        result = await run_in_threadpool(request.app.state.topology.wake, node_id)
    except LookupError as exc:
        raise HTTPException(404, str(exc)) from exc
    request.app.state.subscriptions.publish(result["run_id"])
    return result


@router.post("/wake/consume", dependencies=AUTH)
async def consume(request: Request, payload: RunId):
    nodes = await run_in_threadpool(request.app.state.topology.consume, payload.run_id)
    if nodes:
        request.app.state.subscriptions.publish(payload.run_id)
    return {"node_ids": nodes}


@router.get("/telemetry")
def telemetry(request: Request):
    with request.app.state.db.connect() as db:
        heartbeat = db.execute("SELECT mem_free_mb FROM heartbeats ORDER BY last_seen_at DESC LIMIT 1").fetchone()
        count = db.execute("SELECT count(*) FROM memory_proposals WHERE status='pending'").fetchone()[0]
    return {"mem_free_mb": heartbeat[0] if heartbeat else None, "unread_count": count}
