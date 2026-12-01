"""Authenticated human memory management and agent proposal intake."""

import sqlite3
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, Field

from ..auth import require_api_key

router = APIRouter(prefix="/api/memory", dependencies=[Depends(require_api_key)])
Layer = Literal["AGENTS.md", "KEY.md", "USER.md", "MEMORY.md"]


class Entry(BaseModel):
    target_file: Layer
    content: str = Field(min_length=1, max_length=32000)
    tags: str = Field("", max_length=1024)
    local_only: bool = False


class Proposal(Entry):
    reason: str = Field("", max_length=4000)
    source_event_id: str = Field("", max_length=200)


class EntryId(BaseModel):
    target_file: Layer
    id: str = Field(min_length=1, max_length=100)


class RawFile(BaseModel):
    target_file: Layer
    text: str = Field(max_length=2_000_000)


class Decision(BaseModel):
    action: Literal["approve", "reject"]
    target_file: Layer | None = None


def invoke(method, *args, **kwargs):
    try:
        return method(*args, **kwargs)
    except LookupError as exc:
        raise HTTPException(404, str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc
    except (OSError, sqlite3.Error) as exc:
        raise HTTPException(503, "Memory storage unavailable") from exc


@router.get("/files")
def files(request: Request):
    return {"files": invoke(request.app.state.memory.files)}


@router.post("/files/save")
def save(request: Request, payload: RawFile):
    return invoke(request.app.state.memory.save, payload.target_file, payload.text)


@router.post("/entries")
def entries(request: Request, payload: Entry):
    return invoke(request.app.state.memory.add, payload.target_file, payload.content, payload.tags, payload.local_only)


@router.post("/archive")
def archive(request: Request, payload: EntryId):
    return invoke(request.app.state.memory.archive, payload.target_file, payload.id)


@router.get("/proposals")
def proposals(request: Request, status: str = "pending"):
    return invoke(request.app.state.memory.proposals, status)


@router.post("/proposals")
def propose(request: Request, payload: Proposal):
    return invoke(request.app.state.memory.propose, **payload.model_dump())


@router.post("/proposals/{identifier}/decide")
def decide(request: Request, identifier: int, payload: Decision):
    return invoke(request.app.state.memory.decide, identifier, payload.action, payload.target_file)


@router.post("/context")
def context(request: Request, payload: dict[str, str]):
    return invoke(request.app.state.memory.context, payload.get("task", ""))
