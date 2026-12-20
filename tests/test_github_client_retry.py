"""Unit tests for GitHubClient transient 5xx/transport retry backoff."""

from __future__ import annotations

import httpx
import pytest

from contribeross.github_ingest import GitHubClient


def test_github_client_retries_transient_504_and_503_then_succeeds() -> None:
    attempts = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            return httpx.Response(504, text="Gateway Timeout", request=request)
        if attempts == 2:
            return httpx.Response(
                503,
                text="Service Unavailable",
                headers={"Retry-After": "3"},
                request=request,
            )
        return httpx.Response(200, json={"name": "pyproject.toml"}, request=request)

    sleeps: list[float] = []
    client = GitHubClient(max_retries=3, backoff_seconds=1.0, sleep_fn=sleeps.append)
    client._client = httpx.Client(
        base_url="https://api.github.com",
        transport=httpx.MockTransport(handler),
    )
    try:
        data = client.get_json("/repos/rctruta/ai-sec-gate/contents/pyproject.toml")
    finally:
        client.close()

    assert data == {"name": "pyproject.toml"}
    assert attempts == 3
    assert sleeps == [1.0, 3.0]


def test_github_client_returns_none_on_404_and_does_not_retry_403() -> None:
    calls: list[int] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if "missing" in str(request.url):
            calls.append(404)
            return httpx.Response(404, request=request)
        calls.append(403)
        return httpx.Response(403, text="Forbidden", request=request)

    sleeps: list[float] = []
    client = GitHubClient(max_retries=3, backoff_seconds=1.0, sleep_fn=sleeps.append)
    client._client = httpx.Client(
        base_url="https://api.github.com",
        transport=httpx.MockTransport(handler),
    )
    try:
        assert client.get_json("/repos/rctruta/ai-sec-gate/contents/missing") is None
        with pytest.raises(httpx.HTTPStatusError):
            client.get_json("/repos/rctruta/ai-sec-gate/contents/forbidden")
    finally:
        client.close()

    assert calls == [404, 403]
    assert sleeps == []


def test_github_client_raises_after_exhausting_retries_on_persistent_504() -> None:
    calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        return httpx.Response(504, text="Gateway Timeout", request=request)

    sleeps: list[float] = []
    client = GitHubClient(max_retries=2, backoff_seconds=0.5, sleep_fn=sleeps.append)
    client._client = httpx.Client(
        base_url="https://api.github.com",
        transport=httpx.MockTransport(handler),
    )
    try:
        with pytest.raises(httpx.HTTPStatusError) as exc_info:
            client.get_json("/repos/rctruta/ai-sec-gate/contents/pyproject.toml")
    finally:
        client.close()

    assert exc_info.value.response.status_code == 504
    assert calls == 3
    assert sleeps == [0.5, 1.0]
