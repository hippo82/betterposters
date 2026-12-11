"""Tests for app.config: parsing of environment values and defaults."""

import importlib

import pytest

from app import config

# Every environment variable read by app/config.py. Variables left in the
# environment would leak in through os.getenv and make the defaults stale.
_CONFIG_ENV_VARS = (
    "SERVER_URL",
    "API_KEY",
    "DB_PATH",
    "POSTER_LANG",
    "UPDATE_SEASONS",
    "RUN_INTERVAL_MINUTES",
    "CHECK_WORKERS",
    "LOG_LEVEL",
    "LOG_FILE",
    "API_PORT",
    "API_TOKEN",
    "API_RATE_LIMIT",
    "API_GLOBAL_REFRESH_LIMIT",
    "API_STATUS_RATE_LIMIT",
    "AUTH_FAIL_LIMIT",
    "AUTH_LOCKOUT_MINUTES",
    "TRUST_PROXY_HEADERS",
    "GUI_PORT",
    "GUI_BIND",
    "GUI_DIST",
    "GUI_DEV_ORIGIN",
    "GUI_ALLOWED_HOSTS",
)


def _reload(monkeypatch, tmp_path, **env):
    # chdir is not enough on its own: config.py calls load_dotenv() at import,
    # and find_dotenv() searches upwards from app/config.py, not from the cwd,
    # so the repository's real .env would still be loaded. Disable dotenv
    # loading explicitly (documented python-dotenv switch) as well.
    monkeypatch.setenv("PYTHON_DOTENV_DISABLED", "1")
    monkeypatch.chdir(tmp_path)
    for key in _CONFIG_ENV_VARS:
        monkeypatch.delenv(key, raising=False)
    for key, value in env.items():
        monkeypatch.setenv(key, value)
    return importlib.reload(config)


def test_defaults(monkeypatch, tmp_path):
    c = _reload(monkeypatch, tmp_path)
    assert (
        c.SERVER_URL,
        c.POSTER_LANG,
        c.UPDATE_SEASONS,
        c.RUN_INTERVAL_MINUTES,
        c.CHECK_WORKERS,
        c.API_PORT,
        c.IDS_CHUNK,
    ) == ("", "en", True, 0, 10, "", 100)


@pytest.mark.parametrize("value", ["0", "false", "no", ""])
def test_update_seasons_falsey_values(monkeypatch, tmp_path, value):
    assert _reload(monkeypatch, tmp_path, UPDATE_SEASONS=value).UPDATE_SEASONS is False


@pytest.mark.parametrize("value", ["1", "yes", "TRUE"])
def test_update_seasons_truthy_values(monkeypatch, tmp_path, value):
    assert _reload(monkeypatch, tmp_path, UPDATE_SEASONS=value).UPDATE_SEASONS is True


def test_server_url_trailing_slash_stripped(monkeypatch, tmp_path):
    assert (
        _reload(monkeypatch, tmp_path, SERVER_URL="https://x/jellyfin/").SERVER_URL
        == "https://x/jellyfin"
    )


def test_empty_numeric_env_falls_back_to_int_defaults(monkeypatch, tmp_path):
    c = _reload(monkeypatch, tmp_path, RUN_INTERVAL_MINUTES="", CHECK_WORKERS="")
    assert (c.RUN_INTERVAL_MINUTES, c.CHECK_WORKERS) == (0, 10)


def test_gui_bind_defaults_to_loopback(monkeypatch, tmp_path):
    # no auth and a client-controlled Host header: a LAN-reachable default
    # would be readable with `curl -H 'Host: localhost'`.
    assert _reload(monkeypatch, tmp_path).GUI_BIND == "127.0.0.1"


@pytest.mark.parametrize("value", ["1", "true", "TRUE", "yes", "on"])
def test_trust_proxy_headers_truthy_values(monkeypatch, tmp_path, value):
    assert _reload(monkeypatch, tmp_path, TRUST_PROXY_HEADERS=value).TRUST_PROXY_HEADERS


@pytest.mark.parametrize("value", ["", "0", "false", "no", "off", "nonsense"])
def test_trust_proxy_headers_defaults_to_off(monkeypatch, tmp_path, value):
    # An unrecognised value must not enable a control: the forwarded headers
    # are client-controlled unless a proxy replaces them.
    assert (
        _reload(monkeypatch, tmp_path, TRUST_PROXY_HEADERS=value).TRUST_PROXY_HEADERS
        is False
    )
