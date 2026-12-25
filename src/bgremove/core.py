"""Core background-removal engine.

This module is the single place that talks to ``rembg``. Both the CLI
(:mod:`bgremove.cli`) and the web app (:mod:`bgremove.web.app`) call into here so
the segmentation logic can never drift between the two frontends.

Output is always PNG with an alpha channel (RGBA): the background pixels are made
transparent, which requires an alpha-capable container format.
"""

from __future__ import annotations

import ctypes
import gc
import glob
import logging
import os
import sys
import tempfile
import threading
import time

# pymatting (used for alpha matting) JIT-compiles with numba and tries to write a
# compilation cache next to its source files. When bgremove is installed in a
# read-only location (the Nix store) or run under a hardened read-only
# filesystem, that fails with "cannot cache function ... no locator available
# for file .../pymatting/.../kdtree.py". Point numba's cache at a writable temp
# dir unless the deployment set NUMBA_CACHE_DIR itself. Must happen before numba
# is imported (i.e. before the first alpha-matting run).
os.environ.setdefault(
    "NUMBA_CACHE_DIR", os.path.join(tempfile.gettempdir(), "bgremove-numba")
)

logger = logging.getLogger("bgremove.core")


def _env_int(name: str, default: int, minimum: int = 1) -> int:
    """Read a positive int from the environment, falling back on bad values."""
    try:
        return max(minimum, int(os.environ[name]))
    except (KeyError, ValueError):
        return default


# How many images may be segmented at the same time, process-wide.
#
# Inference is CPU-bound and allocates several full-resolution buffers per image
# (the mask is upscaled to the source size, then composited), so running many at
# once multiplies peak RSS without improving throughput. The web app dispatches
# to a threadpool whose default capacity is 40 -- left unbounded, a handful of
# simultaneous users is enough to OOM the machine. Serialise by default.
MAX_CONCURRENCY = _env_int("BGREMOVE_MAX_CONCURRENCY", 1)
_inference_slots = threading.BoundedSemaphore(MAX_CONCURRENCY)

# Upper bound on the pixels we will segment. The upload limit is expressed in
# bytes, but memory cost scales with *decoded* pixels: a 25 MB JPEG can hold
# 100+ megapixels, i.e. ~400 MB per RGBA copy. Anything larger than this is
# downscaled before processing (the subject stays identical -- the model itself
# only ever sees a 320x320 resize). Measured: a 12 MP image peaks around 1.2 GB
# RSS and a 24 MP one around 1.7 GB, so 16 MP keeps the peak bounded while still
# covering phone photos (typically 12 MP) at full resolution.
MAX_PIXELS = _env_int("BGREMOVE_MAX_PIXELS", 16_000_000, minimum=1_000_000)

# The same bound with alpha matting, which solves a linear system over every
# pixel and needs far more memory. Measured on the whole process: 2.4 GB at
# 3 MP, 3.4 GB at 6 MP, more than 6 GB at 12 MP. Never above MAX_PIXELS; lower
# it wherever memory is limited, or one matted phone photo kills the server.
MATTING_MAX_PIXELS = min(
    MAX_PIXELS,
    _env_int("BGREMOVE_MATTING_MAX_PIXELS", MAX_PIXELS, minimum=1_000_000),
)

_native_libs_ready = False


def _ensure_native_libs() -> None:
    """Make the pip wheels' native dependencies loadable before importing them.

    On NixOS, the binary wheels we depend on (numpy, onnxruntime via ``rembg``)
    dynamically link against ``libstdc++``/``libgomp``/``libgcc_s``, which are not
    on the default loader path. If the process was not started inside the Nix
    shell (which sets ``LD_LIBRARY_PATH``), importing them fails with
    "Importing the numpy C-extensions failed" / "libstdc++.so.6: cannot open
    shared object file" — and the model never even downloads.

    This best-effort shim finds a gcc lib in ``/nix/store`` and preloads the
    libraries with ``RTLD_GLOBAL`` so the subsequent wheel imports resolve their
    symbols. It is a no-op on non-NixOS systems and when the libs are already
    available (e.g. inside the Nix shell). The loader path itself can't be
    changed after startup, but preloading achieves the same effect.
    """
    global _native_libs_ready
    if _native_libs_ready or sys.platform != "linux":
        return

    # If libstdc++ already loads, the environment is fine — nothing to do.
    try:
        ctypes.CDLL("libstdc++.so.6", mode=ctypes.RTLD_GLOBAL)
        _native_libs_ready = True
        return
    except OSError:
        pass

    needed = ("libstdc++.so.6", "libgcc_s.so.1", "libgomp.so.1")
    for libdir in sorted(glob.glob("/nix/store/*-gcc-*-lib/lib"), reverse=True):
        if not os.path.exists(os.path.join(libdir, "libstdc++.so.6")):
            continue
        for lib in needed:
            path = os.path.join(libdir, lib)
            if os.path.exists(path):
                try:
                    ctypes.CDLL(path, mode=ctypes.RTLD_GLOBAL)
                except OSError:
                    pass
        _native_libs_ready = True
        return


# The default model is a good general-purpose choice. Alternatives:
#   - "u2netp"             : lighter/faster, slightly lower quality
#   - "isnet-general-use"  : sharper edges on many subjects
#   - "u2net_human_seg"    : tuned for people
#   - "silueta"            : small download, decent quality
_FALLBACK_MODEL = "u2net"

SUPPORTED_MODELS = (
    "u2net",
    "u2netp",
    "u2net_human_seg",
    "isnet-general-use",
    "silueta",
)


def _env_models(name: str, default: tuple) -> tuple:
    """Read a comma-separated allowlist of model names from the environment."""
    raw = os.environ.get(name, "").strip()
    if not raw:
        return default
    chosen = tuple(m.strip() for m in raw.split(",") if m.strip() in default)
    if not chosen:
        logger.warning(
            "%s=%r names no known model; falling back to all of %s.",
            name,
            raw,
            ", ".join(default),
        )
        return default
    return chosen


# Models this deployment will actually serve. Only one session is resident at a
# time, so the *heaviest* reachable model sets the memory floor: leaving all of
# them enabled on a small host means any visitor can swap a 4.5 MB u2netp for a
# 178 MB isnet and blow the budget the rest of the configuration assumes.
# Narrowing this list is what makes a memory ceiling enforceable.
ENABLED_MODELS = _env_models("BGREMOVE_MODELS", SUPPORTED_MODELS)

# Keep the default reachable: pinning BGREMOVE_MODELS without also pinning the
# default would otherwise leave the server warming a model it then refuses.
DEFAULT_MODEL = os.environ.get("BGREMOVE_DEFAULT_MODEL", _FALLBACK_MODEL)
if DEFAULT_MODEL not in ENABLED_MODELS:
    if DEFAULT_MODEL != _FALLBACK_MODEL:
        logger.warning(
            "BGREMOVE_DEFAULT_MODEL=%r is not in the enabled set; using %r.",
            DEFAULT_MODEL,
            ENABLED_MODELS[0],
        )
    DEFAULT_MODEL = ENABLED_MODELS[0]

# Background fill options. "transparent" keeps the alpha channel (RGBA output);
# the others composite the cutout onto a solid color (opaque RGB output).
DEFAULT_BACKGROUND = "transparent"
SUPPORTED_BACKGROUNDS = ("transparent", "white", "black")
_BACKGROUND_RGB = {"white": (255, 255, 255), "black": (0, 0, 0)}


# Only one model session is kept alive at a time. Each onnxruntime session holds
# its own memory arena (GPU device memory under the CUDA provider), so caching
# several would accumulate allocations across model switches and exhaust the GPU
# ("Failed to allocate memory ..."). When a different model is requested we drop
# the previous session and gc.collect() so its arena is freed before loading the
# next one. Guarded by a lock because the web app runs inference in a threadpool.
_session_lock = threading.Lock()
_current_model: str | None = None
_current_session = None


def _session(model: str):
    """Return the session for ``model``, releasing any previously loaded model.

    Building a session loads an ONNX model (downloading it on first use ever,
    cached under ``~/.u2net/``). Switching models frees the prior session first.
    """
    global _current_model, _current_session

    # Imported lazily so that importing :mod:`bgremove` (e.g. for ``--help`` or
    # version checks) does not pay the cost of pulling in onnxruntime.
    _ensure_native_libs()

    with _session_lock:
        if model == _current_model and _current_session is not None:
            return _current_session

        if _current_session is not None:
            logger.info(
                "Releasing session for model %r to free its memory before loading %r.",
                _current_model,
                model,
            )
            _current_session = None
            _current_model = None
            gc.collect()  # trigger the onnxruntime session destructor / arena free

        logger.info("Importing rembg / onnxruntime for model %r ...", model)
        from rembg import new_session

        model_home = os.environ.get("U2NET_HOME", os.path.expanduser("~/.u2net"))
        model_path = os.path.join(model_home, f"{model}.onnx")
        if os.path.exists(model_path):
            logger.info(
                "Model %r already cached at %s; loading session.", model, model_path
            )
        else:
            logger.info(
                "Model %r NOT cached — rembg will download it to %s (this can take a "
                "while for ~170 MB models).",
                model,
                model_path,
            )

        started = time.monotonic()
        session = new_session(model)
        logger.info(
            "Model %r session ready in %.1fs.", model, time.monotonic() - started
        )
        _current_model = model
        _current_session = session
        return session


def _malloc_trim() -> None:
    """Ask glibc to return free heap pages to the OS.

    onnxruntime's arena allocator and glibc's malloc both grow to the peak
    working set and keep it: without this, RSS after a burst of large uploads
    stays at the high-water mark forever, which reads as "the process is using a
    third of the machine while idle". Best-effort -- a no-op off glibc.
    """
    if sys.platform != "linux":
        return
    try:
        ctypes.CDLL("libc.so.6").malloc_trim(0)
    except (OSError, AttributeError):
        pass


def _cap_pixels(image_bytes: bytes, max_pixels: int) -> bytes:
    """Downscale ``image_bytes`` if it decodes to more than ``max_pixels``.

    Reads only the header to get the dimensions, so the common (in-budget) case
    pays nothing and the original bytes are passed through untouched.
    """
    import io

    from PIL import Image

    try:
        with Image.open(io.BytesIO(image_bytes)) as probe:
            width, height = probe.size
    except Exception:  # let rembg/Pillow report the real decoding error
        return image_bytes

    pixels = width * height
    if pixels <= max_pixels:
        return image_bytes

    scale = (max_pixels / pixels) ** 0.5
    target = (max(1, int(width * scale)), max(1, int(height * scale)))
    logger.warning(
        "Input is %dx%d (%.1f MP), above the %.1f MP budget — downscaling to %dx%d.",
        width,
        height,
        pixels / 1e6,
        max_pixels / 1e6,
        target[0],
        target[1],
    )
    with Image.open(io.BytesIO(image_bytes)) as img:
        img.draft("RGB", target)  # let JPEG decode at reduced scale, cheaply
        resized = img.convert("RGB").resize(target, Image.Resampling.LANCZOS)
    buf = io.BytesIO()
    resized.save(buf, format="PNG")
    resized.close()
    return buf.getvalue()


def _composite_onto(png_bytes: bytes, color: tuple) -> bytes:
    """Composite an RGBA PNG over a solid ``color`` and return opaque PNG bytes."""
    import io

    from PIL import Image

    fg = Image.open(io.BytesIO(png_bytes)).convert("RGBA")
    bg = Image.new("RGBA", fg.size, color + (255,))
    out = Image.alpha_composite(bg, fg).convert("RGB")
    buf = io.BytesIO()
    out.save(buf, format="PNG")
    return buf.getvalue()


def remove_background(
    image_bytes: bytes,
    *,
    model: str = DEFAULT_MODEL,
    alpha_matting: bool = False,
    background: str = DEFAULT_BACKGROUND,
) -> bytes:
    """Remove the background from an image.

    Args:
        image_bytes: The raw bytes of the source image (JPEG, PNG, WebP, ...).
        model: Which segmentation model to use. See :data:`SUPPORTED_MODELS`.
        alpha_matting: Refine edges (helps with hair/fur) at the cost of speed.
        background: ``"transparent"`` (default) keeps an alpha channel; ``"white"``
            or ``"black"`` composite the subject onto that solid color.

    Returns:
        PNG bytes — RGBA when ``background="transparent"``, otherwise opaque RGB.
    """
    _ensure_native_libs()
    logger.info(
        "remove_background: model=%r, input=%d bytes, alpha_matting=%s, background=%r",
        model,
        len(image_bytes),
        alpha_matting,
        background,
    )
    from rembg import remove

    session = _session(model)

    # Only MAX_CONCURRENCY images are in flight at once; the rest wait here.
    # Peak memory is what gets a machine OOM-killed, and it is proportional to
    # the number of simultaneous segmentations, not to the request rate.
    #
    # The downscale is inside the gate too: decoding an oversized image is
    # itself a large allocation, so doing it before taking a slot would let any
    # number of them run at once and defeat the limit.
    waiting = time.monotonic()
    with _inference_slots:
        queued_for = time.monotonic() - waiting
        if queued_for > 0.1:
            logger.info("Waited %.1fs for an inference slot.", queued_for)
        logger.info("Running inference with model %r ...", model)
        started = time.monotonic()
        try:
            image_bytes = _cap_pixels(
                image_bytes, MATTING_MAX_PIXELS if alpha_matting else MAX_PIXELS
            )
            result = remove(image_bytes, session=session, alpha_matting=alpha_matting)

            color = _BACKGROUND_RGB.get(background)
            if color is not None:
                result = _composite_onto(result, color)
        finally:
            # Drop the per-image buffers before the next request claims the slot,
            # and hand the pages back to the kernel instead of hoarding them.
            gc.collect()
            _malloc_trim()

    logger.info(
        "remove_background: produced %d bytes in %.1fs.",
        len(result),
        time.monotonic() - started,
    )
    return result


class BackgroundRemover:
    """Convenience wrapper that pins a model choice across many calls."""

    def __init__(self, model: str = DEFAULT_MODEL):
        self.model = model

    def process(
        self,
        image_bytes: bytes,
        *,
        alpha_matting: bool = False,
        background: str = DEFAULT_BACKGROUND,
    ) -> bytes:
        """Remove the background using this instance's configured model."""
        return remove_background(
            image_bytes,
            model=self.model,
            alpha_matting=alpha_matting,
            background=background,
        )

    def warm_up(self) -> None:
        """Eagerly build the model session (download + load) ahead of time."""
        _session(self.model)
        # Loading a ~170 MB ONNX model churns through a lot of transient heap,
        # and a warmed process then sits on it indefinitely. Reclaiming it here
        # takes idle RSS from ~582 MB down to ~384 MB (measured, u2net).
        #
        # Caveat: glibc only fully trims the *calling* thread's arena, so this
        # reclaims properly on the main thread (the CLI) but barely moves the
        # needle when warm-up runs on a worker thread. The web app therefore
        # repeats the trim from its event loop -- see web.app.lifespan.
        gc.collect()
        _malloc_trim()
