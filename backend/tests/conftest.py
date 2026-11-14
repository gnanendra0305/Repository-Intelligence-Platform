"""
Pytest configuration and global test fixtures.
Ensures cache isolation across test cases and provides shared GitHub mock transport.
"""

from typing import Any, Dict, List, Optional
import httpx
import pytest

from backend.app.services.cache_service import cache_service
from backend.app.services import github_service as github_service_module
from backend.app.services import mining_service as mining_service_module


@pytest.fixture(autouse=True)
def reset_cache_state():
    """Ensure in-memory cache is pristine before and after each test."""
    cache_service.clear()
    yield
    cache_service.clear()


REPO_JSON = {
    "name": "hello",
    "full_name": "octo/hello",
    "description": "Test repository",
    "stargazers_count": 10,
    "forks_count": 2,
    "language": "Python",
    "created_at": "2020-01-01T00:00:00Z",
    "updated_at": "2024-01-01T00:00:00Z",
    "open_issues_count": 3,
    "default_branch": "main",
    "archived": False,
    "owner": {"login": "octo", "avatar_url": "https://example.test/octo.png"},
    "html_url": "https://github.com/octo/hello",
    "license": {"spdx_id": "MIT", "name": "MIT License"},
    "topics": ["oss"],
    "watchers_count": 10,
    "size": 42,
}

RATE_OK = {
    "X-RateLimit-Limit": "5000",
    "X-RateLimit-Remaining": "4990",
    "X-RateLimit-Reset": "2000000000",
    "X-RateLimit-Used": "10",
}


def _json_response(payload: Any, status_code: int = 200, headers: Optional[Dict[str, str]] = None) -> httpx.Response:
    merged = dict(RATE_OK)
    if headers:
        merged.update(headers)
    return httpx.Response(status_code, json=payload, headers=merged)


class GitHubMock:
    """Configurable GitHub REST mock used via httpx.MockTransport."""

    def __init__(self):
        self.requests: List[httpx.Request] = []
        self.pr_pages: Dict[int, List[Dict[str, Any]]] = {
            1: [
                {
                    "id": 101,
                    "number": 1,
                    "title": "Open PR",
                    "state": "open",
                    "created_at": "2024-01-01T00:00:00Z",
                    "updated_at": "2024-01-02T00:00:00Z",
                    "closed_at": None,
                    "merged_at": None,
                    "user": {"login": "alice"},
                    "draft": False,
                    "html_url": "https://github.com/octo/hello/pull/1",
                }
            ]
        }
        self.issue_pages: Dict[int, List[Dict[str, Any]]] = {
            1: [
                {
                    "id": 201,
                    "number": 10,
                    "title": "Real issue",
                    "state": "open",
                    "created_at": "2024-01-03T00:00:00Z",
                    "updated_at": "2024-01-03T00:00:00Z",
                    "closed_at": None,
                    "user": {"login": "bob"},
                    "comments": 2,
                    "labels": [{"name": "bug"}],
                    "html_url": "https://github.com/octo/hello/issues/10",
                },
                {
                    "id": 202,
                    "number": 11,
                    "title": "This is actually a PR",
                    "state": "open",
                    "created_at": "2024-01-04T00:00:00Z",
                    "pull_request": {"url": "https://api.github.com/repos/octo/hello/pulls/2"},
                    "user": {"login": "carol"},
                    "comments": 0,
                    "labels": [],
                    "html_url": "https://github.com/octo/hello/pull/2",
                },
            ]
        }
        self.commit_pages: Dict[int, List[Dict[str, Any]]] = {
            1: [
                {
                    "sha": "aaa111",
                    "commit": {
                        "message": "first commit\n\nbody",
                        "author": {"name": "Alice", "email": "a@example.test", "date": "2024-01-01T00:00:00Z"},
                        "committer": {"date": "2024-01-01T00:00:00Z"},
                    },
                    "author": {"login": "alice"},
                    "html_url": "https://github.com/octo/hello/commit/aaa111",
                }
            ]
        }
        self.contributor_pages: Dict[int, List[Dict[str, Any]]] = {
            1: [
                {
                    "id": 1,
                    "login": "alice",
                    "avatar_url": "https://example.test/a.png",
                    "contributions": 7,
                    "html_url": "https://github.com/alice",
                    "type": "User",
                }
            ]
        }
        self.repo_status = 200
        self.rate_limit_on_pr_page = None
        self.issue_status = 200
        self.captured_auth: List[str] = []

    def handler(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        auth = request.headers.get("Authorization")
        if auth:
            self.captured_auth.append(auth)

        url = str(request.url)
        if "/pulls" in url:
            if self.rate_limit_on_pr_page and len(self.requests) >= self.rate_limit_on_pr_page:
                return httpx.Response(
                    403,
                    json={"message": "API rate limit exceeded"},
                    headers={"X-RateLimit-Remaining": "0", "X-RateLimit-Limit": "60"},
                    request=request,
                )
            return _json_response(self.pr_pages.get(1, []), 200)
        elif "/issues" in url:
            if self.issue_status != 200:
                return httpx.Response(self.issue_status, json={"message": "Issue endpoint error"}, headers=RATE_OK, request=request)
            return _json_response(self.issue_pages.get(1, []), 200)
        elif "/commits" in url:
            return _json_response(self.commit_pages.get(1, []), 200)
        elif "/contributors" in url:
            return _json_response(self.contributor_pages.get(1, []), 200)
        elif "/repos/octo/hello" in url:
            if self.repo_status == 404:
                return httpx.Response(404, json={"message": "Not Found"}, headers=RATE_OK, request=request)
            if self.repo_status == 429:
                return httpx.Response(
                    429,
                    json={"message": "rate limit"},
                    headers={
                        "X-RateLimit-Remaining": "0",
                        "X-RateLimit-Limit": "60",
                        "X-RateLimit-Reset": "2000000000",
                        "Retry-After": "90",
                    },
                    request=request,
                )
            return _json_response(REPO_JSON, 200)

        return httpx.Response(404, json={"message": "Not Found"}, headers=RATE_OK, request=request)


@pytest.fixture
def github_mock(monkeypatch):
    mock = GitHubMock()
    transport = httpx.MockTransport(mock.handler)
    original = httpx.AsyncClient

    def factory(*args, **kwargs):
        kwargs = dict(kwargs)
        kwargs["transport"] = transport
        kwargs.setdefault("base_url", "https://api.github.com")
        return original(*args, **kwargs)

    monkeypatch.setattr(httpx, "AsyncClient", factory)
    monkeypatch.setattr(github_service_module, "httpx", httpx)
    monkeypatch.setattr(mining_service_module, "httpx", httpx)
    return mock
