"""Tests for the FastAPI web app."""

import io

import pytest
from PIL import Image
from fastapi.testclient import TestClient

pytest.importorskip("rembg")

from bgremove.web.app import app

client = TestClient(app)


def test_health():
    resp = client.get("/api/health")
    assert resp.status_code == 200
    assert resp.json()["status"] == "ok"


def test_health_tells_the_cabanon_language():
    resp = client.get("/api/health", headers={"x-cabanon-locale": "fr"})
    assert resp.json()["locale"] == "fr"
    assert client.get("/api/health").json()["locale"] is None


def test_index_served():
    resp = client.get("/")
    assert resp.status_code == 200
    assert "bgremove" in resp.text


def test_remove_returns_png(sample_image_bytes):
    resp = client.post(
        "/api/remove",
        files={"file": ("sample.png", sample_image_bytes, "image/png")},
    )
    assert resp.status_code == 200
    assert resp.headers["content-type"] == "image/png"
    assert resp.content[:8] == b"\x89PNG\r\n\x1a\n"  # PNG magic number


def test_rejects_unknown_model(sample_image_bytes):
    resp = client.post(
        "/api/remove",
        files={"file": ("sample.png", sample_image_bytes, "image/png")},
        data={"model": "does-not-exist"},
    )
    assert resp.status_code == 400


def test_rejects_non_image():
    resp = client.post(
        "/api/remove",
        files={"file": ("notes.txt", b"hello", "text/plain")},
    )
    assert resp.status_code == 415


def test_health_reports_capacity():
    """The probe exposes the limits, so a busy server is diagnosable remotely."""
    body = client.get("/api/health").json()
    assert body["max_concurrency"] >= 1
    assert body["queued"] == 0


def test_sheds_load_instead_of_queueing_forever(sample_image_bytes, monkeypatch):
    """Past MAX_QUEUE waiters the service answers 503 rather than piling up.

    Every admitted request holds its upload in RAM plus several full-resolution
    buffers. Queueing without bound is just a slower path to an OOM kill, so
    surplus callers are turned away with a Retry-After they can act on.
    """
    import threading
    import time

    import rembg

    from bgremove.web import app as webapp

    def slow_stub(image_bytes, **kwargs):
        time.sleep(0.5)
        buf = io.BytesIO()
        Image.new("RGBA", (16, 16)).save(buf, format="PNG")
        return buf.getvalue()

    monkeypatch.setattr(rembg, "remove", slow_stub)
    monkeypatch.setattr(webapp, "MAX_QUEUE", 2)
    # Skip the real model download; this test is about admission, not rembg.
    monkeypatch.setattr(webapp, "_warm_default_model", lambda: None)
    # The admission gate is an asyncio primitive, so every request has to run on
    # one event loop. A bare TestClient spins up a fresh loop per request, which
    # would bind the semaphore to one loop and then await it on another.
    monkeypatch.setattr(webapp, "_gate", None)
    monkeypatch.setattr(webapp, "_waiting_lock", None)

    codes = []
    codes_lock = threading.Lock()

    with TestClient(webapp.app) as shared_client:

        def hit():
            resp = shared_client.post(
                "/api/remove",
                files={"file": ("sample.png", sample_image_bytes, "image/png")},
            )
            with codes_lock:
                codes.append(resp.status_code)

        threads = [threading.Thread(target=hit) for _ in range(8)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()

    assert 503 in codes, f"expected some requests to be shed, got {codes}"
    assert 200 in codes, f"expected some requests to succeed, got {codes}"
    assert set(codes) <= {200, 503}, f"unexpected status codes: {codes}"
