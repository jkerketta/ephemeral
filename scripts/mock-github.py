#!/usr/bin/env python3
"""Minimal GitHub REST API mock for the local e2e harness (stdlib only).

Every request is appended to a JSONL log (method, path, query, body) so
the harness can assert on what the backend sent. Serves just the
endpoints Ephemeral uses; everything else is 404.

    scripts/mock-github.py --port 0 --log requests.jsonl --state state.json \
        --port-file port.txt

``--state`` is a JSON file the harness rewrites between scenarios:
``{"pulls": {"<owner>/<repo>#<n>": {"sha": "...", "ref": "branch"}}}``;
it is re-read on every ``GET /repos/{o}/{r}/pulls/{n}``.
"""

from __future__ import annotations

import argparse
import json
import re
import sys
import threading
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlsplit

SEG = r"([^/]+)"
ROUTES: list[tuple[str, re.Pattern[str], str]] = [
    ("GET", re.compile(rf"/repos/{SEG}/{SEG}/installation"), "installation"),
    ("POST", re.compile(r"/app/installations/(\d+)/access_tokens"), "token"),
    ("POST", re.compile(rf"/repos/{SEG}/{SEG}/statuses/{SEG}"), "status"),
    ("GET", re.compile(rf"/repos/{SEG}/{SEG}/issues/(\d+)/comments"), "list_comments"),
    ("POST", re.compile(rf"/repos/{SEG}/{SEG}/issues/(\d+)/comments"), "create_comment"),
    ("PATCH", re.compile(rf"/repos/{SEG}/{SEG}/issues/comments/(\d+)"), "update_comment"),
    ("POST", re.compile(rf"/repos/{SEG}/{SEG}/deployments"), "create_deployment"),
    ("POST", re.compile(rf"/repos/{SEG}/{SEG}/deployments/(\d+)/statuses"), "deployment_status"),
    ("GET", re.compile(rf"/repos/{SEG}/{SEG}/pulls/(\d+)"), "pull"),
    ("GET", re.compile(rf"/repos/{SEG}/{SEG}/collaborators/{SEG}/permission"), "permission"),
]


class MockState:
    def __init__(self, log_path: Path, state_path: Path | None) -> None:
        self.log_path = log_path
        self.state_path = state_path
        self.lock = threading.Lock()
        self.comments: dict[int, dict[str, Any]] = {}  # id -> {issue, repo, body}
        self.next_comment_id = 1000
        self.next_deployment_id = 1

    def record(self, entry: dict[str, Any]) -> None:
        with self.lock, self.log_path.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(entry) + "\n")

    def pulls(self) -> dict[str, Any]:
        if self.state_path is None or not self.state_path.exists():
            return {}
        try:
            return json.loads(self.state_path.read_text(encoding="utf-8")).get("pulls", {})
        except ValueError:
            return {}


class Handler(BaseHTTPRequestHandler):
    server_version = "mock-github/1"
    state: MockState  # set on the class by main()

    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
        return

    def _send(self, status: int, payload: Any) -> None:
        data = json.dumps(payload).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def _handle(self, method: str) -> None:
        parts = urlsplit(self.path)
        length = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(length) if length else b""
        try:
            body = json.loads(raw) if raw else None
        except ValueError:
            body = raw.decode("utf-8", "replace")
        self.state.record(
            {"method": method, "path": parts.path, "query": parse_qs(parts.query), "body": body}
        )
        for route_method, pattern, name in ROUTES:
            match = pattern.fullmatch(parts.path)
            if route_method == method and match:
                status, payload = getattr(self, f"r_{name}")(*match.groups(), body=body)
                self._send(status, payload)
                return
        self._send(404, {"message": "Not Found"})

    def do_GET(self) -> None:  # noqa: N802
        self._handle("GET")

    def do_POST(self) -> None:  # noqa: N802
        self._handle("POST")

    def do_PATCH(self) -> None:  # noqa: N802
        self._handle("PATCH")

    def do_DELETE(self) -> None:  # noqa: N802
        self._handle("DELETE")

    # --- routes -----------------------------------------------------------
    def r_installation(self, owner: str, repo: str, *, body: Any) -> tuple[int, Any]:
        return 200, {"id": 1}

    def r_token(self, installation: str, *, body: Any) -> tuple[int, Any]:
        expires = datetime.now(timezone.utc) + timedelta(hours=1)
        return 201, {"token": "ghs_mocktoken", "expires_at": expires.isoformat()}

    def r_status(self, owner: str, repo: str, sha: str, *, body: Any) -> tuple[int, Any]:
        return 201, {"state": (body or {}).get("state"), "sha": sha}

    def r_list_comments(self, owner: str, repo: str, issue: str, *, body: Any) -> tuple[int, Any]:
        key = f"{owner}/{repo}#{issue}"
        with self.state.lock:
            items = [
                {"id": cid, "body": c["body"]}
                for cid, c in sorted(self.state.comments.items())
                if c["key"] == key
            ]
        return 200, items

    def r_create_comment(self, owner: str, repo: str, issue: str, *, body: Any) -> tuple[int, Any]:
        with self.state.lock:
            cid = self.state.next_comment_id
            self.state.next_comment_id += 1
            self.state.comments[cid] = {
                "key": f"{owner}/{repo}#{issue}",
                "body": (body or {}).get("body", ""),
            }
        return 201, {"id": cid, "body": (body or {}).get("body", "")}

    def r_update_comment(self, owner: str, repo: str, cid: str, *, body: Any) -> tuple[int, Any]:
        with self.state.lock:
            comment = self.state.comments.get(int(cid))
            if comment is None:
                return 404, {"message": "Not Found"}
            comment["body"] = (body or {}).get("body", "")
        return 200, {"id": int(cid), "body": comment["body"]}

    def r_create_deployment(self, owner: str, repo: str, *, body: Any) -> tuple[int, Any]:
        with self.state.lock:
            dep_id = self.state.next_deployment_id
            self.state.next_deployment_id += 1
        return 201, {"id": dep_id}

    def r_deployment_status(self, owner: str, repo: str, dep: str, *, body: Any) -> tuple[int, Any]:
        return 201, {"id": int(dep), "state": (body or {}).get("state")}

    def r_pull(self, owner: str, repo: str, number: str, *, body: Any) -> tuple[int, Any]:
        pr = self.state.pulls().get(f"{owner}/{repo}#{number}")
        if pr is None:
            return 404, {"message": "Not Found"}
        full = f"{owner}/{repo}"
        return 200, {
            "number": int(number),
            "state": pr.get("state", "open"),
            "draft": False,
            "labels": [],
            "head": {"sha": pr["sha"], "ref": pr.get("ref", "feature"), "repo": {"full_name": full}},
            "base": {"ref": "main", "repo": {"full_name": full}},
        }

    def r_permission(self, owner: str, repo: str, login: str, *, body: Any) -> tuple[int, Any]:
        return 200, {"permission": "admin"}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--host", default="0.0.0.0")
    parser.add_argument("--port", type=int, default=0)
    parser.add_argument("--log", type=Path, required=True)
    parser.add_argument("--state", type=Path, default=None)
    parser.add_argument("--port-file", type=Path, default=None)
    args = parser.parse_args(argv)

    Handler.state = MockState(args.log, args.state)
    server = ThreadingHTTPServer((args.host, args.port), Handler)
    port = server.server_address[1]
    if args.port_file is not None:
        args.port_file.write_text(f"{port}\n")
    print(f"mock-github listening on {args.host}:{port}", file=sys.stderr, flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
