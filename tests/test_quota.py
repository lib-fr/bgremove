"""Tests for the page anyone may use in Cabanon, and its quota."""

import io

import pytest
from fastapi.testclient import TestClient

pytest.importorskip("rembg")

from bgremove.web import app as webapp
from bgremove.web.quota import HOUR, WEEK, Quota

ANNA = {"x-cabanon-visitor": "a" * 32}
BOB = {"x-cabanon-visitor": "b" * 32}


def take(quota, count, now):
    for _ in range(count):
        assert not quota.take("anna", now).exhausted


def test_an_hour_then_a_week(tmp_path):
    quota = Quota(str(tmp_path / "q.db"), per_hour=50, per_week=200)
    take(quota, 50, 1000.0)
    over = quota.take("anna", 1010.0)
    assert over.exhausted and over.hour_left == 0 and over.week_left == 150
    assert HOUR - 11 <= over.retry_after <= HOUR - 9
    assert not quota.usage("bob", 1010.0).exhausted

    for hour in (1, 2, 3):
        take(quota, 50, 1001.0 + hour * HOUR)
    later = quota.take("anna", 1000.0 + 10 * HOUR)
    assert later.exhausted and later.hour_left == 50 and later.week_left == 0
    # The first 50 come back a week after they were made.
    assert abs(later.retry_after - (WEEK - 10 * HOUR)) <= 1
    take(quota, 50, 1001.0 + WEEK)
    assert quota.take("anna", 1001.0 + WEEK).exhausted


def test_counts_outlast_a_restart(tmp_path):
    path = str(tmp_path / "q.db")
    take(Quota(path, 2, 10), 2, 1000.0)
    assert Quota(path, 2, 10).usage("anna", 1001.0).exhausted


def test_zero_closes_it(tmp_path):
    assert Quota(str(tmp_path / "q.db"), 0, 200).take("anna").exhausted


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setattr(webapp, "QUOTA", Quota(str(tmp_path / "q.db"), 2, 10))
    monkeypatch.setattr(webapp, "_warm_default_model", lambda: None)
    monkeypatch.setattr(webapp, "remove_background", lambda data, **_: b"png")
    monkeypatch.setattr(webapp, "_gate", None)
    monkeypatch.setattr(webapp, "_waiting_lock", None)
    with TestClient(webapp.app) as shared:
        yield shared


def remove(client, path, headers, content_type="image/png"):
    return client.post(
        path,
        files={"file": ("a.png", io.BytesIO(b"picture"), content_type)},
        headers=headers,
    )


def test_each_visitor_has_a_quota_and_people_signed_in_none(client):
    path = "/public/api/remove"
    # A file refused as no picture does not count.
    assert remove(client, path, ANNA, "text/plain").status_code == 415
    assert [remove(client, path, ANNA).status_code for _ in range(3)] == [200, 200, 429]
    refused = remove(client, path, ANNA)
    assert int(refused.headers["retry-after"]) > 3500
    assert refused.json()["quota"]["hour_left"] == 0
    assert remove(client, path, BOB).status_code == 200
    assert [remove(client, "/api/remove", {}).status_code for _ in range(4)] == [200] * 4


def test_the_public_page(client):
    assert "bgremove" in client.get("/public/", headers=ANNA).text
    assert client.get("/public/app.js", headers=ANNA).status_code == 200
    moved = client.get("/public", headers=ANNA, follow_redirects=False)
    assert moved.headers["location"] == "/public/"
    headers = {**ANNA, "x-cabanon-shell-origin": "https://cabanon.example"}
    body = client.get("/public/api/health", headers=headers).json()
    assert body["quota"]["hour_left"] == 2
    assert body["sign_in"] == "https://cabanon.example/apps/?appId=bgremove"
    assert "quota" not in client.get("/api/health").json()


def test_no_public_page_outside_cabanon(client, monkeypatch):
    assert client.get("/public/").status_code == 404
    monkeypatch.setattr(webapp, "QUOTA", None)
    assert client.get("/public/", headers=ANNA).status_code == 404
    assert remove(client, "/public/api/remove", ANNA).status_code == 404
