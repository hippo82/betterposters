"""Tests for app.btttr: conditional GET, failure mapping and per-run cache."""

import pytest
import requests

from app import btttr, config

from tests.support import FakeResponse, FakeSession


@pytest.fixture
def fake(monkeypatch):
    session = FakeSession([])
    monkeypatch.setattr(btttr, "_session", lambda: session)
    return session


def test_304_returns_unchanged(fake):
    fake.queue(FakeResponse(304))

    assert btttr.fetch_poster("tt1", '"abc"') == ("unchanged", None, '"abc"')
    assert fake.calls[0]["headers"] == {"If-None-Match": '"abc"'}


def test_200_returns_changed_with_bytes_and_etag(fake):
    fake.queue(FakeResponse(200, content=b"jpg", headers={"ETag": '"new"'}))

    assert btttr.fetch_poster("tt1") == ("changed", b"jpg", '"new"')
    assert fake.calls[0]["headers"] == {}


@pytest.mark.parametrize("status", [404, 500])
def test_404_and_500_return_error(fake, status):
    fake.queue(FakeResponse(status))

    assert btttr.fetch_poster("tt1") == ("error", None, None)
    assert fake.calls


def test_network_exception_returns_error_without_raising(monkeypatch):
    session = FakeSession([])

    def explode(url, **kwargs):
        raise requests.exceptions.ConnectionError("connection refused")

    monkeypatch.setattr(session, "get", explode)
    monkeypatch.setattr(btttr, "_session", lambda: session)

    assert btttr.fetch_poster("tt1") == ("error", None, None)


def test_url_uses_poster_lang(fake, monkeypatch):
    monkeypatch.setattr(config, "POSTER_LANG", "pl")
    fake.queue(FakeResponse(200, content=b"jpg"))

    btttr.fetch_poster("tt1")

    assert (
        fake.calls[0]["url"]
        == "https://btttr.cc/poster/imdb/poster-default/tt1.jpg?lang=pl"
    )


def test_result_is_cached_per_key(fake):
    fake.queue(FakeResponse(304))

    assert btttr.fetch_poster("tt1", '"a"') == ("unchanged", None, '"a"')
    assert btttr.fetch_poster("tt1", '"a"') == ("unchanged", None, '"a"')
    assert len(fake.calls) == 1

    # a different etag is a different cache key: it must issue its own request
    fake.queue(FakeResponse(304))
    assert btttr.fetch_poster("tt1", '"b"') == ("unchanged", None, '"b"')
    assert len(fake.calls) == 2


def test_clear_cache_forces_refetch(fake):
    fake.queue(FakeResponse(304), FakeResponse(304))

    btttr.fetch_poster("tt1", '"a"')
    btttr.clear_cache()
    btttr.fetch_poster("tt1", '"a"')

    assert len(fake.calls) == 2


def test_error_is_cached_too(fake):
    fake.queue(FakeResponse(404))

    assert btttr.fetch_poster("tt1") == ("error", None, None)
    assert btttr.fetch_poster("tt1") == ("error", None, None)
    assert len(fake.calls) == 1
