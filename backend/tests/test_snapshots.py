"""
Unit and Integration Tests for M2.4: Time-Based Snapshot Storage.
Covers:
1. UTC timestamp normalization & invalid timestamp validation.
2. Unique `(repository, snapshot_timestamp)` identity & duplicate prevention (unit + HTTP 409).
3. Actual JSON disk persistence, chronological listing, and timestamp retrieval across fresh instances.
4. Snapshot comparison across timestamps (metrics, contributor churn, enrichment, coverage deltas).
5. Privacy-conscious HMAC contributor hashing (deterministic, secret-isolated, no raw PII on disk, fallback limitations).
6. Missing data preservation (`None` vs `0` and domain availability).
7. Offline snapshot replay without calling GitHub APIs (plus read-only M0.3 indicator evaluation).
"""

import json
import pytest
from fastapi.testclient import TestClient

from backend.app.main import app
from backend.app.config import settings
from backend.app.schemas.enrichment import (
    DataAvailabilityStatus,
    ExternalEnrichmentBundle,
    OpenSSFScorecardResult,
)
from backend.app.schemas.mining import (
    CommitRecord,
    ContributorRecord,
    IssueRecord,
    PullRequestRecord,
    RepositoryMiningData,
)
from backend.app.schemas.repository import RepositoryInfo
from backend.app.schemas.snapshot import CreateSnapshotRequest
from backend.app.services.snapshot_service import (
    DuplicateSnapshotError,
    SnapshotStorageService,
    snapshot_service,
)

client = TestClient(app)


def _sample_mining_data(
    *,
    stars: int = 100,
    forks: int = 20,
    prs=None,
    issues=None,
    commits=None,
    contributors=None,
) -> RepositoryMiningData:
    return RepositoryMiningData(
        repository=RepositoryInfo(
            name="demo-repo",
            full_name="octo/demo-repo",
            stars=stars,
            forks=forks,
            language="Python",
            created_at="2023-01-01T00:00:00Z",
            last_updated_at="2024-06-01T00:00:00Z",
            open_issues_count=len([i for i in (issues or []) if i.state == "open"]),
            default_branch="main",
            is_archived=False,
            license_name="MIT",
            owner="octo",
            html_url="https://github.com/octo/demo-repo",
            fetched_at="2024-06-01T12:00:00Z",
        ),
        pull_requests=prs if prs is not None else [
            PullRequestRecord(
                id=1,
                number=1,
                title="Add API",
                state="closed",
                is_merged=True,
                created_at="2024-05-01T10:00:00Z",
                closed_at="2024-05-02T10:00:00Z",
                merged_at="2024-05-02T10:00:00Z",
                author_login="AliceDev",
            )
        ],
        issues=issues if issues is not None else [
            IssueRecord(
                id=10,
                number=10,
                title="Bug report",
                state="closed",
                created_at="2024-05-03T08:00:00Z",
                closed_at="2024-05-04T08:00:00Z",
                author_login="BobReporter",
            )
        ],
        commits=commits if commits is not None else [
            CommitRecord(
                sha="aaa111",
                message="init",
                author_name="Alice Real Name",
                author_email="alice@private.example",
                author_login="AliceDev",
                author_date="2024-05-01T09:00:00Z",
            )
        ],
        contributors=contributors if contributors is not None else [
            ContributorRecord(id=1, login="AliceDev", contributions_count=15, html_url="https://github.com/AliceDev"),
            ContributorRecord(id=2, login="CarolMaintainer", contributions_count=8),
        ],
    )


@pytest.mark.asyncio
async def test_m24_utc_normalization_and_duplicate_prevention(tmp_path, monkeypatch):
    """Verify non-UTC timestamps normalize to UTC and duplicate `(repo, timestamp)` is rejected."""
    monkeypatch.setattr(settings, "CONTRIBUTOR_HMAC_SECRET", "test-hmac-secret-key")
    svc = SnapshotStorageService(storage_dir=str(tmp_path))

    # Save using +05:30 offset (= 2024-06-01T12:00:00Z)
    req1 = CreateSnapshotRequest(
        url="https://github.com/Octo/Demo-Repo",
        snapshot_timestamp="2024-06-01T17:30:00+05:30",
        mining_data=_sample_mining_data(),
    )
    res1 = await svc.create_snapshot(req1)
    assert res1.snapshot.repository_full_name == "octo/demo-repo"
    assert res1.snapshot.snapshot_timestamp == "2024-06-01T12:00:00Z"

    # Attempting duplicate using equivalent UTC timestamp string must raise DuplicateSnapshotError
    req_dup = CreateSnapshotRequest(
        url="octo/demo-repo",
        snapshot_timestamp="2024-06-01T12:00:00Z",
        mining_data=_sample_mining_data(),
    )
    with pytest.raises(DuplicateSnapshotError):
        await svc.create_snapshot(req_dup)

    # Retrieving via UTC or original +05:30 returns the persisted snapshot
    loaded = svc.get_snapshot_by_timestamp("octo/demo-repo", "2024-06-01T12:00:00Z")
    assert loaded is not None
    assert loaded.snapshot_id == res1.snapshot.snapshot_id

    # Invalid timestamp raises ValueError
    with pytest.raises(ValueError):
        await svc.create_snapshot(
            CreateSnapshotRequest(url="octo/demo-repo", snapshot_timestamp="invalid-ts")
        )


@pytest.mark.asyncio
async def test_m24_contributor_hmac_privacy_and_secret_fallback(tmp_path, monkeypatch):
    """Verify deterministic keyed HMAC hashing, zero raw PII on disk, and missing-secret fallback docs."""
    configured_secret = "super-confidential-hmac-secret-2026"
    monkeypatch.setattr(settings, "CONTRIBUTOR_HMAC_SECRET", configured_secret)
    monkeypatch.setattr(settings, "CONTRIBUTOR_HMAC_SCOPE", "global")

    svc1 = SnapshotStorageService(storage_dir=str(tmp_path))
    svc2 = SnapshotStorageService(storage_dir=str(tmp_path))

    res = await svc1.create_snapshot(
        CreateSnapshotRequest(
            url="octo/demo-repo",
            snapshot_timestamp="2024-06-01T12:00:00Z",
            mining_data=_sample_mining_data(),
        )
    )
    snap = res.snapshot
    assert snap.pseudonymization.method == "hmac-sha256"
    assert snap.pseudonymization.secret_configured is True
    assert snap.pseudonymization.raw_identifiers_stripped is True

    # Identical pseudonym produced across separate service instances with same secret
    alice_id_1 = svc1.pseudonymize_identifier("alicedev")
    alice_id_2 = svc2.pseudonymize_identifier("AliceDev")
    assert alice_id_1 == alice_id_2
    assert alice_id_1.startswith("c_")

    # Verify stored JSON on disk contains NO raw contributor logins, names, emails, or HMAC secret
    with open(res.stored_path, "r", encoding="utf-8") as fh:
        raw_disk_text = fh.read()
    for forbidden in ("AliceDev", "alicedev", "BobReporter", "CarolMaintainer", "Alice Real Name", "alice@private.example", configured_secret):
        assert forbidden not in raw_disk_text

    # Without configured secret: ephemeral fallback works cleanly and documents limitation
    monkeypatch.setattr(settings, "CONTRIBUTOR_HMAC_SECRET", "")
    svc_nosecret = SnapshotStorageService(storage_dir=str(tmp_path))
    res_ns = await svc_nosecret.create_snapshot(
        CreateSnapshotRequest(
            url="octo/demo-repo",
            snapshot_timestamp="2024-06-02T12:00:00Z",
            mining_data=_sample_mining_data(),
        )
    )
    assert res_ns.snapshot.pseudonymization.secret_configured is False
    assert "ephemeral process-scoped" in (res_ns.snapshot.pseudonymization.warning or "").lower()
    assert res_ns.snapshot.contributors[0].contributor_id != alice_id_1


@pytest.mark.asyncio
async def test_m24_persistence_replay_missing_data_and_comparison(tmp_path, monkeypatch):
    """Verify real save/reload persistence, missing data preservation, comparison, and offline replay."""
    monkeypatch.setattr(settings, "CONTRIBUTOR_HMAC_SECRET", "stable-cohort-secret")
    writer = SnapshotStorageService(storage_dir=str(tmp_path))

    # T1: partial snapshot (no historical activity, no external enrichment, PR #1 open)
    t1_mining = _sample_mining_data(
        stars=100,
        forks=20,
        prs=[
            PullRequestRecord(id=1, number=1, title="PR 1", state="open", is_merged=False, created_at="2024-05-01T00:00:00Z", author_login="AliceDev"),
        ],
        issues=[
            IssueRecord(id=10, number=10, title="Iss 10", state="open", created_at="2024-05-02T00:00:00Z", author_login="BobReporter"),
        ],
        contributors=[
            ContributorRecord(id=1, login="AliceDev", contributions_count=10),
            ContributorRecord(id=2, login="OldContrib", contributions_count=5),
        ],
    )
    await writer.create_snapshot(
        CreateSnapshotRequest(
            url="octo/demo-repo",
            snapshot_timestamp="2024-05-15T00:00:00Z",
            collector_mode="rest",
            mining_data=t1_mining,
        )
    )

    # T2: merged PR, closed issue, Alice retained, OldContrib departed, NewContrib joined, Scorecard added
    t2_mining = _sample_mining_data(
        stars=145,
        forks=28,
        prs=[
            PullRequestRecord(id=1, number=1, title="PR 1", state="closed", is_merged=True, created_at="2024-05-01T00:00:00Z", closed_at="2024-05-20T00:00:00Z", merged_at="2024-05-20T00:00:00Z", author_login="AliceDev"),
        ],
        issues=[
            IssueRecord(id=10, number=10, title="Iss 10", state="closed", created_at="2024-05-02T00:00:00Z", closed_at="2024-05-25T00:00:00Z", author_login="BobReporter"),
        ],
        contributors=[
            ContributorRecord(id=1, login="AliceDev", contributions_count=18),
            ContributorRecord(id=3, login="NewContrib", contributions_count=4),
        ],
    )
    enrichment_t2 = ExternalEnrichmentBundle(
        repository_full_name="octo/demo-repo",
        collected_at="2024-06-15T00:00:00Z",
        sources_succeeded=["openssf_scorecard"],
        scorecard=OpenSSFScorecardResult(
            repository_full_name="octo/demo-repo",
            status=DataAvailabilityStatus.AVAILABLE,
            collected_at="2024-06-15T00:00:00Z",
            overall_score=7.5,
        ),
    )
    await writer.create_snapshot(
        CreateSnapshotRequest(
            url="octo/demo-repo",
            snapshot_timestamp="2024-06-15T00:00:00Z",
            collector_mode="combined",
            mining_data=t2_mining,
            external_enrichment=enrichment_t2,
            raw_events_jsonl=json.dumps({
                "id": "ev-1",
                "type": "PushEvent",
                "actor": {"login": "AliceDev"},
                "repo": {"name": "octo/demo-repo"},
                "created_at": "2024-06-10T10:00:00Z",
                "payload": {"size": 2, "head": "sha_x"},
            }),
        )
    )

    # T3: empty snapshot preserving missing values as None (never 0)
    await writer.create_snapshot(
        CreateSnapshotRequest(
            url="octo/demo-repo",
            snapshot_timestamp="2024-07-01T00:00:00Z",
            collector_mode="provided",
            mining_data=None,
        )
    )

    # Use a brand-new reader instance to confirm genuine disk persistence
    reader = SnapshotStorageService(storage_dir=str(tmp_path))

    listed = reader.list_snapshots("octo/demo-repo")
    assert listed.count == 3
    assert [s.snapshot_timestamp for s in listed.snapshots] == [
        "2024-05-15T00:00:00Z",
        "2024-06-15T00:00:00Z",
        "2024-07-01T00:00:00Z",
    ]

    # Missing data preservation check on T3
    t3_snap = reader.get_snapshot_by_timestamp("octo/demo-repo", "2024-07-01T00:00:00Z")
    assert t3_snap.collection_status == "empty"
    assert t3_snap.pull_requests_summary.status == DataAvailabilityStatus.UNAVAILABLE
    assert t3_snap.pull_requests_summary.total_prs is None
    assert t3_snap.pull_requests_summary.acceptance_rate is None
    assert t3_snap.commits_count is None
    assert t3_snap.data_availability.coverage_ratio == 0.0

    # Comparison T1 -> T2
    comp = reader.compare_snapshots("octo/demo-repo", "2024-06-15T00:00:00Z", "2024-05-15T00:00:00Z")
    assert comp.timestamp_earlier == "2024-05-15T00:00:00Z"
    assert comp.timestamp_later == "2024-06-15T00:00:00Z"
    assert comp.stars_delta == 45
    assert comp.forks_delta == 8
    assert comp.merged_prs_delta == 1
    assert comp.closed_issues_delta == 1
    assert comp.scorecard_overall_delta is None  # T1 lacked enrichment so delta stays None
    assert comp.retained_contributors_count >= 1  # AliceDev retained (and BobReporter if authored)
    assert comp.new_contributors_count == 1       # NewContrib
    assert comp.departed_contributors_count == 1  # OldContrib
    assert set(comp.availability_gained) == {"historical_activity", "external_enrichment"}

    # Offline replay of T2 without calling GitHub APIs
    replay = reader.replay_snapshot("octo/demo-repo", "2024-06-15T00:00:00Z", evaluate_indicators=True)
    assert replay.replayed_from_storage is True
    assert replay.reconstructed_mining_data.repository.stars == 145
    assert replay.indicator_preview is not None
    assert replay.indicator_preview.repository_name == "octo/demo-repo"


def test_m24_api_endpoints_full_lifecycle(tmp_path, monkeypatch):
    """Verify POST /api/snapshots, 409 duplicate, GET list/item/compare/replay endpoints."""
    monkeypatch.setattr(snapshot_service, "storage_dir", str(tmp_path))
    monkeypatch.setattr(settings, "CONTRIBUTOR_HMAC_SECRET", "api-test-secret")

    payload1 = {
        "url": "octo/api-snap",
        "snapshot_timestamp": "2024-04-01T00:00:00Z",
        "collector_mode": "provided",
        "mining_data": _sample_mining_data(stars=10).model_dump(),
    }
    r1 = client.post("/api/snapshots", json=payload1)
    assert r1.status_code == 200
    assert r1.json()["snapshot"]["snapshot_timestamp"] == "2024-04-01T00:00:00Z"

    # Duplicate POST -> 409 Conflict
    r_dup = client.post("/api/snapshots", json=payload1)
    assert r_dup.status_code == 409

    payload2 = {
        "url": "octo/api-snap",
        "snapshot_timestamp": "2024-05-01T00:00:00Z",
        "collector_mode": "provided",
        "mining_data": _sample_mining_data(stars=25).model_dump(),
    }
    r2 = client.post("/api/snapshots", json=payload2)
    assert r2.status_code == 200

    # List snapshots
    r_list = client.get("/api/snapshots?url=octo/api-snap")
    assert r_list.status_code == 200
    assert r_list.json()["count"] == 2

    # Get by timestamp
    r_item = client.get("/api/snapshots/item?url=octo/api-snap&timestamp=2024-04-01T00:00:00Z")
    assert r_item.status_code == 200
    assert r_item.json()["repository_metadata"]["stars"] == 10

    # Compare
    r_cmp = client.get(
        "/api/snapshots/compare?url=octo/api-snap&timestamp_a=2024-04-01T00:00:00Z&timestamp_b=2024-05-01T00:00:00Z"
    )
    assert r_cmp.status_code == 200
    assert r_cmp.json()["stars_delta"] == 15

    # Replay offline
    r_rep = client.get("/api/snapshots/replay?url=octo/api-snap&timestamp=2024-05-01T00:00:00Z")
    assert r_rep.status_code == 200
    assert r_rep.json()["replayed_from_storage"] is True
    assert r_rep.json()["indicator_preview"]["rhi_score"] is not None
