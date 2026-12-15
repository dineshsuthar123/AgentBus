"""Bounded direct HTTP, with no ambient proxy, cookie, redirect or retry behavior."""

from __future__ import annotations

import http.client
import json
import re
import ssl
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any
from urllib.parse import urlencode

from pydantic import SecretStr

_MAX_JSON = 5 * 1024 * 1024


class ShellConnectionError(RuntimeError):
    """Only fixed, non-sensitive descriptions cross into user-facing diagnostics."""

    def __init__(self, message: str, *, status: int | None = None):
        super().__init__(message)
        self.status = status


def segment(value: object) -> str:
    if not isinstance(value, str) or not re.fullmatch(
        r"[A-Za-z0-9_][A-Za-z0-9_.:-]{0,255}", value
    ):
        raise ShellConnectionError("Invalid resource identifier.")
    return value


def _failure(status: int) -> ShellConnectionError:
    detail = {
        401: "Credentials rejected. Authenticate again.",
        403: "Access denied. Check permissions and context.",
        404: "Resource unavailable. Refresh the selection or check server capabilities.",
        409: "State conflict. Refresh before continuing.",
        422: "Invalid request. Check the selected options.",
        429: "Limit reached. Check budget and server capacity.",
        503: "Service unavailable. Reconnect before continuing.",
    }.get(status, "Unexpected response. Refresh before continuing.")
    return ShellConnectionError(f"HTTP {status}. {detail}", status=status)


class Transport:
    def __init__(self, host: str, port: int, token: str, *, tenant: str | None = None):
        if tenant is None and host not in ("127.0.0.1", "::1"):
            raise ShellConnectionError("Local daemon requires numeric loopback.")
        self._host = host
        self._port = port
        self._tenant = tenant
        self._token = SecretStr(token)
        self._tls = None
        if tenant is not None:
            # Use authenticated TLS and the platform trust store without
            # enabling ambient SSLKEYLOGFILE capture of the bearer session.
            self._tls = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
            self._tls.load_default_certs()

    def close(self) -> None:
        self._token = SecretStr("")

    @contextmanager
    def response(
        self,
        method: str,
        path: str,
        *,
        body: dict[str, Any] | None = None,
        query: dict[str, Any] | None = None,
        stream: bool = False,
    ) -> Iterator[http.client.HTTPResponse]:
        if not self._token:
            raise ShellConnectionError("Connection closed. Start a new session.")
        if query:
            path += "?" + urlencode({k: v for k, v in query.items() if v is not None})
        mime = "text/event-stream" if stream else "application/json"
        headers = {
            "Authorization": "Bearer " + self._token.get_secret_value(),
            "Accept": mime,
            "Accept-Encoding": "identity",
            "Content-Type": "application/json",
        }
        if self._tenant is not None:
            headers["X-Syndra-Organization"] = self._tenant
        connection: http.client.HTTPConnection
        if self._tls is not None:
            connection = http.client.HTTPSConnection(
                self._host,
                self._port,
                timeout=15,
                context=self._tls,
            )
        else:
            connection = http.client.HTTPConnection(self._host, self._port, timeout=30)
        try:
            data = None if body is None else json.dumps(body, allow_nan=False).encode()
            connection.request(method, path, data, headers)
            with connection.getresponse() as response:
                if response.status not in (200, 201, 202):
                    raise _failure(response.status)
                if (
                    response.headers.get_content_type() != mime
                    or response.getheader("Content-Encoding", "identity") != "identity"
                ):
                    raise ShellConnectionError(
                        "Unexpected server content type or encoding."
                    )
                if stream and connection.sock is not None:
                    connection.sock.settimeout(0.2)
                yield response
        except (
            OSError,
            http.client.HTTPException,
            ValueError,
            RecursionError,
            OverflowError,
        ):
            raise ShellConnectionError(
                "Connection or response failure. Reconnect and reconcile any pending operation."
            ) from None
        finally:
            connection.close()

    def json(
        self,
        method: str,
        path: str,
        *,
        body: dict[str, Any] | None = None,
        query: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        with self.response(method, path, body=body, query=query) as response:
            raw = response.read(_MAX_JSON + 1)
            if len(raw) > _MAX_JSON:
                raise ShellConnectionError("Response too large. Narrow the query.")
            result = json.loads(raw.decode("utf-8"))
            if not isinstance(result, dict):
                raise ShellConnectionError(
                    "Invalid response shape. Check server compatibility."
                )
            return result
