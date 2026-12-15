"""
Unit and Integration Tests for M2.5: Data Quality Checks.
Covers:
1. Missing vs genuine zero values (metadata, PRs, issues, commits, contributors).
2. Incomplete/truncated PR and issue collection detection (`has_more=True`, `error`).
3. Missing & errored external enrichment detection.
4. Repository rename/move detection anchored by GitHub numeric `repository_id` + historical identity preservation.
5. Fork and parent repository extraction (REST + GraphQL) + fork/parent overlap warning.
6. Transparent rule-based DataQualityReport generation + snapshot persistence & read-only legacy retrieval.
"""

import json
import pytest
from fastapi.testclient import TestClient

from backend.app.main import app
from backend.app.config import settings
from backend.app.schemas.archive import (
    HistoricalEventType,
    HistoricalTimelineSummary,
)
from backend.app.schemas.enrichment import (
    DataAvailabilityStatus,
    ExternalEnrichmentBundle,
    OpenSSFScorecardResult,
)
from backend.app.schemas.mining import (
    CategoryCollectionStats,
    CommitRecord,
    ContributorRecord,
    IssueRecord,
    PullRequestRecord,
    RepositoryMiningData,
)
from backend.app.schemas.quality import (
    DataQualityStatus,
    FieldObservationKind,
)
from backend.app.schemas.repository import RepositoryInfo
from backend.app.schemas.snapshot import CreateSnapshotRequest
from backend.app.services.github_service import github_service
from backend.app.services.graphql_service import graphql_service
from backend.app.services.quality_service import quality_service
from backend.app.services.snapshot_service import (
    DuplicateSnapshotError,
    SnapshotStorageService,
    snapshot_service,
)

client = TestClient(app)


def _repo_meta(
    full_name: str = "octo/sample",
    *,
    repository_id: int = 10001,
    stars: int = 10,
    forks: int = 2,
    open_issues: int = 1,
    is_fork: bool = False,
    parent_full_name: str = None,
    parent_id: int = None,
    source_full_name: str = None,
) -> RepositoryInfo:
    owner, name = full_name.split("/", 1)
    return RepositoryInfo(
        name=name,
        full_name=full_name,
        stars=stars,
        forks=forks,
        language="Python",
        created_at="2023-01-01T00:00:00Z",
        last_updated_at="2024-06-01T00:00:00Z",
        open_issues_count=open_issues,
        default_branch="main",
        is_archived=False,
        owner=owner,
        html_url=f"https://github.com/{full_name}",
        fetched_at="2024-06-01T00:00:00Z",
        repository_id=repository_id,
        is_fork=is_fork,
        parent_full_name=parent_full_name,
        parent_id=parent_id,
        source_full_name=source_full_name,
    )


@pytest.mark.asyncio
async def test_m25_missing_vs_genuine_zero_and_pass_status(tmp_path, monkeypatch):
    """Verify strict distinction between None/unavailable vs genuine 0 records and full PASS report."""
    monkeypatch.setattr(settings, "CONTRIBUTOR_HMAC_SECRET", "m25-secret")
    svc = SnapshotStorageService(storage_dir=str(tmp_path))

    # Case 1: Completely missing mining data -> INSUFFICIENT with unavailable None fields
    empty_res = await svc.create_snapshot(
        CreateSnapshotRequest(
            url="octo/empty-repo",
            snapshot_timestamp="2024-05-01T00:00:00Z",
            mining_data=None,
        )
    )
    q_empty = svc.get_snapshot_quality("octo/empty-repo", "2024-05-01T00:00:00Z")
    assert q_empty.overall_status == DataQualityStatus.INSUFFICIENT
    assert "repository_metadata" in q_empty.missing_fields
    assert "pull_requests" in q_empty.missing_fields
    pr_entry = next(e for e in q_empty.zero_vs_missing if e.field_name == "pull_requests")
    assert pr_entry.classification == FieldObservationKind.UNAVAILABLE
    assert pr_entry.observed_count is None

    # Case 2: Valid metadata + genuine 0 PRs/issues/commits collected -> WARNING with GENUINE_ZERO (count == 0)
    zero_mining = RepositoryMiningData(
        repository=_repo_meta("octo/brand-new", stars=0, forks=0, open_issues=0, is_fork=False),
        pull_requests=[],
        issues=[],
        commits=[],
        contributors=[],
    )
    await svc.create_snapshot(
        CreateSnapshotRequest(
            url="octo/brand-new",
            snapshot_timestamp="2024-05-02T00:00:00Z",
            mining_data=zero_mining,
        )
    )
    q_zero = svc.get_snapshot_quality("octo/brand-new", "2024-05-02T00:00:00Z")
    assert q_zero.overall_status == DataQualityStatus.WARNING
    assert "pull_requests" not in q_zero.missing_fields
    pr_zero = next(e for e in q_zero.zero_vs_missing if e.field_name == "pull_requests")
    assert pr_zero.classification == FieldObservationKind.GENUINE_ZERO
    assert pr_zero.observed_count == 0
    assert any(w for w in q_zero.incomplete_collection_warnings if "genuine zero" in w.lower())

    # Case 3: Complete non-fork, non-renamed repo with mining + historical + enrichment -> PASS
    full_mining = RepositoryMiningData(
        repository=_repo_meta("octo/healthy-complete", repository_id=55501, is_fork=False),
        pull_requests=[PullRequestRecord(id=1, number=1, title="ok", state="closed", is_merged=True, created_at="2024-01-01T00:00:00Z")],
        issues=[IssueRecord(id=2, number=2, title="ok", state="closed", created_at="2024-01-02T00:00:00Z")],
        commits=[CommitRecord(sha="abc", message="ok")],
        contributors=[ContributorRecord(id=1, login="dev1", contributions_count=5)],
    )
    full_hist = HistoricalTimelineSummary(
        repository_name="octo/healthy-complete",
        first_event_at="2024-01-01T00:00:00Z",
        last_event_at="2024-05-01T00:00:00Z",
        total_events=5,
        event_type_counts={HistoricalEventType.PUSH.value: 5},
        unique_actors_count=1,
        monthly_activity_distribution={"2024-01": 5},
        is_dormant_last_12m=False,
    )
    full_enrich = ExternalEnrichmentBundle(
        repository_full_name="octo/healthy-complete",
        collected_at="2024-05-03T00:00:00Z",
        sources_succeeded=["openssf_scorecard", "deps_dev_v3", "ecosystems"],
        scorecard=OpenSSFScorecardResult(
            repository_full_name="octo/healthy-complete",
            status=DataAvailabilityStatus.AVAILABLE,
            collected_at="2024-05-03T00:00:00Z",
            overall_score=8.0,
        ),
        deps_dev=None,
        ecosystems=None,
    )
    # Attach deps_dev & ecosystems available stubs so no sub-source missing field remains
    from backend.app.schemas.enrichment import DepsDevResult, EcosystemsResult
    full_enrich.deps_dev = DepsDevResult(
        repository_full_name="octo/healthy-complete",
        status=DataAvailabilityStatus.AVAILABLE,
        collected_at="2024-05-03T00:00:00Z",
    )
    full_enrich.ecosystems = EcosystemsResult(
        repository_full_name="octo/healthy-complete",
        status=DataAvailabilityStatus.AVAILABLE,
        collected_at="2024-05-03T00:00:00Z",
    )
    await svc.create_snapshot(
        CreateSnapshotRequest(
            url="octo/healthy-complete",
            snapshot_timestamp="2024-05-03T00:00:00Z",
            mining_data=full_mining,
            historical_timeline=full_hist,
            external_enrichment=full_enrich,
        )
    )
    q_pass = svc.get_snapshot_quality("octo/healthy-complete", "2024-05-03T00:00:00Z")
    assert q_pass.overall_status == DataQualityStatus.PASS
    assert q_pass.missing_fields == []
    assert q_pass.incomplete_collection_warnings == []


@pytest.mark.asyncio
async def test_m25_incomplete_pr_issue_collection_and_missing_enrichment(tmp_path, monkeypatch):
    """Verify truncated PR/issue pagination and enrichment failures flag INCOMPLETE status cleanly."""
    monkeypatch.setattr(settings, "CONTRIBUTOR_HMAC_SECRET", "m25-secret")
    svc = SnapshotStorageService(storage_dir=str(tmp_path))

    mining = RepositoryMiningData(
        repository=_repo_meta("octo/truncated", is_fork=False),
        pull_requests=[PullRequestRecord(id=1, number=1, title="p1", state="open", created_at="2024-01-01T00:00:00Z")],
        issues=[],
        commits=[CommitRecord(sha="abc", message="c1")],
        contributors=[ContributorRecord(id=1, login="u1", contributions_count=1)],
    )
    stats = {
        "pull_requests": CategoryCollectionStats(records_count=1, pages_fetched=3, has_more=True, status="partial"),
        "issues": CategoryCollectionStats(records_count=0, pages_fetched=0, has_more=True, status="error", error_message="HTTP 502"),
    }
    err_enrich = ExternalEnrichmentBundle(
        repository_full_name="octo/truncated",
        collected_at="2024-05-01T00:00:00Z",
        sources_errored=["openssf_scorecard"],
    )

    await svc.create_snapshot(
        CreateSnapshotRequest(
            url="octo/truncated",
            snapshot_timestamp="2024-05-01T00:00:00Z",
            mining_data=mining,
            category_stats=stats,
            external_enrichment=err_enrich,
        )
    )
    report = svc.get_snapshot_quality("octo/truncated", "2024-05-01T00:00:00Z")
    assert report.overall_status == DataQualityStatus.INCOMPLETE
    assert "issues" in report.missing_fields
    assert "external_enrichment.scorecard" in report.missing_fields

    pr_obs = next(e for e in report.zero_vs_missing if e.field_name == "pull_requests")
    iss_obs = next(e for e in report.zero_vs_missing if e.field_name == "issues")
    assert pr_obs.classification == FieldObservationKind.INCOMPLETE_PARTIAL
    assert iss_obs.classification == FieldObservationKind.ERROR
    assert any("has_more=True" in w for w in report.incomplete_collection_warnings)
    assert any("External enrichment errors" in w for w in report.incomplete_collection_warnings)


@pytest.mark.asyncio
async def test_m25_repository_rename_detection_and_identity_preservation(tmp_path, monkeypatch):
    """Verify GitHub numeric repository_id links snapshots across renames without mutating old files."""
    monkeypatch.setattr(settings, "CONTRIBUTOR_HMAC_SECRET", "m25-rename-secret")
    svc = SnapshotStorageService(storage_dir=str(tmp_path))

    # T1 saved under original name old-org/legacy-app with immutable repository_id=987654
    r1 = await svc.create_snapshot(
        CreateSnapshotRequest(
            url="old-org/legacy-app",
            snapshot_timestamp="2024-01-15T00:00:00Z",
            mining_data=RepositoryMiningData(
                repository=_repo_meta("old-org/legacy-app", repository_id=987654, stars=40),
                pull_requests=[],
                issues=[],
                commits=[CommitRecord(sha="c1", message="init")],
                contributors=[],
            ),
        )
    )
    with open(r1.stored_path, "r", encoding="utf-8") as fh:
        t1_disk_before = fh.read()

    # T2 collected after repo renamed/transferred to new-org/modern-app (same repository_id=987654!)
    r2 = await svc.create_snapshot(
        CreateSnapshotRequest(
            url="new-org/modern-app",
            snapshot_timestamp="2024-06-15T00:00:00Z",
            mining_data=RepositoryMiningData(
                repository=_repo_meta("new-org/modern-app", repository_id=987654, stars=95),
                pull_requests=[],
                issues=[],
                commits=[CommitRecord(sha="c1", message="init"), CommitRecord(sha="c2", message="renamed")],
                contributors=[],
            ),
        )
    )

    q2 = svc.get_snapshot_quality("new-org/modern-app", "2024-06-15T00:00:00Z")
    assert q2.rename_info.renamed_or_moved is True
    assert q2.rename_info.repository_id == 987654
    assert q2.rename_info.identity_source == "github_numeric_id"
    assert q2.rename_info.canonical_full_name == "new-org/modern-app"
    assert q2.rename_info.known_previous_names == ["old-org/legacy-app"]

    # Historical snapshot file T1 must remain 100% unchanged on disk
    with open(r1.stored_path, "r", encoding="utf-8") as fh:
        assert fh.read() == t1_disk_before

    # Querying snapshots under the NEW name returns BOTH T1 and T2 in order
    listed_new = svc.list_snapshots("new-org/modern-app")
    assert listed_new.count == 2
    assert [s.snapshot_timestamp for s in listed_new.snapshots] == [
        "2024-01-15T00:00:00Z",
        "2024-06-15T00:00:00Z",
    ]

    # Retrieving T1 under new name works, and comparing T1 -> T2 across rename works
    old_via_new = svc.get_snapshot_by_timestamp("new-org/modern-app", "2024-01-15T00:00:00Z")
    assert old_via_new is not None and old_via_new.repository_full_name == "old-org/legacy-app"
    cmp = svc.compare_snapshots("new-org/modern-app", "2024-01-15T00:00:00Z", "2024-06-15T00:00:00Z")
    assert cmp.stars_delta == 55

    # Attempting to save a duplicate at T1 under the new name is prevented
    with pytest.raises(DuplicateSnapshotError):
        await svc.create_snapshot(
            CreateSnapshotRequest(
                url="new-org/modern-app",
                snapshot_timestamp="2024-01-15T00:00:00Z",
                mining_data=RepositoryMiningData(
                    repository=_repo_meta("new-org/modern-app", repository_id=987654, stars=99),
                ),
            )
        )

    # Numeric ID conflict check: same requested name but different ID is NOT treated as rename
    conflict_rename, _ = quality_service.detect_rename_or_move(
        requested_name="new-org/modern-app",
        repo_meta=_repo_meta("new-org/modern-app", repository_id=111222),
        known_aliases=["old-org/legacy-app"],
        previous_repository_id=987654,
    )
    assert conflict_rename.renamed_or_moved is False
    assert "mismatch" in (conflict_rename.notes or "").lower()


def test_m25_fork_and_parent_detection_rest_graphql_and_overlap():
    """Verify REST & GraphQL transformers extract repository_id + fork parent, and cohort overlap warns."""
    rest_fork_payload = {
        "id": 777001,
        "name": "my-fork",
        "full_name": "dev/my-fork",
        "stargazers_count": 3,
        "forks_count": 0,
        "created_at": "2024-01-01T00:00:00Z",
        "updated_at": "2024-02-01T00:00:00Z",
        "open_issues_count": 0,
        "default_branch": "main",
        "archived": False,
        "fork": True,
        "parent": {"id": 444000, "full_name": "upstream/core-lib"},
        "source": {"id": 444000, "full_name": "upstream/core-lib"},
        "owner": {"login": "dev"},
    }
    rest_info = github_service._transform_to_repository_info(rest_fork_payload)
    assert rest_info.repository_id == 777001
    assert rest_info.is_fork is True
    assert rest_info.parent_full_name == "upstream/core-lib"
    assert rest_info.parent_id == 444000
    assert rest_info.source_full_name == "upstream/core-lib"

    gql_node = {
        "databaseId": 777002,
        "name": "gql-fork",
        "nameWithOwner": "dev/gql-fork",
        "stargazerCount": 1,
        "forkCount": 0,
        "isArchived": False,
        "isFork": True,
        "parent": {"databaseId": 444000, "nameWithOwner": "upstream/core-lib"},
        "createdAt": "2024-01-01T00:00:00Z",
        "updatedAt": "2024-02-01T00:00:00Z",
    }
    gql_info = graphql_service._transform_repo_info(gql_node, "dev", "gql-fork", "2024-02-01T00:00:00Z")
    assert gql_info.repository_id == 777002
    assert gql_info.is_fork is True
    assert gql_info.parent_full_name == "upstream/core-lib"
    assert gql_info.parent_id == 444000

    # Fork isolation check
    fork_meta, warn = quality_service.detect_fork(rest_info)
    assert fork_meta.fork_classification == "fork"
    assert "avoid combining fork activity with parent" in warn.lower()

    # Cohort overlap detection when both fork and parent appear together
    parent_info = _repo_meta("upstream/core-lib", repository_id=444000, is_fork=False)
    overlap_warnings = quality_service.check_fork_parent_overlap([parent_info, rest_info])
    assert len(overlap_warnings) == 1
    assert "upstream/core-lib" in overlap_warnings[0]


def test_m25_api_endpoints_and_legacy_snapshot_read_only_quality(tmp_path, monkeypatch):
    """Verify /api/snapshots/quality (including legacy pre-M2.5 snapshot), /identity, and /quality/evaluate."""
    monkeypatch.setattr(snapshot_service, "storage_dir", str(tmp_path))
    monkeypatch.setattr(settings, "CONTRIBUTOR_HMAC_SECRET", "m25-api-secret")

    # Write a legacy pre-M2.5 snapshot file without `quality_report`
    legacy_dir = tmp_path / "octo__legacy-snap"
    legacy_dir.mkdir(parents=True, exist_ok=True)
    legacy_file = legacy_dir / "octo__legacy-snap__20240301T000000Z.json"
    legacy_payload = {
        "snapshot_id": "octo__legacy-snap__20240301T000000Z",
        "schema_version": "m2.4.v1",
        "repository_full_name": "octo/legacy-snap",
        "snapshot_timestamp": "2024-03-01T00:00:00Z",
        "created_at": "2024-03-01T00:00:00Z",
        "collection_source": "provided",
        "collection_status": "partial",
        "repository_metadata": _repo_meta("octo/legacy-snap", repository_id=33311, is_fork=True, parent_full_name="org/upstream").model_dump(),
        "commits_count": 2,
        "pull_requests": [],
        "issues": [],
        "commits": [{"sha": "a1", "message": "m1"}, {"sha": "a2", "message": "m2"}],
        "contributors": [],
        "data_availability": {
            "domain_statuses": {"repository_metadata": "available", "pull_requests": "available", "issues": "available", "commits": "available", "contributors": "available", "historical_activity": "unavailable", "external_enrichment": "unavailable"},
            "available_domains": ["repository_metadata", "pull_requests", "issues", "commits", "contributors"],
            "missing_domains": ["historical_activity", "external_enrichment"],
            "coverage_ratio": 0.7143,
        },
        "quality_report": None,
    }
    legacy_raw_before = json.dumps(legacy_payload, indent=2)
    legacy_file.write_text(legacy_raw_before, encoding="utf-8")

    # Retrieve quality on legacy snapshot -> succeeds AND keeps file untouched on disk
    q_res = client.get("/api/snapshots/quality?url=octo/legacy-snap&timestamp=2024-03-01T00:00:00Z")
    assert q_res.status_code == 200
    q_body = q_res.json()["report"]
    assert q_body["fork_info"]["is_fork"] is True
    assert q_body["fork_info"]["parent_full_name"] == "org/upstream"
    assert legacy_file.read_text(encoding="utf-8") == legacy_raw_before

    # POST /api/quality/evaluate directly
    eval_res = client.post(
        "/api/quality/evaluate",
        json={
            "url": "octo/new-name",
            "previous_full_name": "octo/old-name",
            "mining_data": RepositoryMiningData(
                repository=_repo_meta("octo/new-name", repository_id=88888, is_fork=False)
            ).model_dump(),
        },
    )
    assert eval_res.status_code == 200
    assert eval_res.json()["report"]["rename_info"]["renamed_or_moved"] is True

    # GET /api/snapshots/identity
    id_res = client.get("/api/snapshots/identity?url=octo/legacy-snap")
    assert id_res.status_code == 200
    assert id_res.json()["success"] is True
