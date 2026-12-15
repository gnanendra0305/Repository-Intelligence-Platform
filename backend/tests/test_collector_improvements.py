"""
Unit and Integration Tests for M2.1: Collector Improvements
Covers:
1. Cache Engine: hit/miss, TTL expiration, collision-resistant keys, capacity eviction, failure resilience.
2. Incremental Collection: 'since' timestamp filtering, duplicate prevention, merge diagnostics.
3. API Budget Tracking: Requests = Repositories × Endpoints × Pages, rate-limit capture, GraphQL point cost.
4. REST Collector End-to-End: cache hits, incremental merge, budget diagnostics.
5. GraphQL Collector End-to-End: caching, incremental sync, point cost tracking.
6. Collector Management API Endpoints: cache stats, cache clear, budget calculation.
"""

import time
import pytest
from unittest.mock import AsyncMock, MagicMock
from fastapi.testclient import TestClient
import httpx

from backend.app.main import app
from backend.app.config import settings
from backend.app.services.cache_service import GitHubAPICacheService, cache_service
from backend.app.services.budget_service import APIBudgetTracker, budget_service
from backend.app.services.mining_service import mining_service, _parse_iso_datetime
from backend.app.services.graphql_service import GitHubGraphQLService, graphql_service
from backend.app.schemas.repository import RepositoryInfo
from backend.app.schemas.mining import (
    PullRequestRecord,
    IssueRecord,
    CommitRecord,
    ContributorRecord,
    RepositoryMiningData,
    RepositoryMiningRequest,
)
from backend.app.schemas.graphql_mining import GraphQLMiningRequest
from backend.tests.test_mining import GitHubMock, _json_response

client = TestClient(app)


# =====================================================================
# 1. Cache Service Unit Tests
# =====================================================================

def test_cache_key_generation_and_isolation():
    """Verify keys isolate repositories, operations, and parameters without collision."""
    cs = GitHubAPICacheService()
    
    key1 = cs.generate_key("rest", "fastapi/fastapi", "commits", {"page": 1, "per_page": 50})
    key2 = cs.generate_key("rest", "fastapi/fastapi", "commits", {"page": 2, "per_page": 50})
    key3 = cs.generate_key("rest", "pallets/flask", "commits", {"page": 1, "per_page": 50})
    key4 = cs.generate_key("rest", "fastapi/fastapi", "pulls", {"page": 1, "per_page": 50})
    key_graphql = cs.generate_key("graphql", "fastapi/fastapi", "repository")

    assert key1 != key2, "Different page numbers must produce different cache keys"
    assert key1 != key3, "Different repositories must produce different cache keys"
    assert key1 != key4, "Different operations must produce different cache keys"
    assert key1 != key_graphql, "REST and GraphQL keys must not collide"
    assert "fastapi/fastapi" in key1


def test_cache_hit_and_miss_lifecycle():
    """Verify standard set, get hit, and get miss behavior."""
    cs = GitHubAPICacheService(enabled=True, default_ttl=60)
    
    key = "test:repo:resource"
    assert cs.get(key) is None
    stats_after_miss = cs.get_stats()
    assert stats_after_miss["misses"] == 1
    assert stats_after_miss["hits"] == 0

    assert cs.set(key, {"data": "payload_val"}, ttl_seconds=10) is True
    cached_val = cs.get(key)
    assert cached_val == {"data": "payload_val"}
    stats_after_hit = cs.get_stats()
    assert stats_after_hit["hits"] == 1


def test_cache_expiration_ttl():
    """Verify that cached entries expire after TTL elapses."""
    cs = GitHubAPICacheService(enabled=True, default_ttl=1)
    key = "test:expire:key"
    
    cs.set(key, "temp_value", ttl_seconds=1)
    assert cs.get(key) == "temp_value"

    # Sleep past expiration
    time.sleep(1.05)
    assert cs.get(key) is None
    assert cs.get_stats()["total_entries"] == 0


def test_cache_capacity_eviction():
    """Verify LRU/oldest eviction when cache reaches maximum entries."""
    cs = GitHubAPICacheService(enabled=True, default_ttl=100, max_entries=3)
    
    cs.set("key1", "val1")
    time.sleep(0.01)
    cs.set("key2", "val2")
    time.sleep(0.01)
    cs.set("key3", "val3")
    assert cs.get_stats()["total_entries"] == 3

    # Add 4th entry; key1 should be evicted as oldest
    time.sleep(0.01)
    cs.set("key4", "val4")
    assert cs.get_stats()["total_entries"] <= 3
    assert cs.get("key1") is None
    assert cs.get("key4") == "val4"
    assert cs.get_stats()["evictions"] >= 1


def test_cache_invalidate_repository():
    """Verify targeted repository invalidation cleans only matching entries."""
    cs = GitHubAPICacheService(enabled=True, default_ttl=100)
    
    k1 = cs.generate_key("rest", "ownerA/repo1", "metadata")
    k2 = cs.generate_key("rest", "ownerA/repo1", "commits")
    k3 = cs.generate_key("rest", "ownerB/repo2", "metadata")

    cs.set(k1, "data1")
    cs.set(k2, "data2")
    cs.set(k3, "data3")
    assert cs.get_stats()["total_entries"] == 3

    deleted_count = cs.invalidate_repository("ownerA/repo1")
    assert deleted_count == 2
    assert cs.get(k1) is None
    assert cs.get(k2) is None
    assert cs.get(k3) == "data3"


def test_cache_safe_failure_resilience():
    """Verify that internal cache failures do not raise exceptions."""
    cs = GitHubAPICacheService(enabled=True)

    class BrokenLock:
        def __enter__(self):
            raise RuntimeError("Lock/memory failure")

        def __exit__(self, exc_type, exc_val, exc_tb):
            pass

    cs._lock = BrokenLock()
    # Must not raise RuntimeError
    result = cs.get("any_key")
    assert result is None
    assert cs.set("any_key", "val") is False


# =====================================================================
# 2. API Budget Tracking Unit Tests
# =====================================================================

def test_api_budget_formula_calculation():
    """Verify budget calculation follows: Requests = Repositories × Endpoints × Pages."""
    # Test formula utility
    estimated = budget_service.estimate_request_budget(
        repositories=2, endpoints=5, pages_per_endpoint=3
    )
    assert estimated == 30  # 2 * 5 * 3

    # Test tracker instance (2 repos × 3 endpoints × avg 2 pages/endpoint = 12)
    tracker = APIBudgetTracker(repositories_count=2)
    tracker.record_endpoint_call("commits", pages=3, from_cache=False)
    tracker.record_endpoint_call("pull_requests", pages=2, from_cache=False)
    tracker.record_endpoint_call("metadata", pages=1, from_cache=True)
    tracker.update_rate_limit(remaining=4850, limit=5000, reset_str="2026-11-15 00:00:00 UTC")

    diag = tracker.calculate_budget()
    assert diag.repositories_count == 2
    assert diag.endpoints_called == 3
    assert diag.pages_requested == 6  # 3 + 2 + 1 summed across endpoints
    # Formula: 2 repos * 3 endpoints * (6/3 = 2 avg pages/endpoint) = 12
    assert diag.calculated_requests == 12
    assert diag.actual_requests_executed == 5
    assert diag.cached_requests_avoided == 1
    assert diag.rate_limit_remaining == 4850
    assert "Requests (12) = Repositories (2) × Endpoints (3) × Pages/Endpoint (2)" in diag.formula_explanation

    # Worked 1-repo example: 1 repo × 5 endpoints × 3 pages/endpoint = 15
    t_worked = APIBudgetTracker(repositories_count=1)
    for ep in ["metadata", "pull_requests", "issues", "commits", "contributors"]:
        t_worked.record_endpoint_call(ep, pages=3, from_cache=False)
    worked_diag = t_worked.calculate_budget()
    assert worked_diag.calculated_requests == 15
    assert worked_diag.actual_requests_executed == 15

    # Zero pages on failed endpoint must not inflate executed HTTP request count
    t_zero = APIBudgetTracker(repositories_count=1)
    t_zero.record_endpoint_call("pull_requests", pages=0, from_cache=False)
    zero_diag = t_zero.calculate_budget()
    assert zero_diag.actual_requests_executed == 0
    assert zero_diag.calculated_requests == 0


def test_graphql_cost_tracking():
    """Verify GraphQL point costs are tracked in budget diagnostics."""
    tracker = APIBudgetTracker(repositories_count=1)
    tracker.record_endpoint_call("graphql", pages=1, from_cache=False, graphql_cost=2)
    tracker.record_endpoint_call("graphql", pages=1, from_cache=False, graphql_cost=3)

    diag = tracker.calculate_budget()
    assert diag.graphql_cost_total == 5
    assert diag.actual_requests_executed == 2


# =====================================================================
# 3. Incremental Data Collection & Deduplication Tests
# =====================================================================

def test_incremental_merge_and_deduplication():
    """Verify that merging existing and incoming datasets avoids duplicates and preserves records."""
    existing_repo = RepositoryInfo(
        name="hello",
        full_name="octo/hello",
        stars=10,
        forks=2,
        open_issues_count=1,
        default_branch="main",
        is_archived=False,
        html_url="https://github.com/octo/hello",
        owner="octo",
        created_at="2020-01-01T00:00:00Z",
        last_updated_at="2024-01-01T00:00:00Z",
        fetched_at="2024-01-01T00:00:00Z",
    )
    existing_data = RepositoryMiningData(
        repository=existing_repo,
        pull_requests=[
            PullRequestRecord(
                id=1, number=1, title="Old PR 1", state="open", created_at="2024-01-01T00:00:00Z"
            ),
            PullRequestRecord(
                id=2, number=2, title="Old PR 2", state="open", created_at="2024-01-02T00:00:00Z"
            ),
        ],
        issues=[
            IssueRecord(
                id=10, number=10, title="Existing Issue 10", state="open", created_at="2024-01-01T00:00:00Z"
            )
        ],
        commits=[
            CommitRecord(sha="sha111", message="Commit 1", committer_date="2024-01-01T00:00:00Z")
        ],
        contributors=[
            ContributorRecord(id=1, login="alice", contributions_count=5)
        ],
    )

    # Incoming contains: PR 2 (updated to closed), PR 3 (brand new), Issue 11 (new), Commit sha111 (duplicate), Commit sha222 (new)
    incoming_data = RepositoryMiningData(
        repository=existing_repo,
        pull_requests=[
            PullRequestRecord(
                id=2, number=2, title="Updated PR 2", state="closed", created_at="2024-01-02T00:00:00Z"
            ),
            PullRequestRecord(
                id=3, number=3, title="New PR 3", state="open", created_at="2024-01-05T00:00:00Z"
            ),
        ],
        issues=[
            IssueRecord(
                id=11, number=11, title="New Issue 11", state="open", created_at="2024-01-05T00:00:00Z"
            )
        ],
        commits=[
            CommitRecord(sha="sha111", message="Commit 1", committer_date="2024-01-01T00:00:00Z"),
            CommitRecord(sha="sha222", message="Commit 2", committer_date="2024-01-05T00:00:00Z"),
        ],
        contributors=[
            ContributorRecord(id=1, login="alice", contributions_count=10),
            ContributorRecord(id=2, login="bob", contributions_count=3),
        ],
    )

    merged, diag = mining_service.merge_mining_data(
        existing=existing_data,
        incoming=incoming_data,
        since_timestamp="2024-01-03T00:00:00Z",
    )

    assert diag.is_incremental is True
    assert diag.since_timestamp == "2024-01-03T00:00:00Z"

    # PRs: PR 1 retained, PR 2 updated, PR 3 added = 3 unique PRs
    assert len(merged.pull_requests) == 3
    pr_dict = {pr.number: pr for pr in merged.pull_requests}
    assert pr_dict[2].state == "closed"
    assert pr_dict[2].title == "Updated PR 2"
    assert pr_dict[1].title == "Old PR 1"
    assert pr_dict[3].title == "New PR 3"

    # Issues: Issue 10 retained, Issue 11 added = 2 unique issues
    assert len(merged.issues) == 2
    assert {i.number for i in merged.issues} == {10, 11}

    # Commits: sha111 not duplicated, sha222 added = 2 unique commits
    assert len(merged.commits) == 2
    assert {c.sha for c in merged.commits} == {"sha111", "sha222"}

    # Contributors: alice updated, bob added = 2 unique contributors
    assert len(merged.contributors) == 2
    contrib_dict = {c.login: c for c in merged.contributors}
    assert contrib_dict["alice"].contributions_count == 10
    assert contrib_dict["bob"].contributions_count == 3

    assert diag.records_retained > 0
    assert diag.records_updated > 0
    assert diag.records_added > 0


# =====================================================================
# 4. REST Collector End-to-End Tests
# =====================================================================

@pytest.mark.asyncio
async def test_rest_collector_caching_and_budget(github_mock):
    """Verify that consecutive REST mining requests use cache and track avoided requests."""
    req = RepositoryMiningRequest(
        url="octo/hello",
        categories=["metadata", "pull_requests"],
        use_cache=True,
    )

    # 1. First collection: Cache Miss
    result1 = await mining_service.mine_repository(req)
    assert result1.success is True
    assert result1.metadata.cache_hit is False
    assert result1.metadata.cached_requests_avoided == 0
    assert result1.metadata.api_budget.actual_requests_executed > 0

    # 2. Second collection with identical parameters: Cache Hit
    result2 = await mining_service.mine_repository(req)
    assert result2.success is True
    assert result2.metadata.cache_hit is True
    assert result2.metadata.cached_requests_avoided > 0
    assert result2.metadata.api_budget.actual_requests_executed == 0


@pytest.mark.asyncio
async def test_rest_collector_incremental_filtering(github_mock):
    """Verify incremental sync using 'since' timestamp with mocked API."""
    github_mock.pr_pages = {
        1: [
            {"id": 1, "number": 1, "title": "Old PR", "state": "closed", "created_at": "2023-01-01T00:00:00Z", "user": {}},
            {"id": 2, "number": 2, "title": "New PR", "state": "open", "created_at": "2024-06-01T00:00:00Z", "user": {}},
        ]
    }

    req = RepositoryMiningRequest(
        url="octo/hello",
        categories=["metadata", "pull_requests"],
        since="2024-01-01T00:00:00Z",
        use_cache=False,
    )

    result = await mining_service.mine_repository(req)
    assert result.success is True
    assert result.metadata.incremental_sync.is_incremental is True
    assert result.metadata.incremental_sync.since_timestamp == "2024-01-01T00:00:00Z"
    
    # Only PR #2 should be retained since PR #1 is from 2023
    assert len(result.data.pull_requests) == 1
    assert result.data.pull_requests[0].number == 2


# =====================================================================
# 5. GraphQL Collector End-to-End Tests
# =====================================================================

@pytest.mark.asyncio
async def test_graphql_collector_caching_and_budget():
    """Verify GraphQL collector caching, query cost tracking, and budget diagnostics."""
    mock_response = {
        "data": {
            "rateLimit": {
                "limit": 5000,
                "cost": 2,
                "remaining": 4975,
                "resetAt": "2026-11-15T00:00:00Z",
            },
            "repository": {
                "name": "cached-gql-repo",
                "nameWithOwner": "octo/cached-gql-repo",
                "stargazerCount": 50,
                "forkCount": 10,
                "isArchived": False,
                "createdAt": "2023-01-01T00:00:00Z",
                "updatedAt": "2024-01-01T00:00:00Z",
                "pullRequests": {
                    "nodes": [
                        {
                            "number": 10,
                            "title": "GQL PR",
                            "state": "OPEN",
                            "merged": False,
                            "createdAt": "2024-01-01T00:00:00Z",
                            "author": {"login": "dev1"},
                        }
                    ]
                },
                "issues": {"nodes": []},
                "defaultBranchRef": {
                    "name": "main",
                    "target": {"history": {"nodes": []}},
                },
                "mentionableUsers": {"nodes": []},
            },
        }
    }

    service = GitHubGraphQLService()
    mock_client = AsyncMock(spec=httpx.AsyncClient)
    mock_http_resp = MagicMock(spec=httpx.Response)
    mock_http_resp.status_code = 200
    mock_http_resp.json.return_value = mock_response
    mock_client.post.return_value = mock_http_resp

    req = GraphQLMiningRequest(url="https://github.com/octo/cached-gql-repo", use_cache=True)

    # 1. First run: network call, cache populated
    res1 = await service.mine_repository(req, client=mock_client)
    assert res1.success is True
    assert res1.metadata.cache_hit is False
    assert res1.metadata.api_budget.actual_requests_executed == 1
    assert res1.metadata.api_budget.graphql_cost_total == 2
    assert mock_client.post.call_count == 1

    # 2. Second run: cache hit, no network call
    res2 = await service.mine_repository(req, client=mock_client)
    assert res2.success is True
    assert res2.metadata.cache_hit is True
    assert res2.metadata.cached_requests_avoided == 1
    assert res2.metadata.api_budget.actual_requests_executed == 0
    # Call count should not have increased
    assert mock_client.post.call_count == 1


# =====================================================================
# 6. Management API Endpoints Tests
# =====================================================================

def test_collector_cache_management_endpoints():
    """Verify GET and DELETE /api/collector/cache endpoints."""
    # Seed cache
    cache_service.set("manual:test:key", {"value": 123})
    
    # GET /api/collector/cache
    get_res = client.get("/api/collector/cache")
    assert get_res.status_code == 200
    data = get_res.json()["data"]
    assert data["enabled"] is True
    assert data["total_entries"] >= 1

    # DELETE /api/collector/cache
    del_res = client.delete("/api/collector/cache")
    assert del_res.status_code == 200
    assert del_res.json()["success"] is True

    # Confirm cache is now empty
    get_res2 = client.get("/api/collector/cache")
    assert get_res2.json()["data"]["total_entries"] == 0


def test_collector_budget_endpoint():
    """Verify GET /api/collector/budget returns formula: Repositories × Endpoints × Pages."""
    res = client.get("/api/collector/budget?repositories=3&endpoints=4&pages=5")
    assert res.status_code == 200
    body = res.json()
    assert body["success"] is True
    assert body["calculated_requests"] == 60  # 3 * 4 * 5
    assert body["formula"] == "Requests = Repositories × Endpoints × Pages"


# =====================================================================
# 7. M2.1 Extended Pagination, Auth, Rate-Limit & Isolation Tests
# =====================================================================

@pytest.mark.asyncio
async def test_rest_collector_multi_page_pagination():
    """Verify REST collector follows Link rel='next' headers across multiple pages."""
    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        headers = {
            "X-RateLimit-Remaining": "4990",
            "X-RateLimit-Limit": "5000",
            "X-RateLimit-Reset": "1763164800",
        }
        if "/pulls" in url:
            page = int(request.url.params.get("page", "1"))
            if page == 1:
                headers["Link"] = '<https://api.github.com/repos/octo/hello/pulls?page=2&per_page=1>; rel="next"'
                return httpx.Response(200, json=[
                    {"id": 101, "number": 1, "title": "PR Page 1", "state": "closed", "created_at": "2024-01-01T00:00:00Z", "user": {"login": "u1"}},
                ], headers=headers, request=request)
            if page == 2:
                headers["Link"] = '<https://api.github.com/repos/octo/hello/pulls?page=3&per_page=1>; rel="next"'
                return httpx.Response(200, json=[
                    {"id": 102, "number": 2, "title": "PR Page 2", "state": "open", "created_at": "2024-02-01T00:00:00Z", "user": {"login": "u2"}},
                ], headers=headers, request=request)
            return httpx.Response(200, json=[
                {"id": 103, "number": 3, "title": "PR Page 3", "state": "open", "created_at": "2024-03-01T00:00:00Z", "user": {"login": "u3"}},
            ], headers=headers, request=request)

        return httpx.Response(200, json={
            "name": "hello",
            "full_name": "octo/hello",
            "stargazers_count": 10,
            "forks_count": 2,
            "created_at": "2023-01-01T00:00:00Z",
            "updated_at": "2024-03-01T00:00:00Z",
            "default_branch": "main",
            "owner": {"login": "octo"},
        }, headers=headers, request=request)

    req = RepositoryMiningRequest(
        url="octo/hello",
        categories=["metadata", "pull_requests"],
        per_page=1,
        max_pages_per_category=5,
        use_cache=False,
    )
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as mock_client:
        result = await mining_service.mine_repository(req, client=mock_client)

    assert result.success is True
    assert result.metadata.categories["pull_requests"].pages_fetched == 3
    assert result.metadata.categories["pull_requests"].has_more is False
    assert [p.number for p in result.data.pull_requests] == [1, 2, 3]
    assert result.metadata.api_budget.actual_requests_executed == 4  # 1 metadata + 3 PR pages


@pytest.mark.asyncio
async def test_rest_collector_incremental_issues_and_commits_no_duplicates(github_mock):
    """Verify REST incremental sync filters older issues/commits and prevents duplicate records."""
    github_mock.issue_pages = {
        1: [
            {"id": 201, "number": 10, "title": "Old Issue", "state": "closed", "created_at": "2023-01-01T00:00:00Z", "updated_at": "2023-01-02T00:00:00Z", "user": {}, "labels": [], "comments": 0},
            {"id": 202, "number": 11, "title": "New Issue", "state": "open", "created_at": "2024-06-01T00:00:00Z", "updated_at": "2024-06-02T00:00:00Z", "user": {}, "labels": [], "comments": 1},
        ]
    }
    github_mock.commit_pages = {
        1: [
            {"sha": "oldsha", "commit": {"message": "old", "author": {"date": "2023-05-01T00:00:00Z"}, "committer": {"date": "2023-05-01T00:00:00Z"}}, "author": {}},
            {"sha": "newsha", "commit": {"message": "new", "author": {"date": "2024-06-05T00:00:00Z"}, "committer": {"date": "2024-06-05T00:00:00Z"}}, "author": {}},
        ]
    }

    existing = RepositoryMiningData(
        issues=[
            IssueRecord(id=202, number=11, title="New Issue Old Title", state="open", created_at="2024-06-01T00:00:00Z"),
        ],
        commits=[
            CommitRecord(sha="newsha", message="new"),
        ],
    )

    req = RepositoryMiningRequest(
        url="octo/hello",
        categories=["issues", "commits"],
        since="2024-01-01T00:00:00Z",
        existing_data=existing,
        use_cache=False,
    )
    result = await mining_service.mine_repository(req)
    assert result.success is True
    # Only issue #11 (updated) and newsha (already existing) kept; old 2023 items filtered out
    assert len(result.data.issues) == 1
    assert result.data.issues[0].title == "New Issue"
    assert len(result.data.commits) == 1
    assert result.metadata.incremental_sync.is_incremental is True
    assert result.metadata.incremental_sync.records_updated == 1


@pytest.mark.asyncio
async def test_graphql_cursor_pagination_and_max_caps():
    """Verify GraphQL collector iterates cursors across pages, sums costs, and caches all pages."""
    page1 = {
        "data": {
            "rateLimit": {"limit": 5000, "cost": 2, "remaining": 4998, "resetAt": "2026-11-15T00:00:00Z"},
            "repository": {
                "name": "multi-page",
                "nameWithOwner": "octo/multi-page",
                "stargazerCount": 100,
                "forkCount": 20,
                "isArchived": False,
                "createdAt": "2023-01-01T00:00:00Z",
                "updatedAt": "2024-01-01T00:00:00Z",
                "pullRequests": {
                    "pageInfo": {"hasNextPage": True, "endCursor": "pr_c1"},
                    "nodes": [
                        {"number": 10, "title": "PR 10", "state": "OPEN", "merged": False, "createdAt": "2024-03-01T00:00:00Z", "author": {"login": "a"}},
                        {"number": 9, "title": "PR 9", "state": "MERGED", "merged": True, "createdAt": "2024-02-15T00:00:00Z", "author": {"login": "b"}},
                    ],
                },
                "issues": {
                    "pageInfo": {"hasNextPage": False, "endCursor": None},
                    "nodes": [
                        {"number": 1, "title": "Issue 1", "state": "OPEN", "createdAt": "2024-01-01T00:00:00Z", "labels": {"nodes": []}},
                    ],
                },
                "defaultBranchRef": {
                    "name": "main",
                    "target": {
                        "history": {
                            "pageInfo": {"hasNextPage": True, "endCursor": "commit_c1"},
                            "nodes": [
                                {"oid": "sha1", "messageHeadline": "c1", "committedDate": "2024-03-01T00:00:00Z", "author": {"name": "a"}},
                            ],
                        }
                    },
                },
                "mentionableUsers": {"nodes": [{"login": "a", "avatarUrl": "https://ex/a.png"}]},
            },
        }
    }
    page2 = {
        "data": {
            "rateLimit": {"limit": 5000, "cost": 3, "remaining": 4995, "resetAt": "2026-11-15T00:00:00Z"},
            "repository": {
                "name": "multi-page",
                "nameWithOwner": "octo/multi-page",
                "stargazerCount": 100,
                "forkCount": 20,
                "isArchived": False,
                "createdAt": "2023-01-01T00:00:00Z",
                "updatedAt": "2024-01-01T00:00:00Z",
                "pullRequests": {
                    "pageInfo": {"hasNextPage": False, "endCursor": "pr_c2"},
                    "nodes": [
                        {"number": 8, "title": "PR 8", "state": "CLOSED", "merged": False, "createdAt": "2024-02-01T00:00:00Z", "author": {"login": "c"}},
                        {"number": 7, "title": "PR 7 (should be capped by max_prs=3)", "state": "OPEN", "merged": False, "createdAt": "2024-01-20T00:00:00Z", "author": {"login": "d"}},
                    ],
                },
                "issues": {
                    "pageInfo": {"hasNextPage": False, "endCursor": None},
                    "nodes": [
                        {"number": 1, "title": "Issue 1", "state": "OPEN", "createdAt": "2024-01-01T00:00:00Z", "labels": {"nodes": []}},
                    ],
                },
                "defaultBranchRef": {
                    "name": "main",
                    "target": {
                        "history": {
                            "pageInfo": {"hasNextPage": False, "endCursor": "commit_c2"},
                            "nodes": [
                                {"oid": "sha2", "messageHeadline": "c2", "committedDate": "2024-02-01T00:00:00Z", "author": {"name": "b"}},
                            ],
                        }
                    },
                },
                "mentionableUsers": {"nodes": [{"login": "a", "avatarUrl": "https://ex/a.png"}]},
            },
        }
    }

    service = GitHubGraphQLService()
    mock_client = AsyncMock(spec=httpx.AsyncClient)
    resp1 = MagicMock(spec=httpx.Response, status_code=200)
    resp1.json.return_value = page1
    resp2 = MagicMock(spec=httpx.Response, status_code=200)
    resp2.json.return_value = page2
    mock_client.post.side_effect = [resp1, resp2]

    req = GraphQLMiningRequest(
        url="octo/multi-page",
        max_prs=3,
        max_issues=10,
        max_commits=10,
        use_cache=True,
    )
    res1 = await service.mine_repository(req, client=mock_client)

    assert res1.success is True
    assert res1.metadata.pages_fetched == 2
    assert res1.metadata.rate_limit.cost == 5  # 2 + 3 accumulated
    assert res1.metadata.rate_limit.remaining == 4995
    assert [p.number for p in res1.data.pull_requests] == [10, 9, 8]  # max_prs=3 enforced
    assert [c.sha for c in res1.data.commits] == ["sha1", "sha2"]
    assert len(res1.data.issues) == 1  # No duplicate issue from page 2
    assert res1.metadata.api_budget.actual_requests_executed == 2

    # Verify page 2 sent the cursors returned by page 1
    second_call_vars = mock_client.post.call_args_list[1].kwargs["json"]["variables"]
    assert second_call_vars["prCursor"] == "pr_c1"
    assert second_call_vars["issueCursor"] is None
    assert second_call_vars["commitCursor"] == "commit_c1"

    # Second identical call hits multi-page cache with zero HTTP calls
    res2 = await service.mine_repository(req, client=mock_client)
    assert mock_client.post.call_count == 2
    assert res2.metadata.cache_hit is True
    assert res2.metadata.cached_requests_avoided == 2
    assert res2.metadata.api_budget.actual_requests_executed == 0
    assert [p.number for p in res2.data.pull_requests] == [10, 9, 8]


@pytest.mark.asyncio
async def test_graphql_cache_key_isolation_by_params():
    """Verify different GraphQL query parameters (max_prs, since) do not share cached responses."""
    sample_payload = {
        "data": {
            "rateLimit": {"limit": 5000, "cost": 1, "remaining": 4999, "resetAt": "2026-11-15T00:00:00Z"},
            "repository": {
                "name": "iso",
                "nameWithOwner": "octo/iso",
                "stargazerCount": 1,
                "forkCount": 0,
                "isArchived": False,
                "createdAt": "2023-01-01T00:00:00Z",
                "updatedAt": "2024-01-01T00:00:00Z",
                "pullRequests": {"pageInfo": {"hasNextPage": False, "endCursor": None}, "nodes": []},
                "issues": {"pageInfo": {"hasNextPage": False, "endCursor": None}, "nodes": []},
                "defaultBranchRef": {"name": "main", "target": {"history": {"pageInfo": {"hasNextPage": False, "endCursor": None}, "nodes": []}}},
                "mentionableUsers": {"nodes": []},
            },
        }
    }
    service = GitHubGraphQLService()
    mock_client = AsyncMock(spec=httpx.AsyncClient)
    resp = MagicMock(spec=httpx.Response, status_code=200)
    resp.json.return_value = sample_payload
    mock_client.post.return_value = resp

    r1 = await service.mine_repository(GraphQLMiningRequest(url="octo/iso", max_prs=10, use_cache=True), client=mock_client)
    r2 = await service.mine_repository(GraphQLMiningRequest(url="octo/iso", max_prs=50, use_cache=True), client=mock_client)

    assert r1.metadata.cache_hit is False
    assert r2.metadata.cache_hit is False  # Distinct cache key for max_prs=50
    assert mock_client.post.call_count == 2


@pytest.mark.asyncio
async def test_graphql_dynamic_token_and_auth_error_security(monkeypatch):
    """Verify GraphQL service reads settings.GITHUB_TOKEN dynamically and never leaks secrets on 401."""
    secret_token = "ghp_test_super_secret_token_value"
    monkeypatch.setattr(settings, "GITHUB_TOKEN", secret_token)

    service = GitHubGraphQLService()
    headers = service._get_headers()
    assert headers["Authorization"] == f"Bearer {secret_token}"

    # Verify HTTP 401 raises auth failure without leaking token value
    mock_client = AsyncMock(spec=httpx.AsyncClient)
    mock_resp = MagicMock(spec=httpx.Response, status_code=401, text="Bad credentials")
    mock_client.post.return_value = mock_resp

    with pytest.raises(RuntimeError) as exc_info:
        await service.execute_query("query { viewer { login } }", {}, client=mock_client)

    assert "authentication failed" in str(exc_info.value).lower()
    assert secret_token not in str(exc_info.value)


@pytest.mark.asyncio
async def test_graphql_rate_limit_retry_after_and_primary_reset():
    """Verify Retry-After bounded retry succeeds and primary remaining=0 reports reset time."""
    service = GitHubGraphQLService()

    # Case 1: Retry-After: 0 recovers on retry
    mock_client = AsyncMock(spec=httpx.AsyncClient)
    throttled = MagicMock(spec=httpx.Response, status_code=429, text="secondary rate limit")
    throttled.headers = {"retry-after": "0", "x-ratelimit-remaining": "10"}
    ok_resp = MagicMock(spec=httpx.Response, status_code=200)
    ok_resp.headers = {"x-ratelimit-remaining": "4999"}
    ok_resp.json.return_value = {"data": {"viewer": {"login": "octo"}}}
    mock_client.post.side_effect = [throttled, ok_resp]

    res = await service.execute_query("query { viewer { login } }", {}, client=mock_client)
    assert res["data"]["viewer"]["login"] == "octo"
    assert mock_client.post.call_count == 2

    # Case 2: Primary limit exhaustion (remaining == 0) raises immediately with reset UTC info
    mock_client2 = AsyncMock(spec=httpx.AsyncClient)
    exhausted = MagicMock(spec=httpx.Response, status_code=403, text="API rate limit exceeded")
    exhausted.headers = {"x-ratelimit-remaining": "0", "x-ratelimit-reset": "1763164800"}
    mock_client2.post.return_value = exhausted

    with pytest.raises(RuntimeError) as exc_info:
        await service.execute_query("query { viewer { login } }", {}, client=mock_client2)

    assert "rate limit exceeded" in str(exc_info.value).lower()
    assert "resets at" in str(exc_info.value).lower()
    assert mock_client2.post.call_count == 1  # No wasteful retry loop when remaining == 0
