"""Tests for app.jellyfin: library fetch, tag polling and image upload."""

import base64
from dataclasses import replace

import pytest
import requests

from app import config, jellyfin, settings

from tests.support import FakeResponse, FakeSession


@pytest.fixture
def fake(monkeypatch):
    session = FakeSession([])
    monkeypatch.setattr(jellyfin, "SESSION", session)
    return session


def cfg(**changes):
    """A snapshot like the live one, with single fields overridden."""
    return replace(settings.current(), **changes)


def item(
    item_id, itype="Movie", name="X", imdb=None, series_id=None, index=1, tag=None
):
    return {
        "Id": item_id,
        "Type": itype,
        "Name": name,
        "ProviderIds": {"Imdb": imdb} if imdb else {},
        "IndexNumber": index,
        "SeriesId": series_id,
        "ImageTags": ({"Primary": tag} if tag else {}),
    }


def _fail_first_get(fake, monkeypatch):
    """Make the first GET raise; later calls hit the scripted session."""
    original = fake.get
    state = {"first": True}

    def get(url, **kwargs):
        if state["first"]:
            state["first"] = False
            raise requests.exceptions.ConnectionError("connection refused")
        return original(url, **kwargs)

    monkeypatch.setattr(fake, "get", get)


# --- get_media_items -----------------------------------------------------


def test_include_types_include_season_when_enabled(fake):
    fake.queue(FakeResponse(200, json_data={"Items": []}))

    jellyfin.get_media_items(cfg(update_seasons=True))

    assert fake.calls[0]["params"]["IncludeItemTypes"] == "Movie,Series,Season"


def test_include_types_exclude_season_when_disabled(fake):
    fake.queue(FakeResponse(200, json_data={"Items": []}))

    jellyfin.get_media_items(cfg(update_seasons=False))

    assert fake.calls[0]["params"]["IncludeItemTypes"] == "Movie,Series"


def test_the_snapshot_decides_the_address_and_the_key(fake):
    """No environment value is consulted: the run's snapshot is the contract."""
    fake.queue(FakeResponse(200, json_data={"Items": []}))

    jellyfin.get_media_items(
        cfg(
            jellyfin_url="https://other.example/jellyfin",
            jellyfin_api_key="key-from-the-snapshot",
        )
    )

    assert fake.calls[0]["url"] == "https://other.example/jellyfin/Items"
    assert fake.calls[0]["headers"]["Authorization"] == (
        'MediaBrowser Token="key-from-the-snapshot"'
    )


def test_returns_none_on_http_error(fake):
    fake.queue(FakeResponse(500, json_data={}))

    assert jellyfin.get_media_items() is None


@pytest.mark.parametrize("status", [401, 403])
def test_a_refused_key_raises_auth_error(fake, status):
    """A rejected key must not look like an unreachable server."""
    fake.queue(FakeResponse(status, json_data={}))

    with pytest.raises(jellyfin.JellyfinAuthError) as excinfo:
        jellyfin.get_media_items()

    assert str(excinfo.value) == f"Jellyfin rejected the API key (HTTP {status})"


def test_returns_none_on_network_error(fake, monkeypatch):
    def explode(url, **kwargs):
        raise requests.exceptions.ConnectionError("connection refused")

    monkeypatch.setattr(fake, "get", explode)

    assert jellyfin.get_media_items() is None


def test_season_inherits_series_imdb(fake):
    fake.queue(
        FakeResponse(
            200,
            json_data={
                "Items": [
                    item("s1", itype="Series", imdb="tt9"),
                    item("se1", itype="Season", series_id="s1"),
                    item("s2", itype="Series"),
                    item("se2", itype="Season", series_id="s2"),
                ]
            },
        )
    )

    items = jellyfin.get_media_items(cfg(update_seasons=True))

    # the season of the series with an IMDb id inherits it...
    assert items[1]["ProviderIds"]["Imdb"] == "tt9"
    # ...while the season of the series without one is left untouched, so a
    # no-op _attach_series_imdb cannot satisfy this test
    assert items[3]["ProviderIds"] == {}


def test_season_without_index_number_is_left_alone(fake):
    fake.queue(
        FakeResponse(
            200,
            json_data={
                "Items": [
                    item("s1", itype="Series", imdb="tt9"),
                    item("se1", itype="Season", series_id="s1", index=None),
                ]
            },
        )
    )

    items = jellyfin.get_media_items(cfg(update_seasons=True))

    assert items[1]["ProviderIds"] == {}


def test_season_with_series_lacking_imdb_is_left_alone(fake):
    fake.queue(
        FakeResponse(
            200,
            json_data={
                "Items": [
                    item("s1", itype="Series"),
                    item("se1", itype="Season", series_id="s1"),
                ]
            },
        )
    )

    items = jellyfin.get_media_items(cfg(update_seasons=True))

    assert items[1]["ProviderIds"] == {}


def test_season_with_empty_imdb_string_is_left_alone(fake):
    series = item("s1", itype="Series")
    series["ProviderIds"] = {"Imdb": ""}
    fake.queue(
        FakeResponse(
            200,
            json_data={
                "Items": [
                    series,
                    item("se1", itype="Season", series_id="s1"),
                ]
            },
        )
    )

    items = jellyfin.get_media_items(cfg(update_seasons=True))

    assert items[1]["ProviderIds"] == {}


# --- fetch_fresh_tags ----------------------------------------------------


def test_chunks_ids(fake, monkeypatch):
    monkeypatch.setattr(config, "IDS_CHUNK", 100)
    fake.queue(
        FakeResponse(
            200, json_data={"Items": [{"Id": "id000", "ImageTags": {"Primary": "t0"}}]}
        ),
        FakeResponse(
            200,
            json_data={"Items": [{"Id": "id100", "ImageTags": {"Primary": "t100"}}]},
        ),
        FakeResponse(
            200,
            json_data={"Items": [{"Id": "id200", "ImageTags": {"Primary": "t200"}}]},
        ),
    )

    result = jellyfin.fetch_fresh_tags([f"id{i:03d}" for i in range(250)])

    assert len(fake.calls) == 3
    assert len(fake.calls[0]["params"]["Ids"].split(",")) == 100
    # tags from every chunk must survive the merge, not just the last chunk's
    assert result == {"id000": "t0", "id100": "t100", "id200": "t200"}


def test_failing_chunk_is_skipped(fake, monkeypatch):
    monkeypatch.setattr(config, "IDS_CHUNK", 100)
    _fail_first_get(fake, monkeypatch)
    fake.queue(
        FakeResponse(
            200,
            json_data={
                "Items": [
                    {"Id": "b", "ImageTags": {"Primary": "tag"}},
                ]
            },
        )
    )

    result = jellyfin.fetch_fresh_tags([f"a{i}" for i in range(100)] + ["b"])

    assert result == {"b": "tag"}


def test_all_chunks_failing_returns_none(fake, monkeypatch):
    def explode(url, **kwargs):
        raise requests.exceptions.ConnectionError("connection refused")

    monkeypatch.setattr(fake, "get", explode)

    assert jellyfin.fetch_fresh_tags(["a"]) is None


def test_empty_input_returns_empty_dict(fake):
    assert jellyfin.fetch_fresh_tags([]) == {}
    assert fake.calls == []


# --- get_fresh_tag -------------------------------------------------------


def _tag_response(tag):
    return FakeResponse(200, json_data={"Items": [{"ImageTags": {"Primary": tag}}]})


def test_returns_tag_when_changed(fake):
    fake.queue(_tag_response("new"))

    assert jellyfin.get_fresh_tag("a", "old") == "new"
    assert len(fake.calls) == 1


def test_retries_past_unchanged_tag(fake):
    fake.queue(_tag_response("old"), _tag_response("old"), _tag_response("new"))

    assert jellyfin.get_fresh_tag("a", "old") == "new"
    assert len(fake.calls) == 3


def test_returns_none_after_five_attempts(fake):
    fake.queue(*[_tag_response("old") for _ in range(5)])

    assert jellyfin.get_fresh_tag("a", "old") is None
    assert len(fake.calls) == 5


# --- upload_image --------------------------------------------------------


@pytest.mark.parametrize("status", [200, 204])
def test_posts_base64_with_token(fake, status):
    fake.queue_post(FakeResponse(status))

    assert jellyfin.upload_image("a", b"jpg") is True
    assert fake.calls[0]["url"].endswith("/Items/a/Images/Primary")
    assert fake.calls[0]["data"] == base64.b64encode(b"jpg").decode()
    assert "Token=" in fake.calls[0]["headers"]["Authorization"]


def test_returns_false_on_rejected_upload(fake):
    fake.queue_post(FakeResponse(400, content=b"bad request"))

    assert jellyfin.upload_image("a", b"jpg") is False


def test_returns_false_on_network_error(fake, monkeypatch):
    def explode(url, **kwargs):
        raise requests.exceptions.ConnectionError("connection refused")

    monkeypatch.setattr(fake, "post", explode)

    assert jellyfin.upload_image("a", b"jpg") is False
