"""Tests for the core engine.

These exercise the real rembg model, so the first run downloads it (~170 MB) and
they are comparatively slow. They are skipped automatically if rembg/onnxruntime
is not installed.
"""

import io

import pytest
from PIL import Image

rembg = pytest.importorskip("rembg")

from bgremove import remove_background


def test_returns_rgba_png_with_alpha(sample_image_bytes):
    out = remove_background(sample_image_bytes)

    img = Image.open(io.BytesIO(out))
    assert img.format == "PNG"
    assert img.mode == "RGBA"

    # The cutout must actually carry transparency: some pixels fully transparent
    # (removed background) and some fully opaque (kept subject).
    alpha = img.getchannel("A")
    extrema = alpha.getextrema()  # (min, max)
    assert extrema[0] == 0, "expected some fully transparent background pixels"
    assert extrema[1] > 0, "expected some opaque subject pixels"


@pytest.mark.parametrize(
    "background, corner",
    [("white", (255, 255, 255)), ("black", (0, 0, 0))],
)
def test_solid_background_is_opaque_rgb(sample_image_bytes, background, corner):
    out = remove_background(sample_image_bytes, background=background)

    img = Image.open(io.BytesIO(out))
    assert img.format == "PNG"
    assert img.mode == "RGB", "solid background should drop the alpha channel"
    # The removed-background area (a corner) must be filled with the chosen color.
    assert img.getpixel((0, 0)) == corner


def test_large_images_are_downscaled_before_processing(monkeypatch):
    """Images above MAX_PIXELS are shrunk, so memory tracks pixels not filesize.

    The byte-based upload limit does not bound memory: a small JPEG can decode
    to 100+ megapixels, and each full-resolution RGBA copy of that is hundreds
    of MB. _cap_pixels is what keeps a single upload from OOM-ing the service.
    """
    from bgremove import core

    monkeypatch.setattr(core, "MAX_PIXELS", 1_000_000)

    buf = io.BytesIO()
    Image.new("RGB", (3000, 2000)).save(buf, format="PNG")  # 6 MP, 6x the cap

    capped = Image.open(io.BytesIO(core._cap_pixels(buf.getvalue(), core.MAX_PIXELS)))
    width, height = capped.size
    assert width * height <= 1_000_000
    # Aspect ratio is preserved, so the subject is not distorted.
    assert abs((width / height) - 1.5) < 0.01


def test_small_images_pass_through_untouched():
    """The in-budget path must not re-encode: same object, no quality loss."""
    from bgremove import core

    buf = io.BytesIO()
    Image.new("RGB", (640, 480)).save(buf, format="PNG")
    original = buf.getvalue()

    assert core._cap_pixels(original, core.MAX_PIXELS) is original


def test_inference_is_serialised(sample_image_bytes, monkeypatch):
    """At most MAX_CONCURRENCY segmentations may overlap.

    Peak memory scales with the number of *simultaneous* segmentations, not with
    the request rate, so an unbounded threadpool is what turns a handful of
    users into an OOM kill. rembg.remove is stubbed out here: the point is the
    semaphore around it, not the model.
    """
    import threading
    import time

    import rembg

    from bgremove import core

    counter_lock = threading.Lock()
    in_flight = 0
    peak = 0

    def slow_stub(image_bytes, **kwargs):
        nonlocal in_flight, peak
        with counter_lock:
            in_flight += 1
            peak = max(peak, in_flight)
        time.sleep(0.2)  # long enough for the other threads to pile up
        with counter_lock:
            in_flight -= 1
        buf = io.BytesIO()
        Image.new("RGBA", (16, 16)).save(buf, format="PNG")
        return buf.getvalue()

    # core does `from rembg import remove` at call time, so patching the
    # attribute on the module is enough.
    monkeypatch.setattr(rembg, "remove", slow_stub)

    threads = [
        threading.Thread(target=core.remove_background, args=(sample_image_bytes,))
        for _ in range(8)
    ]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert peak <= core.MAX_CONCURRENCY, (
        f"{peak} segmentations ran at once, limit is {core.MAX_CONCURRENCY}"
    )
    assert peak >= 1, "the stub never ran"


def test_alpha_matting_has_its_own_size_limit(sample_image_bytes, monkeypatch):
    """Matting needs far more memory per pixel, so its pictures are smaller."""
    import io

    import rembg
    from PIL import Image

    from bgremove import core

    seen = []

    def record_size(image_bytes, **kwargs):
        seen.append(Image.open(io.BytesIO(image_bytes)).size)
        return image_bytes

    monkeypatch.setattr(rembg, "remove", record_size)
    monkeypatch.setattr(core, "_session", lambda model: None)
    monkeypatch.setattr(core, "MATTING_MAX_PIXELS", 48 * 48)

    core.remove_background(sample_image_bytes)
    core.remove_background(sample_image_bytes, alpha_matting=True)
    assert seen == [(96, 96), (48, 48)]
