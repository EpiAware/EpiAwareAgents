"""tests/lib/fakegh.py — a tiny stdlib-only fake GitHub REST server.

Backs the "selectors pick the right items from fixture GitHub state"
integration tests: it lets REAL production code (lib/gh_api, bin-host/gh-write,
jobs/10-triage/triage.py, ...) run unmodified against a controlled, in-memory
GitHub, over loopback HTTP only (no TLS, no real network egress — see
tests/README.md). It is deliberately literal, not a full GitHub emulation: it
implements exactly the endpoints those scripts call, keyed by fixture data
loaded from tests/fixtures/github-state.json (see that file for the shape).

Usage:
    from fakegh import FakeGitHub
    with FakeGitHub(state) as gh:
        env["EA_GH_API_BASE"] = gh.base_url         # lib/gh_api (triage.py, gh-write)
        env["GITHUB_API_URL"] = gh.base_url         # bin/poll-mentions
        ...
        gh.mutations                                 # list of recorded writes, for assertions
"""

from __future__ import annotations

import base64
import json
import re
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse, parse_qs, unquote


class _Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    # silence the default per-request stderr logging; tests print their own
    def log_message(self, fmt, *args):
        pass

    # ------------------------------------------------------------------ #
    def _repo(self, owner, name):
        return self.server.state.get("repos", {}).get("%s/%s" % (owner, name))

    def _send(self, status, obj=None, raw=None):
        if raw is None:
            raw = b"" if obj is None else json.dumps(obj).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(raw)))
        self.send_header("X-RateLimit-Remaining", "4999")
        self.send_header("X-RateLimit-Limit", "5000")
        self.end_headers()
        if raw:
            self.wfile.write(raw)

    def _body(self):
        length = int(self.headers.get("Content-Length") or 0)
        if not length:
            return {}
        raw = self.rfile.read(length)
        try:
            return json.loads(raw.decode("utf-8"))
        except ValueError:
            return {}

    def _record(self, method, path, body):
        self.server.mutations.append({"method": method, "path": path, "body": body})

    # ------------------------------------------------------------------ #
    def do_GET(self):
        parsed = urlparse(self.path)
        path = unquote(parsed.path)
        query = parse_qs(parsed.query)

        m = re.fullmatch(r"/repos/([^/]+)/([^/]+)", path)
        if m:
            repo = self._repo(*m.groups())
            if not repo:
                return self._send(404, {"message": "Not Found"})
            return self._send(200, {
                "id": repo.get("id", 1),
                "default_branch": repo.get("default_branch", "main"),
                "full_name": "%s/%s" % m.groups(),
            })

        m = re.fullmatch(r"/repos/([^/]+)/([^/]+)/contents/(.+)", path)
        if m:
            owner, name, filepath = m.groups()
            repo = self._repo(owner, name)
            if not repo:
                return self._send(404, {"message": "Not Found"})
            contents = repo.get("contents", {})
            if filepath in contents:
                text = contents[filepath]
                return self._send(200, {
                    "encoding": "base64",
                    "content": base64.b64encode(text.encode("utf-8")).decode("ascii"),
                })
            return self._send(404, {"message": "Not Found"})

        m = re.fullmatch(r"/repos/([^/]+)/([^/]+)/issues", path)
        if m:
            repo = self._repo(*m.groups())
            if not repo:
                return self._send(404, {"message": "Not Found"})
            page = int((query.get("page") or ["1"])[0])
            if page > 1:
                return self._send(200, [])
            return self._send(200, repo.get("issues", []))

        m = re.fullmatch(r"/repos/([^/]+)/([^/]+)/pulls", path)
        if m:
            repo = self._repo(*m.groups())
            if not repo:
                return self._send(404, {"message": "Not Found"})
            page = int((query.get("page") or ["1"])[0])
            if page > 1:
                return self._send(200, [])
            return self._send(200, repo.get("pulls", []))

        m = re.fullmatch(r"/repos/([^/]+)/([^/]+)/issues/comments", path)
        if m:
            repo = self._repo(*m.groups())
            if not repo:
                return self._send(404, {"message": "Not Found"})
            page = int((query.get("page") or ["1"])[0])
            if page > 1:
                return self._send(200, [])
            return self._send(200, repo.get("issue_comments", []))

        m = re.fullmatch(r"/repos/([^/]+)/([^/]+)/pulls/comments", path)
        if m:
            return self._send(200, [])

        m = re.fullmatch(r"/repos/([^/]+)/([^/]+)/issues/comments/(\d+)", path)
        if m:
            owner, name, cid = m.groups()
            repo = self._repo(owner, name)
            if repo:
                for c in repo.get("issue_comments", []):
                    if str(c.get("id")) == cid:
                        return self._send(200, c)
            return self._send(404, {"message": "Not Found"})

        m = re.fullmatch(r"/users/([^/]+)", path)
        if m:
            login = m.group(1)
            uid = self.server.state.get("users", {}).get(login)
            if uid is None:
                return self._send(404, {"message": "Not Found"})
            return self._send(200, {"login": login, "id": uid})

        return self._send(404, {"message": "no fake route for GET %s" % path})

    # ------------------------------------------------------------------ #
    # Deterministic "make this call fail" sentinel for tests that need a REAL,
    # immediate, non-retryable API error (gh-write exit 5) without ever
    # touching real network: any mutation path whose issue/PR number is
    # exactly 404 gets a 404 response. 404 is intentionally NOT one of
    # lib/gh_api's retryable statuses (429/502/503/504, or 403 with a
    # Retry-After), so this returns instantly — no backoff sleep.
    _NOT_FOUND_SENTINEL = "404"

    def _wants_not_found(self, path):
        m = re.search(r"/(\d+)(?:/|$)", path)
        return bool(m and m.group(1) == self._NOT_FOUND_SENTINEL)

    def do_POST(self):
        path = unquote(urlparse(self.path).path)
        body = self._body()
        self._record("POST", path, body)
        if self._wants_not_found(path):
            return self._send(404, {"message": "Not Found (test sentinel)"})

        if re.fullmatch(r"/repos/[^/]+/[^/]+/issues/\d+/labels", path):
            return self._send(200, body.get("labels", []))
        if re.fullmatch(r"/repos/[^/]+/[^/]+/issues/\d+/comments", path):
            return self._send(201, {"id": 900001,
                                    "html_url": "https://github.com" + path})
        if re.fullmatch(r"/repos/[^/]+/[^/]+/issues/(comments/\d+|\d+)/reactions", path):
            return self._send(200, {"id": 1, "content": body.get("content")})
        if re.fullmatch(r"/repos/[^/]+/[^/]+/pulls", path):
            return self._send(201, {"number": 9001,
                                    "html_url": "https://github.com" + path})
        return self._send(404, {"message": "no fake route for POST %s" % path})

    def do_PATCH(self):
        path = unquote(urlparse(self.path).path)
        body = self._body()
        self._record("PATCH", path, body)
        if re.fullmatch(r"/repos/[^/]+/[^/]+/issues/comments/\d+", path):
            return self._send(200, {"id": 1, "body": body.get("body", "")})
        if re.fullmatch(r"/repos/[^/]+/[^/]+/pulls/\d+", path):
            return self._send(200, body)
        return self._send(404, {"message": "no fake route for PATCH %s" % path})

    def do_DELETE(self):
        path = unquote(urlparse(self.path).path)
        self._record("DELETE", path, None)
        if re.fullmatch(r"/repos/[^/]+/[^/]+/issues/\d+/labels/[^/]+", path):
            return self._send(200, [])
        return self._send(404, {"message": "no fake route for DELETE %s" % path})


class FakeGitHub:
    """Context manager: starts a background HTTP server on 127.0.0.1:0.

    `state` shape (see tests/fixtures/github-state.json):
        {"users": {"<login>": <id>, ...},
         "repos": {"<owner>/<name>": {
             "id": int, "default_branch": str,
             "contents": {"<path>": "<file text>"},
             "issues": [ <GitHub issue object>, ... ],
             "issue_comments": [ <GitHub comment object>, ... ],
             "pulls": [ <GitHub pull object>, ... ],   # optional; GET .../pulls
         }}}
    """

    def __init__(self, state):
        self.state = state
        self._server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        self._server.state = state
        self._server.mutations = []
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)

    def __enter__(self):
        self._thread.start()
        return self

    def __exit__(self, exc_type, exc, tb):
        self._server.shutdown()
        self._server.server_close()

    @property
    def base_url(self):
        host, port = self._server.server_address[:2]
        return "http://%s:%d" % (host, port)

    @property
    def mutations(self):
        return self._server.mutations
