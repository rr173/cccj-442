"""Small stdlib HTTP client and in-process server harness for reproduction."""

from __future__ import annotations

import json
import tempfile
import threading
from pathlib import Path
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

from .db import json_dumps
from .server import create_server
from .service import ChallengeService


class HttpError(RuntimeError):
    def __init__(self, status: int, payload: Any) -> None:
        super().__init__(f"HTTP {status}: {payload}")
        self.status = status
        self.payload = payload
        self.code = None
        if isinstance(payload, dict):
            self.code = payload.get("error", {}).get("code")


class HttpClient:
    def __init__(self, base_url: str, admin_token: str | None = None) -> None:
        self.base_url = base_url.rstrip("/")
        self.admin_token = admin_token

    def request(
        self,
        method: str,
        path: str,
        body: Any = None,
        *,
        token: str | None = None,
        raw: str | bytes | None = None,
        content_type: str = "application/json; charset=utf-8",
        expect_error: bool = False,
    ) -> tuple[int, Any]:
        url = f"{self.base_url}{path}"
        headers = {"Accept": "application/json"}
        data: bytes | None = None

        if raw is not None:
            data = raw if isinstance(raw, bytes) else raw.encode("utf-8")
            headers["Content-Type"] = content_type
        elif body is not None:
            data = json_dumps(body).encode("utf-8")
            headers["Content-Type"] = content_type

        auth_token = token if token is not None else self.admin_token
        if auth_token:
            headers["Authorization"] = f"Bearer {auth_token}"

        request = Request(url, data=data, headers=headers, method=method)
        try:
            with urlopen(request, timeout=15) as response:
                status = response.status
                raw_response = response.read()
        except HTTPError as exc:
            status = exc.code
            raw_response = exc.read()
        except URLError as exc:  # pragma: no cover - environment failure
            raise RuntimeError(f"Cannot reach {url}: {exc}") from exc

        try:
            payload = json.loads(raw_response.decode("utf-8")) if raw_response else None
        except json.JSONDecodeError:
            payload = raw_response.decode("utf-8", errors="replace")

        if status >= 400 and not expect_error:
            raise HttpError(status, payload)
        return status, payload

    def get(self, path: str, *, token: str | None = None, expect_error: bool = False):
        return self.request("GET", path, token=token, expect_error=expect_error)

    def post(self, path: str, body: Any = None, *, token: str | None = None,
             raw: str | bytes | None = None, expect_error: bool = False):
        return self.request(
            "POST", path, body=body, token=token, raw=raw, expect_error=expect_error
        )

    def put(self, path: str, body: Any = None, *, token: str | None = None,
            expect_error: bool = False):
        return self.request("PUT", path, body=body, token=token, expect_error=expect_error)


class ServerHarness:
    """Start the real HTTP server on an ephemeral port with a temporary DB."""

    def __init__(
        self,
        *,
        admin_token: str = "repro-admin-token",
        db_path: str | Path | None = None,
    ) -> None:
        self._temp_dir: tempfile.TemporaryDirectory[str] | None = None
        if db_path is None:
            self._temp_dir = tempfile.TemporaryDirectory(prefix="rs-challenge-repro-")
            db_path = Path(self._temp_dir.name) / "challenge.db"
        self.db_path = str(db_path)
        self.admin_token = admin_token
        self.service = ChallengeService(self.db_path, admin_token=admin_token)
        self.httpd = create_server(
            self.db_path,
            "127.0.0.1",
            0,
            admin_token=admin_token,
            service=self.service,
        )
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.thread.start()
        host, port = self.httpd.server_address[:2]
        self.base_url = f"http://{host}:{port}"
        self.client = HttpClient(self.base_url, admin_token=admin_token)

    def close(self) -> None:
        try:
            self.httpd.shutdown()
            self.httpd.server_close()
            self.thread.join(timeout=5)
        finally:
            if self._temp_dir is not None:
                self._temp_dir.cleanup()

    def __enter__(self) -> "ServerHarness":
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        self.close()
