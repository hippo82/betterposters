"""Jellyfin API client.

Every call takes the configuration snapshot it should use. A scheduled run
captures one and threads it through, so a save that lands mid-run cannot change
the address or the key a run is talking to; a one-off call passes nothing and
the live snapshot is read instead. ``cfg=None`` therefore means "the current
settings", never "the environment".
"""

import base64
import logging
import time

import requests

from . import config, settings
from .settings import Settings

SESSION = requests.Session()

logger = logging.getLogger(__name__)


def _cfg(cfg: Settings | None) -> Settings:
    """The snapshot to use: the caller's, else the live one."""
    return settings.current() if cfg is None else cfg


def _headers(cfg: Settings) -> dict[str, str]:
    return {
        "Authorization": f'MediaBrowser Token="{cfg.jellyfin_api_key}"',
        "accept": "application/json",
    }


class JellyfinAuthError(Exception):
    """Jellyfin refused the API key (HTTP 401/403).

    Kept apart from a ``None`` return, which means the server could not be
    reached or answered with some other error: "the key is wrong" must not be
    reported as "the library is unreachable", because the fix is different.
    """


def get_media_items(cfg: Settings | None = None):
    """Returns the library items, or None when Jellyfin is unreachable/errors.

    Raises :class:`JellyfinAuthError` when the server rejects the key instead of
    returning ``None``: a refused key is a configuration error, not a network
    one.

    When the snapshot's ``update_seasons`` is enabled, Season items are included
    as well and are given the IMDb id of their parent series so they receive the
    same btttr.cc poster (the home screen shows the season poster for series).
    """
    cfg = _cfg(cfg)
    include = "Movie,Series,Season" if cfg.update_seasons else "Movie,Series"
    url = f"{cfg.jellyfin_url}/Items"
    params = {
        "IncludeItemTypes": include,
        "Fields": "ProviderIds",
        "Recursive": "true",
    }
    try:
        response = SESSION.get(url, headers=_headers(cfg), params=params, timeout=30)
    except requests.exceptions.RequestException as e:
        print(f"Error fetching library from Jellyfin: {e}")
        return None
    if response.status_code in (401, 403):
        raise JellyfinAuthError(
            f"Jellyfin rejected the API key (HTTP {response.status_code})"
        )
    if response.status_code != 200:
        print(f"Error fetching library from Jellyfin: {response.status_code}")
        return None
    items = response.json().get("Items", [])
    if cfg.update_seasons:
        _attach_series_imdb(items)
    return items


def _attach_series_imdb(items):
    """Copy the parent series IMDb id onto each Season item."""
    series_imdb = {
        item.get("Id"): (item.get("ProviderIds") or {}).get("Imdb")
        for item in items
        if item.get("Type") == "Series"
    }
    for item in items:
        if item.get("Type") != "Season":
            continue
        # "Unknown season" placeholders (no IndexNumber) reject image uploads
        if item.get("IndexNumber") is None:
            continue
        imdb = series_imdb.get(item.get("SeriesId"))
        if not imdb:
            continue
        if not item.get("ProviderIds"):
            item["ProviderIds"] = {}
        item["ProviderIds"]["Imdb"] = imdb


def fetch_fresh_tags(item_ids, cfg: Settings | None = None):
    """Fetch current ImageTags.Primary for a list of ids (batched in chunks).

    Returns None when no tags could be fetched at all (Jellyfin unreachable).
    """
    cfg = _cfg(cfg)
    result = {}
    for i in range(0, len(item_ids), config.IDS_CHUNK):
        chunk = item_ids[i : i + config.IDS_CHUNK]
        try:
            response = SESSION.get(
                f"{cfg.jellyfin_url}/Items",
                params={"Ids": ",".join(chunk)},
                headers=_headers(cfg),
                timeout=30,
            )
        except requests.exceptions.RequestException:
            continue
        if response.status_code == 200:
            for item in response.json().get("Items", []):
                result[item.get("Id")] = item.get("ImageTags", {}).get("Primary")
    if item_ids and not result:
        return None
    return result


def get_fresh_tag(item_id, previous_tag=None, cfg: Settings | None = None):
    """Read the tag after a fresh upload, waiting until it changes (Jellyfin async)."""
    cfg = _cfg(cfg)
    for attempt in range(5):
        try:
            response = SESSION.get(
                f"{cfg.jellyfin_url}/Items",
                params={"Ids": item_id},
                headers=_headers(cfg),
                timeout=20,
            )
        except requests.exceptions.RequestException:
            time.sleep(1)
            continue
        if response.status_code == 200:
            items = response.json().get("Items", [])
            if items:
                tag = items[0].get("ImageTags", {}).get("Primary")
                if tag and tag != previous_tag:
                    return tag
        time.sleep(1)
    return None


def upload_image(item_id, image_bytes, cfg: Settings | None = None):
    cfg = _cfg(cfg)
    upload_url = f"{cfg.jellyfin_url}/Items/{item_id}/Images/Primary"
    upload_headers = {
        "Authorization": f'MediaBrowser Token="{cfg.jellyfin_api_key}"',
        "Content-Type": "image/jpeg",
    }
    base64_image = base64.b64encode(image_bytes).decode("utf-8")
    try:
        upload_response = SESSION.post(
            upload_url, headers=upload_headers, data=base64_image, timeout=15
        )
    except requests.exceptions.RequestException as e:
        logger.error("Jellyfin upload request failed for item %s: %s", item_id, e)
        return False
    if upload_response.status_code not in (200, 204):
        logger.error(
            "Jellyfin upload for item %s returned HTTP %s: %s",
            item_id,
            upload_response.status_code,
            upload_response.text[:200],
        )
        return False
    return True
