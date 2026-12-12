"""Tests for app.btttr: conditional GET, failure mapping and per-run cache."""

import logging
import types
from dataclasses import replace

import pytest
import requests

from app import btttr, settings
from app.posters import PosterOptions

from tests.support import FakeResponse, FakeSession


@pytest.fixture
def fake(monkeypatch):
    session = FakeSession([])
    monkeypatch.setattr(btttr, "_session", lambda: session)
    return session


@pytest.fixture
def sleep_calls(monkeypatch):
    """Record the pauses between retries instead of sleeping through them.

    The module's own ``time`` is replaced (as conftest does for jellyfin), not
    the stdlib one, so no other caller of ``time.sleep`` is affected.
    """
    calls = []
    monkeypatch.setattr(btttr, "time", types.SimpleNamespace(sleep=calls.append))
    return calls


def test_304_returns_unchanged(fake):
    fake.queue(FakeResponse(304))

    assert btttr.fetch_poster("tt1", '"abc"') == ("unchanged", None, '"abc"')
    assert fake.calls[0]["headers"] == {"If-None-Match": '"abc"'}


def test_200_returns_changed_with_bytes_and_etag(fake):
    fake.queue(FakeResponse(200, content=b"jpg", headers={"ETag": '"new"'}))

    assert btttr.fetch_poster("tt1") == ("changed", b"jpg", '"new"')
    assert fake.calls[0]["headers"] == {}
    # The timeout allows an on-demand render; the transport must be asked with it.
    assert fake.calls[0]["timeout"] == btttr.REQUEST_TIMEOUT == 15


def test_404_returns_missing_and_is_logged_as_expected(fake, caplog):
    """No generated poster at the source is a fact, not a fault."""
    fake.queue(FakeResponse(404))

    with caplog.at_level(logging.WARNING, logger="app.btttr"):
        assert btttr.fetch_poster("tt1") == ("missing", None, None)

    assert fake.calls
    assert [r.levelno for r in caplog.records] == [logging.WARNING]
    assert "no poster" in caplog.text


@pytest.mark.parametrize("status", [400, 500, 503])
def test_other_http_errors_return_error(fake, status):
    fake.queue(FakeResponse(status))

    assert btttr.fetch_poster("tt1") == ("error", None, None)
    assert fake.calls


@pytest.mark.parametrize(
    "exception",
    [
        requests.exceptions.Timeout,
        requests.exceptions.ConnectionError,
        requests.exceptions.ChunkedEncodingError,
    ],
    ids=["timeout", "connection-reset", "body-dropped"],
)
def test_a_transport_failure_is_retried_once(fake, sleep_calls, exception):
    """A timeout, a reset or a truncated body is a blip: ask once more."""
    fake.queue(exception("upstream is slow"), FakeResponse(200, content=b"jpg"))

    assert btttr.fetch_poster("tt1") == ("changed", b"jpg", None)
    assert len(fake.calls) == 2
    assert sleep_calls == [btttr.RETRY_PAUSE]
    assert [call["timeout"] for call in fake.calls] == [15, 15]


def test_a_second_transport_failure_is_an_error(fake, sleep_calls):
    fake.queue(
        requests.exceptions.Timeout("slow"),
        requests.exceptions.Timeout("still slow"),
    )

    assert btttr.fetch_poster("tt1") == ("error", None, None)
    assert len(fake.calls) == 2
    assert len(sleep_calls) == 1


def test_a_404_is_never_retried(fake, sleep_calls):
    fake.queue(FakeResponse(404))

    assert btttr.fetch_poster("tt1") == ("missing", None, None)
    assert len(fake.calls) == 1
    assert sleep_calls == []


def test_network_exception_returns_error_without_raising(monkeypatch, sleep_calls):
    session = FakeSession([])

    def explode(url, **kwargs):
        raise requests.exceptions.ConnectionError("connection refused")

    monkeypatch.setattr(session, "get", explode)
    monkeypatch.setattr(btttr, "_session", lambda: session)

    assert btttr.fetch_poster("tt1") == ("error", None, None)


def test_url_uses_the_poster_lang_from_the_snapshot(fake, monkeypatch):
    monkeypatch.setattr(
        settings, "_current", replace(settings.current(), poster_lang="pl")
    )
    fake.queue(FakeResponse(200, content=b"jpg"))

    btttr.fetch_poster("tt1")

    assert (
        fake.calls[0]["url"]
        == "https://btttr.cc/poster/imdb/poster-default/tt1.jpg?lang=pl"
    )


def test_url_follows_the_options_of_the_run(fake):
    """The caller's options win over the live settings, so a run stays stable."""
    fake.queue(FakeResponse(200, content=b"jpg"))

    btttr.fetch_poster("tt1", None, PosterOptions(quality_tags=True, age_rating=True))

    assert (
        fake.calls[0]["url"] == "https://btttr.cc/poster-qa/imdb/poster-default/tt1.jpg"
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


def test_another_option_set_is_another_cache_entry(fake):
    """The same id under other options is another image, not a cached one."""
    fake.queue(
        FakeResponse(304),
        FakeResponse(200, content=b"other", headers={"ETag": '"q"'}),
    )

    assert btttr.fetch_poster("tt1", '"a"') == ("unchanged", None, '"a"')
    assert btttr.fetch_poster("tt1", '"a"', PosterOptions(quality_tags=True)) == (
        "changed",
        b"other",
        '"q"',
    )
    assert len(fake.calls) == 2


def test_clear_cache_forces_refetch(fake):
    fake.queue(FakeResponse(304), FakeResponse(304))

    btttr.fetch_poster("tt1", '"a"')
    btttr.clear_cache()
    btttr.fetch_poster("tt1", '"a"')

    assert len(fake.calls) == 2


def test_missing_is_cached_too(fake):
    fake.queue(FakeResponse(404))

    assert btttr.fetch_poster("tt1") == ("missing", None, None)
    assert btttr.fetch_poster("tt1") == ("missing", None, None)
    assert len(fake.calls) == 1


def test_error_is_cached_too(fake):
    fake.queue(FakeResponse(500))

    assert btttr.fetch_poster("tt1") == ("error", None, None)
    assert btttr.fetch_poster("tt1") == ("error", None, None)
    assert len(fake.calls) == 1
