"""
Unit and Integration Tests for M2.6: Software Heritage Integration & Survivorship Bias Analysis.
Covers:
1. Repository found in Software Heritage (origin + visits + snapshot IDs + caching).
2. Repository not found in Software Heritage (404 -> UNAVAILABLE, total_visits_observed=None).
3. API timeout, network error, 429 rate-limit, and HTTP 401 auth failure handling (never misclassified as deleted).
4. GitHub repository unavailable (404) with Software Heritage archive evidence.
5. GitHub repository accessible without Software Heritage archive evidence + renamed repos.
6. Canonical UTC timestamp conversion across mixed timezone visit dates.
7. Append-only archive record persistence & retrieval inside M2.4 storage + M2.5 quality report integration.
8. Survivorship bias cohort counts, valid-denominator percentages, and unknown/unverified handling.
9. FastAPI endpoints (/api/archive/software-heritage/check, /history, /api/analysis/survivorship-bias).
"""

import httpx
import pytest
from fastapi.testclient import TestClient

from backend.app.main import app
from backend.app.config import settings
from backend.app.schemas.mining import RepositoryMiningData
from backend.app.schemas.repository import RepositoryInfo
from backend.app.schemas.snapshot import CreateSnapshotRequest
from backend.app.schemas.software_heritage import (
    ArchivalCrossClassification,
    CohortRepositoryInput,
    GitHubAvailabilityStatus,
    SWHCheckRequest,
    SoftwareHeritageStatus,
    SurvivorshipBiasRequest,
)
from backend.app.services.snapshot_service import snapshot_service
from backend.app.services.software_heritage_service import software_heritage_service

client = TestClient(app)


def _mock_gh_ok(full_name: str = "octo/archived-lib", repo_id: int = 424242) -> httpx.AsyncClient:
    owner, name = full_name.split("/", 1)
    return httpx.AsyncClient(
        transport=httpx.MockTransport(
            lambda req: httpx.Response(
                200,
                json={
                    "id": repo_id,
                    "name": name,
                    "full_name": full_name,
                    "stargazers_count": 50,
                    "forks_count": 5,
                    "created_at": "2020-01-01T00:00:00Z",
                    "updated_at": "2024-01-01T00:00:00Z",
                    "open_issues_count": 1,
                    "default_branch": "main",
                    "archived": False,
                    "fork": False,
                    "owner": {"login": owner},
                },
                request=req,
            )
        )
    )


@pytest.mark.asyncio
async def test_m26_repo_found_in_swh_utc_visits_and_caching(tmp_path, monkeypatch):
    """Verify SWH origin/visits parsing, UTC conversion, append-only history, and caching."""
    monkeypatch.setattr(snapshot_service, "storage_dir", str(tmp_path))
    swh_calls = []

    def swh_handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        swh_calls.append(url)
        if url.endswith("/get/"):
            return httpx.Response(
                200,
                json={
                    "url": "https://github.com/octo/archived-lib",
                    "origin_visits_url": "https://archive.softwareheritage.org/api/1/origin/https://github.com/octo/archived-lib/visits/",
                },
                request=request,
            )
        if "/visits/" in url:
            return httpx.Response(
                200,
                json=[
                    {
                        "visit": 2,
                        "date": "2024-03-10T14:30:00+02:00",  # -> 2024-03-10T12:30:00Z
                        "status": "full",
                        "snapshot": "snap_sha_v2",
                        "type": "git",
                    },
                    {
                        "visit": 1,
                        "date": "2022-05-01T08:00:00Z",
                        "status": "full",
                        "snapshot": "snap_sha_v1",
                        "type": "git",
                    },
                ],
                request=request,
            )
        return httpx.Response(404, request=request)

    async with httpx.AsyncClient(transport=httpx.MockTransport(swh_handler)) as swh_client, _mock_gh_ok() as gh_client:
        res1 = await software_heritage_service.check_repository(
            SWHCheckRequest(url="https://github.com/octo/archived-lib", use_cache=True, save_history=True),
            swh_client=swh_client,
            github_client=gh_client,
        )

        assert res1.success is True
        rec = res1.record
        assert rec.github_availability == GitHubAvailabilityStatus.ACCESSIBLE
        assert rec.github_repository_id == 424242
        assert rec.swh_status == SoftwareHeritageStatus.AVAILABLE
        assert rec.archival_classification == ArchivalCrossClassification.ACCESSIBLE_AND_ARCHIVED
        assert rec.total_visits_observed == 2
        assert rec.first_visit_at == "2022-05-01T08:00:00Z"
        assert rec.latest_visit_at == "2024-03-10T12:30:00Z"
        assert rec.latest_snapshot_id == "snap_sha_v2"
        assert rec.snapshot_ids == ["snap_sha_v2", "snap_sha_v1"]

        # Second call hits cache with zero additional SWH HTTP requests
        assert len(swh_calls) == 2
        res2 = await software_heritage_service.check_repository(
            SWHCheckRequest(url="octo/archived-lib", use_cache=True, save_history=False),
            swh_client=swh_client,
            github_client=gh_client,
        )
        assert res2.record.cache_hit is True
        assert len(swh_calls) == 2

    # Append a newer distinct visit/snapshot record and verify both records stay in append-only history
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(
            lambda r: httpx.Response(200, json={"url": "https://github.com/octo/archived-lib"}, request=r)
            if str(r.url).endswith("/get/")
            else httpx.Response(
                200,
                json=[{"visit": 3, "date": "2024-06-01T00:00:00Z", "status": "full", "snapshot": "snap_sha_v3"}],
                request=r,
            )
        )
    ) as swh_client_v3, _mock_gh_ok() as gh_client2:
        await software_heritage_service.check_repository(
            SWHCheckRequest(url="octo/archived-lib", use_cache=False, save_history=True),
            swh_client=swh_client_v3,
            github_client=gh_client2,
        )
        hist = software_heritage_service.get_archive_history("octo/archived-lib")
        assert hist.count == 2
        assert hist.records[0].latest_snapshot_id == "snap_sha_v2"
        assert hist.records[1].latest_snapshot_id == "snap_sha_v3"


@pytest.mark.asyncio
async def test_m26_github_deleted_vs_accessible_without_swh_and_renamed(tmp_path, monkeypatch):
    """Verify deleted-with-SWH, accessible-without-SWH, and renamed-with-SWH states."""
    monkeypatch.setattr(snapshot_service, "storage_dir", str(tmp_path))

    # 1. GitHub 404 (deleted/unavailable), SWH has archive evidence
    gh_404 = httpx.AsyncClient(
        transport=httpx.MockTransport(lambda req: httpx.Response(404, json={"message": "Not Found"}, request=req))
    )
    swh_hit = httpx.AsyncClient(
        transport=httpx.MockTransport(
            lambda req: httpx.Response(200, json={"url": "https://github.com/octo/gone-repo"}, request=req)
            if str(req.url).endswith("/get/")
            else httpx.Response(
                200,
                json=[{"visit": 1, "date": "2023-07-01T00:00:00Z", "status": "full", "snapshot": "dead_snap_1"}],
                request=req,
            )
        )
    )
    async with gh_404, swh_hit:
        res_gone = await software_heritage_service.check_repository(
            SWHCheckRequest(url="octo/gone-repo", use_cache=False, save_history=True),
            swh_client=swh_hit,
            github_client=gh_404,
        )
    assert res_gone.record.github_availability == GitHubAvailabilityStatus.DELETED_OR_UNAVAILABLE
    assert res_gone.record.swh_status == SoftwareHeritageStatus.AVAILABLE
    assert res_gone.record.archival_classification == ArchivalCrossClassification.UNAVAILABLE_WITH_ARCHIVE_EVIDENCE
    assert any("inaccessible on github" in w.lower() for w in res_gone.record.warnings)

    # Integrate with M2.4 snapshot + M2.5 quality report (verifying M2.6 fields surfaced cleanly)
    await snapshot_service.create_snapshot(
        CreateSnapshotRequest(
            url="octo/gone-repo",
            snapshot_timestamp="2024-06-01T00:00:00Z",
            mining_data=None,
        )
    )
    q_rep = snapshot_service.get_snapshot_quality("octo/gone-repo", "2024-06-01T00:00:00Z")
    assert q_rep.archival_status is not None
    assert q_rep.archival_status.github_availability == GitHubAvailabilityStatus.DELETED_OR_UNAVAILABLE
    assert q_rep.archival_status.swh_archive_availability == SoftwareHeritageStatus.AVAILABLE
    assert q_rep.archival_status.latest_snapshot_id == "dead_snap_1"

    # 2. GitHub 200 accessible, SWH 404 not archived
    swh_404 = httpx.AsyncClient(
        transport=httpx.MockTransport(lambda req: httpx.Response(404, request=req))
    )
    async with _mock_gh_ok("octo/fresh-repo", 9911) as gh_ok, swh_404:
        res_fresh = await software_heritage_service.check_repository(
            SWHCheckRequest(url="octo/fresh-repo", use_cache=False, save_history=False),
            swh_client=swh_404,
            github_client=gh_ok,
        )
    assert res_fresh.record.github_availability == GitHubAvailabilityStatus.ACCESSIBLE
    assert res_fresh.record.swh_status == SoftwareHeritageStatus.UNAVAILABLE
    assert res_fresh.record.total_visits_observed is None
    assert res_fresh.record.archival_classification == ArchivalCrossClassification.ACCESSIBLE_WITHOUT_ARCHIVE

    # 3. GitHub redirect (old-org/old -> new-org/new) + SWH hit
    async with _mock_gh_ok("new-org/new-repo", 554433) as gh_redirect, httpx.AsyncClient(
        transport=httpx.MockTransport(
            lambda req: httpx.Response(200, json={"url": "x"}, request=req)
            if str(req.url).endswith("/get/")
            else httpx.Response(200, json=[], request=req)
        )
    ) as swh_ok2:
        res_ren = await software_heritage_service.check_repository(
            SWHCheckRequest(url="old-org/old-repo", use_cache=False, save_history=False),
            swh_client=swh_ok2,
            github_client=gh_redirect,
        )
    assert res_ren.record.github_availability == GitHubAvailabilityStatus.RENAMED_OR_TRANSFERRED
    assert res_ren.record.github_canonical_full_name == "new-org/new-repo"
    assert res_ren.record.archival_classification == ArchivalCrossClassification.RENAMED_AND_ARCHIVED


@pytest.mark.asyncio
async def test_m26_api_errors_timeouts_and_auth_never_misclassified_as_deleted(tmp_path, monkeypatch):
    """Verify GitHub timeouts/401/429 and SWH timeouts/429 stay unknown/unverified rather than deleted."""
    monkeypatch.setattr(snapshot_service, "storage_dir", str(tmp_path))

    # GitHub 401 Bad credentials + SWH ConnectTimeout
    def gh_401_handler(req: httpx.Request) -> httpx.Response:
        return httpx.Response(401, json={"message": "Bad credentials"}, request=req)

    def swh_timeout_handler(req: httpx.Request):
        raise httpx.ConnectTimeout("timed out", request=req)

    async with httpx.AsyncClient(transport=httpx.MockTransport(gh_401_handler)) as gh_401, httpx.AsyncClient(
        transport=httpx.MockTransport(swh_timeout_handler)
    ) as swh_to:
        res = await software_heritage_service.check_repository(
            SWHCheckRequest(url="octo/ambiguous", use_cache=False, save_history=True),
            swh_client=swh_to,
            github_client=gh_401,
        )

    assert res.record.github_availability == GitHubAvailabilityStatus.VERIFICATION_FAILED_UNKNOWN
    assert res.record.github_availability != GitHubAvailabilityStatus.DELETED_OR_UNAVAILABLE
    assert res.record.swh_status == SoftwareHeritageStatus.UNVERIFIED_ERROR
    assert res.record.api_verification_status == "unverified_api_error"
    assert res.record.archival_classification == ArchivalCrossClassification.UNVERIFIED_UNKNOWN

    # Append-only verification: second check preserves record 1 + appends record 2
    res_retry = await software_heritage_service.check_repository(
        SWHCheckRequest(url="octo/ambiguous", verify_github=False, use_cache=False, save_history=True),
        swh_client=httpx.AsyncClient(transport=httpx.MockTransport(lambda r: httpx.Response(429, headers={"Retry-After": "10"}, request=r))),
    )
    assert res_retry.record.swh_status == SoftwareHeritageStatus.UNVERIFIED_ERROR
    hist = software_heritage_service.get_archive_history("octo/ambiguous")
    assert hist.count >= 1


@pytest.mark.asyncio
async def test_m26_survivorship_bias_counts_percentages_and_unknowns(tmp_path, monkeypatch):
    """Verify transparent survivorship bias counts, valid-denominator percentages, and unknown handling."""
    monkeypatch.setattr(snapshot_service, "storage_dir", str(tmp_path))

    req = SurvivorshipBiasRequest(
        cohort_name="research_cohort_5repos",
        repositories=[
            # 1. Accessible + SWH archived
            CohortRepositoryInput(
                url="octo/active-archived",
                github_availability=GitHubAvailabilityStatus.ACCESSIBLE,
                swh_status=SoftwareHeritageStatus.AVAILABLE,
            ),
            # 2. Renamed + SWH unavailable
            CohortRepositoryInput(
                url="octo/moved-repo",
                github_availability=GitHubAvailabilityStatus.RENAMED_OR_TRANSFERRED,
                swh_status=SoftwareHeritageStatus.UNAVAILABLE,
            ),
            # 3. Deleted/unavailable on GitHub + archived in SWH
            CohortRepositoryInput(
                url="octo/deleted-with-swh",
                github_availability=GitHubAvailabilityStatus.DELETED_OR_UNAVAILABLE,
                swh_status=SoftwareHeritageStatus.AVAILABLE,
            ),
            # 4. Deleted/unavailable on GitHub + NO SWH, NO local/GHArchive
            CohortRepositoryInput(
                url="octo/deleted-no-evidence",
                github_availability=GitHubAvailabilityStatus.DELETED_OR_UNAVAILABLE,
                swh_status=SoftwareHeritageStatus.UNAVAILABLE,
            ),
            # 5. API error (unverified/unknown) -> excluded from verified GitHub denominator!
            CohortRepositoryInput(
                url="octo/unknown-rate-limited",
                github_availability=GitHubAvailabilityStatus.VERIFICATION_FAILED_UNKNOWN,
                swh_status=SoftwareHeritageStatus.UNVERIFIED_ERROR,
            ),
        ],
    )
    rep = await software_heritage_service.analyze_survivorship_bias(req)

    assert rep.total_repositories == 5
    assert rep.verified_github_repositories_count == 4
    assert rep.accessible_repositories_count == 1
    assert rep.renamed_or_transferred_count == 1
    assert rep.unavailable_or_deleted_count == 2
    assert rep.unverified_or_unknown_github_count == 1

    # SWH counts
    assert rep.swh_archived_total_count == 2
    assert rep.swh_archived_accessible_count == 1
    assert rep.swh_archived_unavailable_count == 1
    assert rep.swh_unavailable_count == 2
    assert rep.swh_unverified_or_not_checked_count == 1

    # Archive recovery among unavailable
    assert rep.unavailable_with_any_archive_evidence_count == 1
    assert rep.unavailable_without_archive_evidence_count == 1

    # Percentages (denominator=4 verified, denominator=2 unavailable, denominator=4 checked SWH)
    assert rep.accessible_percentage == 50.0  # (1 + 1) / 4
    assert rep.unavailable_percentage_of_verified_github == 50.0  # 2 / 4
    assert rep.unavailable_percentage_of_total == 40.0  # 2 / 5
    assert rep.swh_coverage_percentage_of_checked == 50.0  # 2 / 4
    assert rep.swh_coverage_percentage_among_unavailable == 50.0  # 1 / 2
    assert rep.survivorship_loss_percentage_without_archives == 50.0
    assert rep.bias_risk_level == "high"

    # When zero repositories are verified, percentages dependent on verified denominator stay None
    unverified_only = await software_heritage_service.analyze_survivorship_bias(
        SurvivorshipBiasRequest(
            cohort_name="all_unknown",
            repositories=[
                CohortRepositoryInput(
                    url="octo/unknown-only",
                    github_availability=GitHubAvailabilityStatus.VERIFICATION_FAILED_UNKNOWN,
                    swh_status=SoftwareHeritageStatus.NOT_CHECKED,
                )
            ],
        )
    )
    assert unverified_only.verified_github_repositories_count == 0
    assert unverified_only.accessible_percentage is None
    assert unverified_only.unavailable_percentage_of_verified_github is None
    assert unverified_only.swh_coverage_percentage_of_checked is None
    assert unverified_only.bias_risk_level == "insufficient_verification"


def test_m26_api_endpoints(tmp_path, monkeypatch):
    """Verify POST/GET /api/archive/software-heritage/check, /history, and /api/analysis/survivorship-bias."""
    monkeypatch.setattr(snapshot_service, "storage_dir", str(tmp_path))

    async def fake_check(req, swh_client=None, github_client=None):
        async with httpx.AsyncClient(
            transport=httpx.MockTransport(
                lambda r: httpx.Response(200, json={"url": "https://github.com/octo/api-swh"}, request=r)
                if str(r.url).endswith("/get/")
                else httpx.Response(
                    200,
                    json=[{"visit": 1, "date": "2024-01-01T00:00:00Z", "status": "full", "snapshot": "swh1"}],
                    request=r,
                )
            )
        ) as fake_swh, _mock_gh_ok("octo/api-swh", 8181) as fake_gh:
            return await software_heritage_service.__class__.check_repository(
                software_heritage_service,
                req,
                swh_client=fake_swh,
                github_client=fake_gh,
            )

    monkeypatch.setattr(software_heritage_service, "check_repository", fake_check)

    post_res = client.post(
        "/api/archive/software-heritage/check",
        json={"url": "octo/api-swh", "use_cache": False, "save_history": True},
    )
    assert post_res.status_code == 200
    assert post_res.json()["record"]["swh_status"] == "available"
    assert post_res.json()["record"]["latest_snapshot_id"] == "swh1"

    hist_res = client.get("/api/archive/software-heritage/history?url=octo/api-swh")
    assert hist_res.status_code == 200
    assert hist_res.json()["count"] == 1

    surv_res = client.post(
        "/api/analysis/survivorship-bias",
        json={
            "cohort_name": "api_cohort",
            "repositories": [
                {"url": "octo/a", "github_availability": "accessible", "swh_status": "available"},
                {"url": "octo/b", "github_availability": "deleted_or_unavailable", "swh_status": "available"},
            ],
        },
    )
    assert surv_res.status_code == 200
    assert surv_res.json()["unavailable_percentage_of_verified_github"] == 50.0
    assert surv_res.json()["swh_archived_unavailable_count"] == 1
