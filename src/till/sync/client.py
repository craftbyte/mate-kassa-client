"""The HTTP calls of the sync API (spec 2.5).

Blocking, so the worker runs them on its own thread. Every failure becomes a
`SyncError` whose text is safe to show in Diagnostics: it holds an error code
and a short detail, never the device token and never an event.
"""

from typing import Any

import httpx

PULL_LIMIT = 1000  # the most `GET /v1/events` returns per page
_DETAIL_CHARS = 200


class SyncError(Exception):
    """A request failed. `code` is the server's error code, or one of ours:

    `unreachable`, `timeout`, `unauthorized`, `bad_response`, `http_<status>`.
    """

    def __init__(self, code: str, detail: str, expected: int | None = None) -> None:
        super().__init__(f"{code}: {detail}")
        self.code = code
        self.expected = expected  # only with seq_gap: the device_seq to resend from


class ServerClient:
    def __init__(
        self,
        server_url: str,
        token: str,
        timeout_seconds: float,
        transport: httpx.BaseTransport | None = None,
    ) -> None:
        self._timeout = timeout_seconds
        self._http = httpx.Client(
            base_url=server_url.rstrip("/") + "/v1",
            headers={"Authorization": f"Bearer {token}"},
            timeout=timeout_seconds,
            transport=transport,
        )

    def close(self) -> None:
        self._http.close()

    def device_me(self) -> dict[str, Any]:
        return _json(self._send("GET", "/device/me"))

    def push(self, events: list[dict[str, Any]]) -> int:
        """Send a batch; returns the `last_device_seq` the server now holds."""
        last_device_seq = _json(self._send("POST", "/events", json={"events": events}))[
            "last_device_seq"
        ]
        if type(last_device_seq) is not int:
            raise SyncError("bad_response", "last_device_seq is not an integer")
        return last_device_seq

    def pull(self, after: int) -> dict[str, Any]:
        """One page: `{"events": [...], "has_more": bool, ...}`."""
        return _json(self._send("GET", "/events", params={"after": after, "limit": PULL_LIMIT}))

    def snapshot(self, known_version: int | None) -> dict[str, Any] | None:
        """The catalogue and settings, or None when `known_version` is still current."""
        headers = {} if known_version is None else {"If-None-Match": f'"{known_version}"'}
        response = self._send("GET", "/snapshot", headers=headers)
        return None if response.status_code == 304 else _json(response)

    def _send(self, method: str, path: str, **request: Any) -> httpx.Response:
        try:
            response = self._http.request(method, path, **request)
        except httpx.TimeoutException:
            raise SyncError("timeout", f"no answer within {self._timeout:g} s") from None
        except httpx.TransportError as exc:
            raise SyncError("unreachable", f"no connection ({type(exc).__name__})") from None
        if response.status_code in (200, 304):
            return response
        raise _error(response)


def _json(response: httpx.Response) -> dict[str, Any]:
    try:
        body = response.json()
    except ValueError:
        body = None
    if not isinstance(body, dict):
        raise SyncError("bad_response", "the answer is not a JSON object")
    return body


def _error(response: httpx.Response) -> SyncError:
    """The error of a non-2xx answer, from its `{"error", "detail"}` body when it has one."""
    status = response.status_code
    if status == 401:
        return SyncError("unauthorized", "the server refused this till's token (wrong or revoked)")
    try:
        body = response.json()
    except ValueError:
        body = None
    if not isinstance(body, dict) or not isinstance(body.get("error"), str):
        return SyncError(f"http_{status}", "the server answered with an error")
    expected = body.get("expected")
    return SyncError(
        body["error"],
        str(body.get("detail", ""))[:_DETAIL_CHARS],
        expected if type(expected) is int else None,
    )
