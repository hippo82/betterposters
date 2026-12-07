import pytest

from app import btttr, config

_CONFIG_KEYS = [k for k in vars(config) if k.isupper()]


class FakeResponse:
    """Minimal requests.Response stand-in for the source clients."""

    def __init__(self, status_code, content=b"", headers=None, json_data=None):
        self.status_code = status_code
        if isinstance(content, bytes):
            self.content = content
            self.text = content.decode("utf-8", errors="replace")
        else:
            self.content = content.encode("utf-8")
            self.text = content
        self.headers = {} if headers is None else dict(headers)
        self._json_data = json_data

    def json(self):
        return self._json_data


class FakeSession:
    """Scripted requests.Session; queued responses are consumed in order."""

    def __init__(self, responses, post_responses=None):
        self._responses = list(responses)
        self._post_responses = list(post_responses or [])
        self.calls = []

    def queue(self, *responses):
        self._responses.extend(responses)

    def queue_post(self, *responses):
        self._post_responses.extend(responses)

    def _next(self, queue, method, url, kwargs):
        self.calls.append(
            {
                "method": method,
                "url": url,
                "headers": kwargs.get("headers"),
                "params": kwargs.get("params"),
                "data": kwargs.get("data"),
            }
        )
        if not queue:
            raise AssertionError(f"unexpected request {method} {url}")
        return queue.pop(0)

    def get(self, url, **kwargs):
        return self._next(self._responses, "GET", url, kwargs)

    def post(self, url, **kwargs):
        return self._next(self._post_responses, "POST", url, kwargs)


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
