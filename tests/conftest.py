import types

import pytest

from app import btttr, config, jellyfin

from tests.support import FakeSession

_CONFIG_KEYS = [k for k in vars(config) if k.isupper()]


@pytest.fixture(autouse=True)
def reset_config():
    """Snapshot and restore every upper-case config attribute."""
    saved = {k: getattr(config, k) for k in _CONFIG_KEYS}
    yield
    for key in [k for k in vars(config) if k.isupper() and k not in saved]:
        delattr(config, key)
    for k, v in saved.items():
        setattr(config, k, v)


@pytest.fixture
def db_path(tmp_path, monkeypatch):
    path = str(tmp_path / "test.db")
    monkeypatch.setattr(config, "DB_PATH", path)
    return path


@pytest.fixture
def fake_session():
    return FakeSession([])


@pytest.fixture(autouse=True)
def reset_btttr_cache():
    btttr.clear_cache()
    yield
    btttr.clear_cache()


@pytest.fixture(autouse=True)
def no_sleep(monkeypatch):
    """Keep retry loops (jellyfin.get_fresh_tag) instant in tests."""
    monkeypatch.setattr(jellyfin, "time", types.SimpleNamespace(sleep=lambda s: None))
