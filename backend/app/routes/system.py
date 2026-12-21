import logging

from fastapi import APIRouter, Depends, Response, status
from fastapi.responses import JSONResponse
from sqlalchemy import text
from sqlalchemy.orm import Session

from ..db import get_db
from ..schemas import ClientLog

router = APIRouter(tags=["system"])
client_log = logging.getLogger("frontend")


@router.get("/health")
def health(db: Session = Depends(get_db)):
    try:
        db.execute(text("SELECT 1"))
    except Exception:
        return JSONResponse({"status": "error", "database": "unreachable"}, status_code=status.HTTP_503_SERVICE_UNAVAILABLE)
    return {"status": "ok", "database": "ok"}


@router.post("/logs", status_code=status.HTTP_204_NO_CONTENT)
def frontend_log(entry: ClientLog):
    """Errors reported by the browser (frontend/lib/api.ts -> logError)."""
    client_log.warning("frontend error", extra={"context": entry.context, "error": entry.message, "url": entry.url})
    return Response(status_code=status.HTTP_204_NO_CONTENT)
