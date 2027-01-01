"""Shared HTTP transport for plugins: SSRF checks, redirect policy, timeouts, SSE parsing."""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import urljoin

import httpx

from ..config import Settings
from ..security import UnsafeURLError, resolve_public_upstream, strip_url_credentials, validate_url_syntax


@dataclass
class HTTPResult:
    status: int
    headers: dict[str, str] = field(default_factory=dict)
    data: Any = None
    raw: bytes = b""
    url: str = ""


class TransportError(Exception):
    def __init__(self, message: str, *, sent: bool, timeout: bool = False) -> None:
        super().__init__(message)
        self.message = message
        self.sent = sent
        self.timeout = timeout


def join_url(base: str, path: str) -> str:
    return base.rstrip("/") + "/" + path.lstrip("/")


def parse_json(raw: bytes) -> Any:
    if not raw:
        return None
    try:
        return json.loads(raw.decode("utf-8"))
    except (ValueError, UnicodeDecodeError):
        return None


def _headers_dict(response: httpx.Response) -> dict[str, str]:
    return {k.lower(): v for k, v in response.headers.items()}


class UpstreamTransport:
    def __init__(self, settings: Settings) -> None:
        self.settings = settings

    def _client(self, timeout: float) -> httpx.AsyncClient:
        return httpx.AsyncClient(
            timeout=httpx.Timeout(timeout, connect=min(10.0, timeout)),
            follow_redirects=False,
            trust_env=False,
            headers={"User-Agent": "NeoRouter/0.1", "Accept": "application/json"},
        )

    async def _checked_request(self, client: httpx.AsyncClient, method: str, url: str, allowed_hosts: list[str], **kwargs: Any) -> httpx.Request:
        try:
            request = client.build_request(method, validate_url_syntax(url), **kwargs)
            if allowed_hosts and request.url.host not in allowed_hosts:
                raise UnsafeURLError("upstream host not allowed by the plugin")
            if not self.settings.effective_allow_private_upstreams:
                if request.url.scheme != "https":
                    raise UnsafeURLError("public upstreams must use HTTPS")
                hostname = request.url.raw_host.decode("ascii")
                address = await resolve_public_upstream(str(request.url))
                # Dial the validated address, but verify TLS against the original name.
                request.extensions["sni_hostname"] = hostname
                request.url = request.url.copy_with(host=address)
            return request
        except (UnsafeURLError, httpx.InvalidURL) as exc:
            raise TransportError("upstream URL rejected by network policy", sent=False) from exc

    @staticmethod
    def _redirect(current: str, location: str, policy: str, hop: int) -> str:
        target = urljoin(current, location)
        origin = lambda url: (url.scheme, url.host, url.port or (443 if url.scheme == "https" else 80))
        try:
            if policy == "deny" or hop >= 2 or origin(httpx.URL(current)) != origin(httpx.URL(validate_url_syntax(target))):
                raise ValueError("redirect not allowed")
        except (ValueError, httpx.InvalidURL) as exc:
            raise TransportError("upstream redirect rejected by policy", sent=True) from exc
        return target

    async def request(
        self,
        method: str,
        url: str,
        *,
        headers: dict[str, str] | None = None,
        json_body: Any = None,
        form: dict[str, str] | None = None,
        params: dict[str, Any] | None = None,
        timeout: float = 30.0,
        allowed_hosts: list[str] | None = None,
        redirect_policy: str = "same_host_only",
    ) -> HTTPResult:
        allowed_hosts = allowed_hosts or []
        current = url
        async with self._client(timeout) as client:
            for hop in range(3):
                request = await self._checked_request(client, method, current, allowed_hosts, headers=headers, json=json_body, data=form, params=params if hop == 0 else None)
                try:
                    response = await client.send(request)
                except httpx.TimeoutException as exc:
                    raise TransportError("upstream request timed out", sent=True, timeout=True) from exc
                except httpx.ConnectError as exc:
                    raise TransportError("could not connect to upstream", sent=False) from exc
                except httpx.TransportError as exc:
                    raise TransportError("upstream connection failed", sent=True) from exc
                if response.status_code in (301, 302, 303, 307, 308) and "location" in response.headers:
                    current = self._redirect(current, response.headers["location"], redirect_policy, hop)
                    continue
                raw = response.content
                return HTTPResult(
                    status=response.status_code,
                    headers=_headers_dict(response),
                    data=parse_json(raw),
                    raw=raw,
                    url=strip_url_credentials(current),
                )
        raise TransportError("too many upstream redirects", sent=True)

    async def open_stream(
        self,
        method: str,
        url: str,
        *,
        headers: dict[str, str] | None = None,
        json_body: Any = None,
        timeout: float = 120.0,
        allowed_hosts: list[str] | None = None,
        redirect_policy: str = "same_host_only",
    ) -> tuple[httpx.AsyncClient, httpx.Response]:
        """Open a streaming response. Caller must close the client and response."""
        allowed_hosts = allowed_hosts or []
        current = url
        client = self._client(timeout)
        try:
            for hop in range(3):
                request = await self._checked_request(client, method, current, allowed_hosts, headers=headers, json=json_body)
                try:
                    response = await client.send(request, stream=True)
                except httpx.TimeoutException as exc:
                    raise TransportError("upstream request timed out", sent=True, timeout=True) from exc
                except httpx.ConnectError as exc:
                    raise TransportError("could not connect to upstream", sent=False) from exc
                except httpx.TransportError as exc:
                    raise TransportError("upstream connection failed", sent=True) from exc
                if response.status_code in (301, 302, 303, 307, 308) and "location" in response.headers:
                    location = response.headers["location"]
                    await response.aclose()
                    current = self._redirect(current, location, redirect_policy, hop)
                    continue
                return client, response
            raise TransportError("too many upstream redirects", sent=True)
        except BaseException:
            await client.aclose()
            raise


async def iter_sse(response: httpx.Response) -> AsyncIterator[tuple[str | None, str]]:
    """Yield (event_name, data) pairs from an SSE byte stream."""
    event: str | None = None
    data_lines: list[str] = []
    async for raw_line in response.aiter_lines():
        line = raw_line.rstrip("\r")
        if line == "":
            if data_lines:
                yield event, "\n".join(data_lines)
            event = None
            data_lines = []
            continue
        if line.startswith(":"):
            continue
        if line.startswith("event:"):
            event = line[6:].strip()
        elif line.startswith("data:"):
            data_lines.append(line[5:].lstrip())
    if data_lines:
        yield event, "\n".join(data_lines)


async def with_timeout(coro, seconds: float):  # type: ignore[no-untyped-def]
    return await asyncio.wait_for(coro, timeout=max(0.01, seconds))


def safe_error_text(result: HTTPResult, limit: int = 300) -> str:
    data = result.data
    if isinstance(data, dict):
        err = data.get("error")
        if isinstance(err, dict) and err.get("message"):
            return str(err["message"])[:limit]
        if isinstance(err, str):
            return err[:limit]
        for key in ("message", "detail", "msg"):
            if data.get(key):
                return str(data[key])[:limit]
    if result.raw:
        return result.raw.decode("utf-8", "replace")[:limit]
    return f"upstream returned HTTP {result.status}"
