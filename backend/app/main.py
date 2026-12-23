"""FastAPI entry point.

    uvicorn app.main:app --reload --port 8000

All routes live under /api. Interactive docs: http://localhost:8000/api/docs
"""

import logging
import re
import time
import uuid

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse

from .config import get_settings
from .logging_setup import request_id_var, setup_logging
from .routes import auth, books, system
from .services.ai import AIServiceError

settings = get_settings()
setup_logging(settings.log_level)
log = logging.getLogger("api")
if settings.ai_provider == "fake":
    log.warning("AI_PROVIDER=fake: summaries and answers are NOT real. Use only for local development.")

app = FastAPI(
    title="Book Summarizer API",
    version="1.0.0",
    docs_url="/api/docs",
    openapi_url="/api/openapi.json",
    redoc_url=None,
)

for r in (auth.router, books.router, system.router):
    app.include_router(r, prefix="/api")


# ---------- error handlers: always {"detail": "<human readable string>"} ----------
@app.exception_handler(RequestValidationError)
def validation_error(_request: Request, exc: RequestValidationError):
    first = exc.errors()[0]
    field = ".".join(str(p) for p in first["loc"] if p not in ("body", "query", "path"))
    message = first["msg"].removeprefix("Value error, ")
    return JSONResponse({"detail": f"{field}: {message}" if field else message}, status_code=422)


@app.exception_handler(AIServiceError)
def ai_error(_request: Request, exc: AIServiceError):
    return JSONResponse({"detail": str(exc)}, status_code=exc.status)


_REQUEST_ID = re.compile(r"[A-Za-z0-9._-]{1,64}")


# ---------- request id + access log + last-resort 500 ----------
# Registered BEFORE CORS so CORS wraps it: even our 500 responses get CORS
# headers, otherwise the browser would hide the error as a "network error".
@app.middleware("http")
async def request_context(request: Request, call_next):
    # Accept a caller's (e.g. Nginx's) request id only if it is short and plain,
    # so log lines can't be forged or flooded through this header.
    incoming = request.headers.get("x-request-id", "")
    rid = incoming if _REQUEST_ID.fullmatch(incoming) else uuid.uuid4().hex[:16]
    token = request_id_var.set(rid)
    start = time.perf_counter()
    try:
        response = await call_next(request)
    except Exception:
        log.exception("unhandled error")
        response = JSONResponse({"detail": "Internal server error", "request_id": rid}, status_code=500)
    response.headers["X-Request-ID"] = rid
    log.info("request", extra={
        "method": request.method, "path": request.url.path, "status": response.status_code,
        "ms": round((time.perf_counter() - start) * 1000, 1),
    })
    request_id_var.reset(token)
    return response


app.add_middleware(
    CORSMiddleware,
    allow_origins=settings.cors_origin_list,
    allow_methods=["*"],
    allow_headers=["*"],
    expose_headers=["X-Request-ID"],
)
