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

    # Test tracker instance
    tracker = APIBudgetTracker(repositories_count=2)
    tracker.record_endpoint_call("commits", pages=3, from_cache=False)
    tracker.record_endpoint_call("pull_requests", pages=2, from_cache=False)
    tracker.record_endpoint_call("metadata", pages=1, from_cache=True)
    tracker.update_rate_limit(remaining=4850, limit=5000, reset_str="2026-11-15 00:00:00 UTC")

    diag = tracker.calculate_budget()
    assert diag.repositories_count == 2
    assert diag.endpoints_called == 3
    assert diag.pages_requested == 6
    # Formula: 2 * 3 * 6 = 36
    assert diag.calculated_requests == 36
    assert diag.actual_requests_executed == 5
    assert diag.cached_requests_avoided == 1
    assert diag.rate_limit_remaining == 4850
    assert "Requests (36) = Repositories (2) × Endpoints (3) × Pages (6)" in diag.formula_explanation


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
