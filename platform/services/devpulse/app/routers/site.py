from urllib.parse import urlsplit

from fastapi import APIRouter, BackgroundTasks, Request
from pydantic import BaseModel, Field
from slowapi import Limiter

from ..auth import client_hash
from ..services.notifier import notify

router = APIRouter()


class Visit(BaseModel):
    path: str = Field(min_length=1, max_length=512, pattern=r"^/[^?#]*$")
    referrer: str = Field("", max_length=512)


class Contact(BaseModel):
    name: str = Field(min_length=1, max_length=100)
    contact: str = Field(min_length=1, max_length=200)
    message: str = Field(min_length=1, max_length=4000)
    website: str = Field("", max_length=512)


@router.post("/api/visit")
def visit(request: Request, payload: Visit):
    try:
        referrer = urlsplit(payload.referrer).hostname or ""
    except ValueError:
        referrer = ""
    with request.app.state.db.connect() as db:
        db.execute(
            "INSERT INTO visits(path, referrer, ip_hash) VALUES (?, ?, ?)",
            (payload.path, referrer, client_hash(request)),
        )
    return {"ok": True}


@router.get("/api/stats")
def stats(request: Request):
    with request.app.state.db.connect() as db:
        totals = db.execute("""
            SELECT count(*) total_pv, count(DISTINCT ip_hash) total_uv,
                   count(*) FILTER (WHERE created_at >= date('now')) today_pv,
                   count(DISTINCT ip_hash) FILTER (WHERE created_at >= date('now')) today_uv
            FROM visits
        """).fetchone()
        paths = db.execute("""
            SELECT path, count(*) visits FROM visits
            GROUP BY path ORDER BY visits DESC, path LIMIT 5
        """).fetchall()
    return {**dict(totals), "top_paths": [dict(row) for row in paths]}


def register_contact(router: APIRouter, limiter: Limiter):
    @limiter.limit("2/10 minutes")
    def accept_contact(request: Request, payload: Contact, background_tasks: BackgroundTasks):
        with request.app.state.db.connect() as db:
            db.execute(
                "INSERT INTO contacts(name, contact, message, ip_hash) VALUES (?, ?, ?, ?)",
                (payload.name, payload.contact, payload.message, client_hash(request)),
            )
        background_tasks.add_task(
            notify, request.app.state.settings.webhook_url,
            "contact_received", "site",
        )
        return {"ok": True}

    @router.post("/api/contact")
    def contact(request: Request, payload: Contact, background_tasks: BackgroundTasks):
        if payload.website:
            return {"ok": True}
        return accept_contact(request=request, payload=payload, background_tasks=background_tasks)
