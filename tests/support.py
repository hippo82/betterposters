"""Shared helpers for the test suite."""

import sqlite3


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
                "timeout": kwargs.get("timeout"),
            }
        )
        if not queue:
            raise AssertionError(f"unexpected request {method} {url}")
        queued = queue.pop(0)
        # A queued exception instance is raised, so a test can script a
        # transport failure followed by a real response.
        if isinstance(queued, BaseException):
            raise queued
        return queued

    def get(self, url, **kwargs):
        return self._next(self._responses, "GET", url, kwargs)

    def post(self, url, **kwargs):
        return self._next(self._post_responses, "POST", url, kwargs)


class StubSocket:
    """The two methods ``BaseServer`` calls on a connection, for cap tests.

    A test of the connection cap must not need 33 real sockets, so the server's
    ``process_request`` is driven with this stand-in instead: it records what the
    server wrote before closing it.
    """

    def __init__(self):
        self.sent = b""
        self.closed = False
        self.shutdowns = []

    def sendall(self, data):
        self.sent += data

    def shutdown(self, how):
        self.shutdowns.append(how)

    def close(self):
        self.closed = True


def fetch_all(path, sql, params=()):
    conn = sqlite3.connect(path)
    try:
        return conn.execute(sql, params).fetchall()
    finally:
        conn.close()


class RunEnv:
    """Recording stand-ins for every collaborator of app.main.run_once.

    The attributes are read at call time, so a test can configure the
    environment through the ``run_env`` fixture factory in one go. Each stub
    accepts the snapshot (``cfg``) or option set (``opts``) the run threads
    through, so a test can tell a captured snapshot from the live one - the
    recordings keep to the two values that decide the outcome.
    """

    def __init__(self, *, items, fresh_tags, posters, upload_ok=True, fresh_tag=None):
        self.items = items
        self.fresh_tags = fresh_tags
        self.posters = posters
        self.upload_ok = upload_ok
        self.fresh_tag = fresh_tag
        self.cfgs = []
        self.opts = []
        self.calls = {"fetch": [], "upload": [], "fresh_tag": []}

    def fetch_poster(self, imdb_id, etag=None, opts=None):
        self.calls["fetch"].append((imdb_id, etag))
        self.opts.append(opts)
        return self.posters(imdb_id, etag)

    def upload_image(self, item_id, image_bytes, cfg=None):
        self.calls["upload"].append((item_id, image_bytes))
        self.cfgs.append(cfg)
        return self.upload_ok

    def get_fresh_tag(self, item_id, previous_tag=None, cfg=None):
        self.calls["fresh_tag"].append((item_id, previous_tag))
        return self.fresh_tag
