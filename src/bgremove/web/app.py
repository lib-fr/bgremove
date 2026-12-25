"""FastAPI web app: drag-and-drop background removal.

Exposes:
    GET  /              -> the single-page UI (static/index.html)
    POST /api/remove    -> multipart upload, returns the PNG cutout
    GET  /api/health    -> liveness probe

In Cabanon, the same three under /public/ for people without an account, with
a quota for each (see quota.py).

The service is stateless: uploaded images are processed in memory and never
written to disk. The public quota keeps when pictures were made, not the
pictures.
"""

from __future__ import annotations

import asyncio
import gc
import io
import logging
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Optional

from fastapi import FastAPI, File, Form, Header, HTTPException, Request, UploadFile
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import JSONResponse, RedirectResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles

from ..core import (
    DEFAULT_BACKGROUND,
    DEFAULT_MODEL,
    ENABLED_MODELS,
    MAX_CONCURRENCY,
    SUPPORTED_BACKGROUNDS,
    BackgroundRemover,
    _env_int,
    _malloc_trim,
    remove_background,
)
from .quota import Usage, from_env

logger = logging.getLogger("bgremove.web")


def _configure_logging() -> None:
    """
    Ensure the ``bgremove`` logs are emitted and uvicorn logs are formatted
    """
    root = logging.getLogger()
    root.setLevel(logging.INFO)
    if not root.handlers:
        handler = logging.StreamHandler()
        handler.setFormatter(
            logging.Formatter("%(asctime)s %(levelname)-7s [%(name)s] %(message)s")
        )
        root.addHandler(handler)
        root.propagate = True


_configure_logging()

# Reject obviously-too-large uploads early (the model is the real cost, but this
# protects against accidental huge files). 25 MB is generous for photos. On a
# small host, lowering this shrinks the transient buffer every admitted request
# holds -- note it bounds *bytes*, not decoded pixels, which is what
# core.MAX_PIXELS is for.
MAX_UPLOAD_MB = _env_int("BGREMOVE_MAX_UPLOAD_MB", 25)
MAX_UPLOAD_BYTES = MAX_UPLOAD_MB * 1024 * 1024
ALLOWED_CONTENT_TYPES = {"image/jpeg", "image/png", "image/webp", "image/bmp"}

# How many requests may sit waiting for an inference slot before we start
# shedding load. Starlette spools multipart bodies over 1 MB to disk, so a
# queued request is cheap -- but each one that proceeds pulls its upload into
# RAM and then allocates several full-resolution buffers. An unbounded queue is
# just a slower way to run out of memory; past this depth callers get a 503 with
# Retry-After instead of the whole service being OOM-killed.
MAX_QUEUE = _env_int("BGREMOVE_MAX_QUEUE", 8)

# None unless this deployment has a public page.
QUOTA = from_env()

# Created lazily: on Python 3.9 these primitives bind to the event loop that is
# current at construction time, which at import time is not the loop uvicorn
# ends up running.
_gate: asyncio.Semaphore | None = None
_waiting_lock: asyncio.Lock | None = None
_waiting = 0


def _gates() -> tuple:
    global _gate, _waiting_lock
    if _gate is None:
        _gate = asyncio.Semaphore(MAX_CONCURRENCY)
        _waiting_lock = asyncio.Lock()
    return _gate, _waiting_lock


@asynccontextmanager
async def _admit(max_queue: Optional[int] = None):
    """Hold one of the MAX_CONCURRENCY inference slots, or 503 if the queue is full.

    Admission is decided in the event loop, before the upload is pulled into
    memory, so waiting requests cost a coroutine and a spooled temp file rather
    than an in-RAM buffer plus a worker thread. Peak RSS -- the thing that
    actually gets a machine OOM-killed -- is set by the number of simultaneous
    segmentations, not by the request rate.
    """
    global _waiting
    if max_queue is None:
        max_queue = MAX_QUEUE
    gate, lock = _gates()
    async with lock:
        if _waiting >= max_queue:
            logger.warning(
                "Shedding request: %d already queued for %d slot(s).",
                _waiting,
                MAX_CONCURRENCY,
            )
            raise HTTPException(
                status_code=503,
                detail="Server is busy processing other images. Please retry shortly.",
                headers={"Retry-After": "10"},
            )
        _waiting += 1
    try:
        async with gate:
            yield
    finally:
        async with lock:
            _waiting -= 1


_STATIC_DIR = Path(__file__).parent / "static"


def _warm_default_model() -> None:
    """Download (if needed) and load the default model session."""
    try:
        BackgroundRemover(DEFAULT_MODEL).warm_up()
        logger.info("Default model '%s' is ready.", DEFAULT_MODEL)
    except Exception:  # never let warm-up crash the server
        logger.exception("Failed to warm up default model '%s'.", DEFAULT_MODEL)


async def _reclaim() -> None:
    """Return the transient heap of the last big operation to the kernel.

    Deliberately awaited on the event-loop thread: glibc only fully trims the
    arena of the thread that calls it, so doing this from the worker that ran
    the model leaves most of the memory attached to the process. Measured on a
    freshly warmed server, moving this call to the loop took idle RSS from
    598 MB to 408 MB. It costs a few milliseconds against multi-second
    inference, so the latency is not worth optimising away.
    """
    gc.collect()
    _malloc_trim()


async def _warm_then_reclaim() -> None:
    await run_in_threadpool(_warm_default_model)
    await _reclaim()


@asynccontextmanager
async def lifespan(app: FastAPI):
    # anyio's default threadpool capacity is 40, i.e. up to 40 images could be
    # segmented at once -- each holding several full-resolution buffers. The
    # _admit() gate already bounds inference, so this is only a backstop against
    # a crowd of worker threads (each with its own malloc arena).
    #
    # Keep real headroom above MAX_CONCURRENCY: Starlette runs StaticFiles reads
    # in this same pool, so sizing it to the inference limit would make the UI
    # queue behind a segmentation. Idle threads cost virtual stack, not RSS.
    try:
        import anyio.to_thread

        anyio.to_thread.current_default_thread_limiter().total_tokens = (
            MAX_CONCURRENCY + 8
        )
    except Exception:  # never let a tuning detail stop the server booting
        logger.exception("Could not resize the worker threadpool; using the default.")

    # Warm the default model in the background so the first real request is fast,
    # without blocking startup (and without freezing the event loop).

    logger.info(
        "Startup: concurrency=%d, queue=%d, scheduling warm-up of model %r.",
        MAX_CONCURRENCY,
        MAX_QUEUE,
        DEFAULT_MODEL,
    )
    asyncio.create_task(_warm_then_reclaim())
    yield


app = FastAPI(
    title="bgremove",
    description="Background removal web UI",
    lifespan=lifespan,
)


@app.middleware("http")
async def no_cache(request, call_next):
    # This is a local dev tool whose static assets are edited in place. Browser
    # caching of a stale index.html/app.js can desync the frontend (e.g. new JS
    # against old HTML) and silently break uploads, so always revalidate.
    response = await call_next(request)
    response.headers["Cache-Control"] = "no-cache, no-store, must-revalidate"
    return response


def _quota_body(usage: Usage) -> dict:
    return {
        "hour_limit": usage.hour_limit,
        "hour_left": usage.hour_left,
        "week_limit": usage.week_limit,
        "week_left": usage.week_left,
        "retry_after": usage.retry_after,
    }


def _over_quota(usage: Usage) -> JSONResponse:
    return JSONResponse(
        {
            "detail": f"No pictures left for now: {usage.hour_limit} per hour and "
            f"{usage.week_limit} per week without an account.",
            "quota": _quota_body(usage),
        },
        status_code=429,
        headers={"Retry-After": str(usage.retry_after)},
    )


@app.middleware("http")
async def public_visitors(request: Request, call_next):
    """Everything under /public needs a visitor Cabanon named; and a visitor
    with nothing left is told so before their upload is read."""
    path = request.url.path
    if path == "/public" or path.startswith("/public/"):
        visitor = request.headers.get("x-cabanon-visitor")
        if QUOTA is None or not visitor:
            return JSONResponse({"detail": "Not Found"}, status_code=404)
        if path == "/public/api/remove":
            usage = QUOTA.usage(visitor)
            if usage.exhausted:
                return _over_quota(usage)
    return await call_next(request)


@app.get("/api/health")
async def health(x_cabanon_locale: Optional[str] = Header(None)) -> dict:
    # async so the probe is answered on the event loop: a sync def would be
    # dispatched to the worker threadpool and could queue behind inference,
    # making a busy-but-healthy server look dead to a health check.
    return {
        "status": "ok",
        "default_model": DEFAULT_MODEL,
        # The UI prunes its model dropdown from this, so a restricted
        # deployment never offers a model it would then reject.
        "models": list(ENABLED_MODELS),
        "max_concurrency": MAX_CONCURRENCY,
        "max_upload_mb": MAX_UPLOAD_MB,
        "queued": _waiting,
        # The person's language in Cabanon, when it runs as an app there.
        "locale": x_cabanon_locale,
    }


@app.get("/public/api/health")
async def public_health(
    x_cabanon_visitor: str = Header(...),
    x_cabanon_locale: Optional[str] = Header(None),
    x_cabanon_shell_origin: Optional[str] = Header(None),
) -> dict:
    return {
        **await health(x_cabanon_locale),
        "quota": _quota_body(QUOTA.usage(x_cabanon_visitor)),
        # Where to sign in, for no quota.
        "sign_in": x_cabanon_shell_origin
        and f"{x_cabanon_shell_origin}/apps/?appId=bgremove",
    }


@app.post("/public/api/remove")
async def public_remove(
    file: UploadFile = File(...),
    model: str = Form(DEFAULT_MODEL),
    alpha_matting: bool = Form(False),
    background: str = Form(DEFAULT_BACKGROUND),
    x_cabanon_visitor: str = Header(...),
):
    return await _remove(
        file, model, alpha_matting, background, visitor=x_cabanon_visitor
    )


@app.post("/api/remove")
async def remove_endpoint(
    file: UploadFile = File(...),
    model: str = Form(DEFAULT_MODEL),
    alpha_matting: bool = Form(False),
    background: str = Form(DEFAULT_BACKGROUND),
):
    """Remove the background from an uploaded image and return PNG bytes."""
    return await _remove(file, model, alpha_matting, background)


async def _remove(
    file: UploadFile,
    model: str,
    alpha_matting: bool,
    background: str,
    visitor: Optional[str] = None,
):
    """The work of both routes; a picture of ``visitor`` counts in their quota."""
    logger.info(
        "POST /api/remove received: filename=%r content_type=%r model=%r "
        "alpha_matting=%s background=%r",
        file.filename,
        file.content_type,
        model,
        alpha_matting,
        background,
    )
    if model not in ENABLED_MODELS:
        logger.warning("Rejecting request: model %r is not enabled.", model)
        raise HTTPException(
            status_code=400,
            detail=f"Model '{model}' is not available. "
            f"Enabled: {', '.join(ENABLED_MODELS)}.",
        )
    if background not in SUPPORTED_BACKGROUNDS:
        logger.warning("Rejecting request: unknown background %r.", background)
        raise HTTPException(
            status_code=400, detail=f"Unknown background '{background}'."
        )
    if file.content_type not in ALLOWED_CONTENT_TYPES:
        logger.warning("Rejecting request: unsupported type %r.", file.content_type)
        raise HTTPException(
            status_code=415,
            detail=f"Unsupported type '{file.content_type}'. "
            f"Allowed: {', '.join(sorted(ALLOWED_CONTENT_TYPES))}.",
        )

    # Everything from here on holds the upload in memory, so take an inference
    # slot first and let surplus callers queue (or be shed) while their body is
    # still spooled on disk.
    # Visitors fill half the queue at most, leaving room for people signed in.
    async with _admit(max(1, MAX_QUEUE // 2) if visitor else None):
        logger.info("Reading upload body ...")
        data = await file.read()
        logger.info("Read %d bytes from upload.", len(data))
        if not data:
            logger.warning("Rejecting request: empty upload.")
            raise HTTPException(status_code=400, detail="Empty upload.")
        if len(data) > MAX_UPLOAD_BYTES:
            logger.warning("Rejecting request: %d bytes exceeds limit.", len(data))
            raise HTTPException(
                status_code=413,
                detail=f"Image too large (max {MAX_UPLOAD_MB} MB).",
            )

        # Counted once it is a picture to work on. The check in
        # public_visitors came before the queue: this one decides.
        if visitor:
            usage = QUOTA.take(visitor)
            if usage.exhausted:
                return _over_quota(usage)

        # The model download + inference is blocking and CPU-bound. Run it in a
        # threadpool so a slow first-time model download never freezes the event
        # loop (which would wedge the UI and every other request).
        logger.info("Dispatching to model worker thread ...")
        try:
            result = await run_in_threadpool(
                remove_background,
                data,
                model=model,
                alpha_matting=alpha_matting,
                background=background,
            )
        except HTTPException:
            raise
        except Exception as exc:  # surface a clean error to the client
            logger.exception("Processing failed for model %r.", model)
            raise HTTPException(
                status_code=422, detail=f"Could not process image: {exc}"
            )
        finally:
            del data

    # Slot released: give the image buffers back to the kernel before the next
    # request claims it, so RSS tracks the current working set instead of the
    # high-water mark of the busiest moment the server has ever seen.
    await _reclaim()

    logger.info("Returning %d-byte PNG to client.", len(result))
    return StreamingResponse(
        io.BytesIO(result),
        media_type="image/png",
        headers={"Content-Disposition": 'inline; filename="cutout.png"'},
    )


@app.get("/public")
async def public_page() -> RedirectResponse:
    # Relative: this server does not know the address people reach it at.
    return RedirectResponse("/public/")


app.mount(
    "/public", StaticFiles(directory=str(_STATIC_DIR), html=True), name="public"
)
# Mount the SPA at the root. html=True makes "/" serve index.html.
app.mount("/", StaticFiles(directory=str(_STATIC_DIR), html=True), name="static")


def main() -> None:
    """Console-script entry point: run the server with uvicorn.

    Host and port are read from ``BGREMOVE_HOST`` / ``BGREMOVE_PORT`` (defaulting
    to 127.0.0.1:8000) so the same entry point works for local dev and for the
    NixOS systemd service.
    """
    import os

    import uvicorn

    host = os.environ.get("BGREMOVE_HOST", "127.0.0.1")
    port = int(os.environ.get("BGREMOVE_PORT", "8000"))
    uvicorn.run(app, host=host, port=port, log_config=None)


if __name__ == "__main__":
    main()
