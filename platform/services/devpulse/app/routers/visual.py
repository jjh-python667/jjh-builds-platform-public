from io import BytesIO
from pathlib import Path
import re
from uuid import UUID, uuid4

from fastapi import APIRouter, Depends, HTTPException, Request, UploadFile
from fastapi.responses import FileResponse
from PIL import Image

from ..auth import require_api_key
from ..services.diff_engine import ImageTooLarge, compare

router = APIRouter()


@router.post("/api/visual/diff", dependencies=[Depends(require_api_key)])
def diff(request: Request, before: UploadFile, after: UploadFile):
    byte_limit = 8_000_000
    images = [upload.file.read(byte_limit + 1) for upload in (before, after)]
    if any(len(image) > byte_limit for image in images):
        raise HTTPException(status_code=413, detail="Images too large")
    report_id = uuid4()
    output = request.app.state.settings.data_dir / "reports" / str(report_id)
    try:
        result = compare(BytesIO(images[0]), BytesIO(images[1]), output)
    except (Image.DecompressionBombError, ImageTooLarge) as exc:
        raise HTTPException(status_code=413, detail="Image pixel limit exceeded") from exc
    except (OSError, ValueError) as exc:
        if output.exists():
            raise
        raise HTTPException(status_code=422, detail="Expected two valid PNG/JPEG images") from exc
    base = f"/api/visual/reports/{report_id}"
    legacy = f"/api/visual/{report_id.hex}"
    return {
        **result, "report_url": f"{legacy}/report.json",
        "image_url": f"{legacy}/battle_report.png", "report_json": f"{base}/report.json",
        "battle_report_png": f"{base}/battle_report.png",
    }


@router.get("/api/visual/reports/{report_id}/{filename}", dependencies=[Depends(require_api_key)])
def download(request: Request, report_id: UUID, filename: str):
    return report_file(request, report_id, filename)


@router.get("/api/visual/{run}/{filename}", dependencies=[Depends(require_api_key)])
def download_legacy(request: Request, run: str, filename: str):
    if not re.fullmatch(r"[0-9a-f]{32}", run):
        raise HTTPException(status_code=404)
    return report_file(request, UUID(hex=run), filename)


def report_file(request: Request, report_id: UUID, filename: str):
    if filename not in {"report.json", "battle_report.png"}:
        raise HTTPException(status_code=404)
    path: Path = request.app.state.settings.data_dir / "reports" / str(report_id) / filename
    if not path.is_file():
        raise HTTPException(status_code=404)
    return FileResponse(path)
