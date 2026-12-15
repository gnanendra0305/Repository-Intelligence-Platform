"""
End-to-End Integration Tests for Complete M2 Pipeline (M2.1 -> M2.6).
Covers all 10 required scenarios using mocked external HTTP clients and local tmp_path persistence:
1. Normal accessible repository (REST & GraphQL modes + M2.2 + M2.3 + M2.6 + M2.4 + M2.5).
2. Incomplete PR or issue data (truncation propagated cleanly from M2.1 REST/GraphQL -> M2.5).
3. Missing external enrichment (Scorecard 404 + no packages -> None, never 0).
4. Renamed / transferred repository (API redirect + numeric repository_id identity continuity).
5. Fork with parent repository metadata & fork isolation warning.
6. Unavailable on GitHub (404) but archived in Software Heritage.
7. GitHub / SWH API errors (401/429/timeout) remaining unverified rather than deleted.
8. Multiple snapshots at distinct UTC timestamps + duplicate prevention.
9. Retrieval, comparison, and offline replay across fresh SnapshotStorageService instance.
10. Mixed cohort survivorship bias analysis & FastAPI /api/pipeline/m2/collect endpoint.
"""

import json
import httpx
import pytest
from fastapi.testclient import TestClient

from backend.app.main import app
from backend.app.config import settings
from backend.app.schemas.enrichment import DataAvailabilityStatus
from backend.app.schemas.pipeline import M2PipelineCollectRequest
from backend.app.schemas.quality import DataQualityStatus
from backend.app.schemas.software_heritage import (
    ArchivalCrossClassification,
    CohortRepositoryInput,
    GitHubAvailabilityStatus,
    SoftwareHeritageStatus,
    SurvivorshipBiasRequest,
)
from backend.app.services.pipeline_service import pipeline_service
from backend.app.services.snapshot_service import SnapshotStorageService, snapshot_service
from backend.app.services.software_heritage_service import software_heritage_service

client = TestClient(app)


def _gh_transport(
    *,
    repo_id: int = 10101,
    canonical_name: str = "octo/good-repo",
    is_fork: bool = False,
    parent_name: str = None,
    parent_id: int = None,
    truncate_prs: bool = False,
    status_code: int = 200,
    raise_timeout: bool = False,
):
    owner, name = canonical_name.split("/", 1)

    def handler(req: httpx.Request) -> httpx.Response:
        if raise_timeout:
            raise httpx.ConnectTimeout("timeout", request=req)
        url = str(req.url)
        headers = {"X-RateLimit-Remaining": "4990", "X-RateLimit-Limit": "5000", "X-RateLimit-Reset": "1763164800"}
        if status_code != 200:
            return httpx.Response(status_code, json={"message": "error"}, headers=headers, request=req)

        if url.endswith("/graphql"):
            return httpx.Response(
                200,
                json={
                    "data": {
                        "rateLimit": {"limit": 5000, "cost": 2, "remaining": 4998, "resetAt": "2026-12-01T00:00:00Z"},
                        "repository": {
                            "databaseId": repo_id,
                            "name": name,
                            "nameWithOwner": canonical_name,
                            "stargazerCount": 25,
                            "forkCount": 4,
                            "isArchived": False,
                            "isFork": is_fork,
                            "parent": {"databaseId": parent_id, "nameWithOwner": parent_name} if parent_name else None,
                            "createdAt": "2022-01-01T00:00:00Z",
                            "updatedAt": "2024-06-01T00:00:00Z",
                            "pullRequests": {
                                "pageInfo": {"hasNextPage": truncate_prs, "endCursor": "c1" if truncate_prs else None},
                                "nodes": [
                                    {"number": i, "title": f"PR {i}", "state": "MERGED", "merged": True, "createdAt": "2024-01-01T00:00:00Z", "mergedAt": "2024-01-02T00:00:00Z", "author": {"login": "Alice"}}
                                    for i in range(1, 52 if truncate_prs else 3)
                                ],
                            },
                            "issues": {
                                "pageInfo": {"hasNextPage": False, "endCursor": None},
                                "nodes": [{"number": 10, "title": "Iss", "state": "CLOSED", "createdAt": "2024-01-01T00:00:00Z", "closedAt": "2024-01-03T00:00:00Z", "author": {"login": "Bob"}, "labels": {"nodes": []}}],
                            },
                            "defaultBranchRef": {"name": "main", "target": {"history": {"pageInfo": {"hasNextPage": False, "endCursor": None}, "nodes": [{"oid": "sha1", "messageHeadline": "init", "committedDate": "2024-01-01T00:00:00Z", "author": {"name": "Alice", "user": {"login": "Alice"}}}]}}},
                            "mentionableUsers": {"nodes": [{"login": "Alice", "avatarUrl": "https://ex/a.png"}]},
                        },
                    }
                },
                request=req,
            )

        if "/pulls" in url:
            if truncate_prs:
                headers["Link"] = f'<https://api.github.com/repos/{canonical_name}/pulls?page=2>; rel="next"'
            return httpx.Response(
                200,
                json=[{"id": 1, "number": 1, "title": "PR1", "state": "closed", "created_at": "2024-01-01T00:00:00Z", "closed_at": "2024-01-02T00:00:00Z", "merged_at": "2024-01-02T00:00:00Z", "user": {"login": "Alice"}}],
                headers=headers,
                request=req,
            )
        if "/issues" in url:
            return httpx.Response(200, json=[{"id": 2, "number": 2, "title": "Iss1", "state": "closed", "created_at": "2024-01-01T00:00:00Z", "closed_at": "2024-01-02T00:00:00Z", "user": {"login": "Bob"}, "labels": [], "comments": 0}], headers=headers, request=req)
        if "/commits" in url:
            return httpx.Response(200, json=[{"sha": "sha_abc", "commit": {"message": "init", "author": {"name": "Alice", "email": "alice@ex.test", "date": "2024-01-01T00:00:00Z"}, "committer": {"date": "2024-01-01T00:00:00Z"}}, "author": {"login": "Alice"}}], headers=headers, request=req)
        if "/contributors" in url:
            return httpx.Response(200, json=[{"id": 1, "login": "Alice", "contributions": 10}], headers=headers, request=req)

        # Metadata
        meta = {
            "id": repo_id,
            "name": name,
            "full_name": canonical_name,
            "stargazers_count": 100,
            "forks_count": 12,
            "language": "Python",
            "created_at": "2022-01-01T00:00:00Z",
            "updated_at": "2024-06-01T00:00:00Z",
            "open_issues_count": 0,
            "default_branch": "main",
            "archived": False,
            "fork": is_fork,
            "license": {"spdx_id": "MIT"},
            "owner": {"login": owner},
        }
        if parent_name:
            meta["parent"] = {"id": parent_id or 999, "full_name": parent_name}
            meta["source"] = {"id": parent_id or 999, "full_name": parent_name}
        return httpx.Response(200, json=meta, headers=headers, request=req)

    return httpx.MockTransport(handler)


def _enrich_transport(*, empty_404: bool = False):
    def handler(req: httpx.Request) -> httpx.Response:
        if empty_404:
            return httpx.Response(404, request=req)
        url = str(req.url)
        if "securityscorecards" in url:
            return httpx.Response(200, json={"score": 8.2, "checks": [{"name": "Maintained", "score": 10}]}, request=req)
        if ":packageversions" in url:
            return httpx.Response(200, json={"versions": [{"versionKey": {"system": "PYPI", "name": "goodpkg", "version": "1.0.0"}}]}, request=req)
        if ":dependents" in url:
            return httpx.Response(200, json={"dependentCount": 50}, request=req)
        if "/systems/pypi/packages/" in url:
            return httpx.Response(200, json={"versions": [{"versionKey": {"system": "PYPI", "name": "goodpkg", "version": "1.0.0"}, "isDefault": True}]}, request=req)
        if "ecosyste.ms" in url:
            return httpx.Response(200, json=[{"name": "goodpkg", "ecosystem": "pypi", "downloads": 1000, "versions_count": 3}], request=req)
        return httpx.Response(404, request=req)

    return httpx.MockTransport(handler)


def _swh_transport(*, archived: bool = True, rate_limited: bool = False):
    def handler(req: httpx.Request) -> httpx.Response:
        if rate_limited:
            return httpx.Response(429, headers={"Retry-After": "10"}, request=req)
        if not archived:
            return httpx.Response(404, request=req)
        url = str(req.url)
        if url.endswith("/get/"):
            return httpx.Response(200, json={"url": "https://github.com/octo/repo"}, request=req)
        if "/visits/" in url:
            return httpx.Response(200, json=[{"visit": 1, "date": "2024-03-01T10:00:00Z", "status": "full", "snapshot": "swh_snap_1"}], request=req)
        return httpx.Response(404, request=req)

    return httpx.MockTransport(handler)


@pytest.mark.asyncio
async def test_e2e_scenario_1_and_8_and_9_normal_repo_multi_snapshots_and_replay(tmp_path, monkeypatch):
    """Scenarios 1, 8 & 9: Full M2.1->M2.6 accessible repo, multi-UTC snapshots, duplicate guard, and offline replay."""
    monkeypatch.setattr(snapshot_service, "storage_dir", str(tmp_path))
    monkeypatch.setattr(settings, "CONTRIBUTOR_HMAC_SECRET", "e2e-hmac-secret-value")

    raw_jsonl = json.dumps({
        "id": "gh-ev-1",
        "type": "PushEvent",
        "actor": {"login": "Alice"},
        "repo": {"name": "octo/good-repo"},
        "created_at": "2024-05-01T12:00:00Z",
        "payload": {"size": 3, "head": "sha_abc"},
    })

    req_t1 = M2PipelineCollectRequest(
        url="https://github.com/octo/good-repo",
        collector_mode="rest",
        snapshot_timestamp="2024-05-15T17:30:00+05:30",  # -> 2024-05-15T12:00:00Z
        raw_events_jsonl=raw_jsonl,
        use_cache=False,
    )
    async with httpx.AsyncClient(transport=_gh_transport()) as gh_c, httpx.AsyncClient(
        transport=_enrich_transport()
    ) as enr_c, httpx.AsyncClient(transport=_swh_transport(archived=True)) as swh_c:
        res1 = await pipeline_service.collect_repository_pipeline(
            req_t1, github_client=gh_c, enrichment_client=enr_c, swh_client=swh_c
        )

    assert res1.success is True
    assert res1.canonical_full_name == "octo/good-repo"
    assert res1.github_repository_id == 10101
    assert res1.snapshot_timestamp == "2024-05-15T12:00:00Z"
    assert res1.api_budget.actual_requests_executed > 0
    assert res1.external_enrichment.scorecard.overall_score == 8.2
    assert res1.software_heritage.swh_status == SoftwareHeritageStatus.AVAILABLE
    assert res1.quality_report.overall_status == DataQualityStatus.PASS
    assert res1.quality_report.archival_status.swh_archive_availability == SoftwareHeritageStatus.AVAILABLE

    # Ensure raw contributor login/email and HMAC secret never leaked to persisted snapshot JSON
    with open(res1.stored_snapshot_path, "r", encoding="utf-8") as fh:
        raw_disk = fh.read()
    assert "alice@ex.test" not in raw_disk
    assert "e2e-hmac-secret-value" not in raw_disk

    # Scenario 8: second snapshot at later UTC timestamp + duplicate reuse on T1
    req_t2 = M2PipelineCollectRequest(
        url="octo/good-repo",
        collector_mode="rest",
        snapshot_timestamp="2024-06-01T00:00:00Z",
        use_cache=False,
    )
    async with httpx.AsyncClient(transport=_gh_transport()) as gh_c2, httpx.AsyncClient(
        transport=_enrich_transport()
    ) as enr_c2, httpx.AsyncClient(transport=_swh_transport(archived=True)) as swh_c2:
        res2 = await pipeline_service.collect_repository_pipeline(
            req_t2, github_client=gh_c2, enrichment_client=enr_c2, swh_client=swh_c2
        )
    assert res2.snapshot_timestamp == "2024-06-01T00:00:00Z"

    # Re-running T1 prevents duplicate write and reuses stored snapshot
    async with httpx.AsyncClient(transport=_gh_transport()) as gh_c3, httpx.AsyncClient(
        transport=_enrich_transport()
    ) as enr_c3, httpx.AsyncClient(transport=_swh_transport(archived=True)) as swh_c3:
        res_dup = await pipeline_service.collect_repository_pipeline(
            req_t1, github_client=gh_c3, enrichment_client=enr_c3, swh_client=swh_c3
        )
    assert res_dup.duplicate_snapshot_reused is True

    # Scenario 9: fresh SnapshotStorageService instance lists & replays offline without network
    fresh_reader = SnapshotStorageService(storage_dir=str(tmp_path))
    assert fresh_reader.list_snapshots("octo/good-repo").count == 2
    replay = fresh_reader.replay_snapshot("octo/good-repo", "2024-05-15T12:00:00Z", evaluate_indicators=True)
    assert replay.replayed_from_storage is True
    assert replay.indicator_preview.rhi_score is not None


@pytest.mark.asyncio
async def test_e2e_scenario_2_and_3_incomplete_collection_and_missing_enrichment(tmp_path, monkeypatch):
    """Scenarios 2 & 3: Truncated PRs (REST + GraphQL) flag INCOMPLETE; missing enrichment stays None."""
    monkeypatch.setattr(snapshot_service, "storage_dir", str(tmp_path))

    # REST truncated PRs + missing enrichment (404)
    req_rest = M2PipelineCollectRequest(
        url="octo/capped-rest",
        collector_mode="rest",
        max_pages_per_category=1,
        snapshot_timestamp="2024-06-02T00:00:00Z",
        use_cache=False,
    )
    async with httpx.AsyncClient(
        transport=_gh_transport(repo_id=20201, canonical_name="octo/capped-rest", truncate_prs=True)
    ) as gh_c, httpx.AsyncClient(transport=_enrich_transport(empty_404=True)) as enr_c, httpx.AsyncClient(
        transport=_swh_transport(archived=False)
    ) as swh_c:
        res_rest = await pipeline_service.collect_repository_pipeline(
            req_rest, github_client=gh_c, enrichment_client=enr_c, swh_client=swh_c
        )

    assert res_rest.quality_report.overall_status == DataQualityStatus.INCOMPLETE
    assert res_rest.category_stats["pull_requests"].has_more is True
    assert res_rest.external_enrichment.scorecard.status == DataAvailabilityStatus.UNAVAILABLE
    assert res_rest.external_enrichment.scorecard.overall_score is None
    assert res_rest.external_enrichment.deps_dev.status == DataAvailabilityStatus.NOT_APPLICABLE

    # GraphQL truncated PRs also propagate has_more=True into M2.5 quality report!
    req_gql = M2PipelineCollectRequest(
        url="octo/capped-gql",
        collector_mode="graphql",
        snapshot_timestamp="2024-06-03T00:00:00Z",
        use_cache=False,
    )
    async with httpx.AsyncClient(
        transport=_gh_transport(repo_id=20202, canonical_name="octo/capped-gql", truncate_prs=True)
    ) as gh_gql, httpx.AsyncClient(transport=_enrich_transport(empty_404=True)) as enr_c2, httpx.AsyncClient(
        transport=_swh_transport(archived=False)
    ) as swh_c2:
        res_gql = await pipeline_service.collect_repository_pipeline(
            req_gql, github_client=gh_gql, enrichment_client=enr_c2, swh_client=swh_c2
        )

    assert res_gql.category_stats["pull_requests"].has_more is True
    assert res_gql.quality_report.overall_status == DataQualityStatus.INCOMPLETE


@pytest.mark.asyncio
async def test_e2e_scenario_4_and_5_rename_and_fork_detection(tmp_path, monkeypatch):
    """Scenarios 4 & 5: Renamed repo continuity via numeric ID + Fork with parent repo isolation."""
    monkeypatch.setattr(snapshot_service, "storage_dir", str(tmp_path))

    # Scenario 4: Redirect from old-org/old-name -> new-org/new-name with numeric ID 30303
    req_ren = M2PipelineCollectRequest(
        url="old-org/old-name",
        snapshot_timestamp="2024-06-04T00:00:00Z",
        use_cache=False,
    )
    async with httpx.AsyncClient(
        transport=_gh_transport(repo_id=30303, canonical_name="new-org/new-name")
    ) as gh_c, httpx.AsyncClient(transport=_enrich_transport()) as enr_c, httpx.AsyncClient(
        transport=_swh_transport(archived=True)
    ) as swh_c:
        res_ren = await pipeline_service.collect_repository_pipeline(
            req_ren, github_client=gh_c, enrichment_client=enr_c, swh_client=swh_c
        )

    assert res_ren.canonical_full_name == "new-org/new-name"
    assert res_ren.quality_report.rename_info.renamed_or_moved is True
    assert "old-org/old-name" in res_ren.quality_report.rename_info.known_previous_names
    assert res_ren.software_heritage.github_availability == GitHubAvailabilityStatus.RENAMED_OR_TRANSFERRED

    # Scenario 5: Fork with parent metadata
    req_fork = M2PipelineCollectRequest(
        url="dev/my-fork",
        snapshot_timestamp="2024-06-05T00:00:00Z",
        use_cache=False,
    )
    async with httpx.AsyncClient(
        transport=_gh_transport(
            repo_id=40404,
            canonical_name="dev/my-fork",
            is_fork=True,
            parent_name="upstream/core",
            parent_id=11111,
        )
    ) as gh_f, httpx.AsyncClient(transport=_enrich_transport(empty_404=True)) as enr_f, httpx.AsyncClient(
        transport=_swh_transport(archived=False)
    ) as swh_f:
        res_fork = await pipeline_service.collect_repository_pipeline(
            req_fork, github_client=gh_f, enrichment_client=enr_f, swh_client=swh_f
        )

    assert res_fork.quality_report.fork_info.is_fork is True
    assert res_fork.quality_report.fork_info.parent_full_name == "upstream/core"
    assert res_fork.quality_report.fork_info.parent_id == 11111
    assert any("avoid combining fork activity" in w.lower() for w in res_fork.quality_report.incomplete_collection_warnings)


@pytest.mark.asyncio
async def test_e2e_scenario_6_and_7_deleted_with_swh_and_api_errors_unverified(tmp_path, monkeypatch):
    """Scenarios 6 & 7: GitHub 404 keeps SWH archive evidence; GitHub/SWH API error stays unverified."""
    monkeypatch.setattr(snapshot_service, "storage_dir", str(tmp_path))

    # Scenario 6: GitHub 404 + Software Heritage 200
    async with httpx.AsyncClient(transport=_gh_transport(status_code=404)) as gh_404, httpx.AsyncClient(
        transport=_enrich_transport(empty_404=True)
    ) as enr_404, httpx.AsyncClient(transport=_swh_transport(archived=True)) as swh_ok:
        res_del = await pipeline_service.collect_repository_pipeline(
            M2PipelineCollectRequest(url="octo/deleted-repo", snapshot_timestamp="2024-06-06T00:00:00Z", use_cache=False),
            github_client=gh_404,
            enrichment_client=enr_404,
            swh_client=swh_ok,
        )

    assert res_del.software_heritage.github_availability == GitHubAvailabilityStatus.DELETED_OR_UNAVAILABLE
    assert res_del.software_heritage.swh_status == SoftwareHeritageStatus.AVAILABLE
    assert res_del.software_heritage.archival_classification == ArchivalCrossClassification.UNAVAILABLE_WITH_ARCHIVE_EVIDENCE
    assert res_del.survivorship_assessment.has_any_archive_evidence is True
    assert res_del.quality_report.overall_status == DataQualityStatus.INSUFFICIENT

    # Scenario 7: GitHub timeout + SWH 429 rate limit -> NEVER classified as deleted!
    async with httpx.AsyncClient(transport=_gh_transport(raise_timeout=True)) as gh_to, httpx.AsyncClient(
        transport=_enrich_transport(empty_404=True)
    ) as enr_none, httpx.AsyncClient(transport=_swh_transport(rate_limited=True)) as swh_rl:
        res_err = await pipeline_service.collect_repository_pipeline(
            M2PipelineCollectRequest(url="octo/errored-repo", snapshot_timestamp="2024-06-07T00:00:00Z", use_cache=False),
            github_client=gh_to,
            enrichment_client=enr_none,
            swh_client=swh_rl,
        )

    assert res_err.software_heritage.github_availability == GitHubAvailabilityStatus.VERIFICATION_FAILED_UNKNOWN
    assert res_err.software_heritage.github_availability != GitHubAvailabilityStatus.DELETED_OR_UNAVAILABLE
    assert res_err.software_heritage.swh_status == SoftwareHeritageStatus.UNVERIFIED_ERROR
    assert res_err.software_heritage.archival_classification == ArchivalCrossClassification.UNVERIFIED_UNKNOWN


@pytest.mark.asyncio
async def test_e2e_scenario_10_cohort_survivorship_and_pipeline_endpoint(tmp_path, monkeypatch):
    """Scenario 10: Mixed cohort survivorship analysis + POST /api/pipeline/m2/collect FastAPI endpoint."""
    monkeypatch.setattr(snapshot_service, "storage_dir", str(tmp_path))

    cohort = await software_heritage_service.analyze_survivorship_bias(
        SurvivorshipBiasRequest(
            cohort_name="e2e_mixed_cohort",
            repositories=[
                CohortRepositoryInput(url="octo/a", github_availability=GitHubAvailabilityStatus.ACCESSIBLE, swh_status=SoftwareHeritageStatus.AVAILABLE),
                CohortRepositoryInput(url="octo/b", github_availability=GitHubAvailabilityStatus.RENAMED_OR_TRANSFERRED, swh_status=SoftwareHeritageStatus.AVAILABLE),
                CohortRepositoryInput(url="octo/c", github_availability=GitHubAvailabilityStatus.DELETED_OR_UNAVAILABLE, swh_status=SoftwareHeritageStatus.AVAILABLE),
                CohortRepositoryInput(url="octo/d", github_availability=GitHubAvailabilityStatus.VERIFICATION_FAILED_UNKNOWN, swh_status=SoftwareHeritageStatus.UNVERIFIED_ERROR),
            ],
        )
    )
    assert cohort.verified_github_repositories_count == 3
    assert cohort.unverified_or_unknown_github_count == 1
    assert cohort.unavailable_or_deleted_count == 1
    assert cohort.unavailable_percentage_of_verified_github == 33.33
    assert cohort.swh_coverage_percentage_among_unavailable == 100.0
    assert cohort.bias_risk_level == "high"

    # Verify FastAPI route POST /api/pipeline/m2/collect delegates cleanly
    async def fake_collect(req, **kwargs):
        async with httpx.AsyncClient(transport=_gh_transport(canonical_name="octo/api-e2e")) as gh_c, httpx.AsyncClient(
            transport=_enrich_transport()
        ) as enr_c, httpx.AsyncClient(transport=_swh_transport(archived=True)) as swh_c:
            return await pipeline_service.__class__.collect_repository_pipeline(
                pipeline_service, req, github_client=gh_c, enrichment_client=enr_c, swh_client=swh_c
            )

    monkeypatch.setattr(pipeline_service, "collect_repository_pipeline", fake_collect)
    api_res = client.post(
        "/api/pipeline/m2/collect",
        json={"url": "octo/api-e2e", "snapshot_timestamp": "2024-06-10T00:00:00Z"},
    )
    assert api_res.status_code == 200
    body = api_res.json()
    assert body["success"] is True
    assert body["quality_report"]["overall_status"] in ("pass", "warning")
    assert len(body["stages_executed"]) >= 6


@pytest.mark.asyncio
async def test_runtime_fix_rest_401_public_fallback_and_errored_availability(tmp_path, monkeypatch):
    """Regression: expired GITHUB_TOKEN (401) falls back cleanly to public GET, and errored categories stay unavailable in snapshots."""
    monkeypatch.setattr(snapshot_service, "storage_dir", str(tmp_path))
    monkeypatch.setattr(settings, "GITHUB_TOKEN", "expired_token_value")

    # Case 1: Authorization header triggers 401; unauthenticated retry succeeds cleanly
    seen_auth_headers = []

    def handler_401_then_ok(req: httpx.Request) -> httpx.Response:
        seen_auth_headers.append(req.headers.get("Authorization"))
        if req.headers.get("Authorization"):
            return httpx.Response(401, json={"message": "Bad credentials"}, request=req)
        return httpx.Response(200, json={"id": 123, "full_name": "octo/public-ok", "name": "public-ok", "stargazers_count": 5, "forks_count": 1, "open_issues_count": 0, "default_branch": "main", "archived": False, "created_at": "2024-01-01T00:00:00Z", "updated_at": "2024-02-01T00:00:00Z", "owner": {"login": "octo"}}, request=req)

    from backend.app.services.github_service import github_service
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler_401_then_ok)) as c:
        resp = await github_service.github_get("https://api.github.com/repos/octo/public-ok", client=c)
    assert resp.status_code == 200
    assert seen_auth_headers == ["Bearer expired_token_value", None]

    # Case 2: Errored categories in category_stats mark domain_statuses as UNAVAILABLE (not AVAILABLE)
    from backend.app.schemas.mining import CategoryCollectionStats, RepositoryMiningData
    from backend.app.schemas.snapshot import CreateSnapshotRequest
    monkeypatch.setattr(settings, "GITHUB_TOKEN", "")
    res_snap = await snapshot_service.create_snapshot(
        CreateSnapshotRequest(
            url="octo/err-cat",
            snapshot_timestamp="2024-06-12T00:00:00Z",
            mining_data=RepositoryMiningData(repository=None, pull_requests=[], issues=[], commits=[], contributors=[]),
            category_stats={
                "pull_requests": CategoryCollectionStats(records_count=0, pages_fetched=1, has_more=True, status="error", error_message="HTTP 401"),
                "commits": CategoryCollectionStats(records_count=0, pages_fetched=1, has_more=True, status="error", error_message="HTTP 401"),
            },
        )
    )
    assert res_snap.snapshot.data_availability.domain_statuses["pull_requests"] == DataAvailabilityStatus.UNAVAILABLE
    assert res_snap.snapshot.data_availability.domain_statuses["commits"] == DataAvailabilityStatus.UNAVAILABLE
    assert res_snap.snapshot.commits_count is None
    assert res_snap.snapshot.pull_requests_summary.total_prs is None
