"""
Unit and integration tests for M0.2: GH Archive Historical Event Ingestion.
"""

import json
import pytest
from unittest.mock import MagicMock
from fastapi.testclient import TestClient

from backend.app.main import app
from backend.app.schemas.archive import (
    HistoricalEventType,
    GHArchiveIngestionRequest,
    BigQueryHistoricalRequest,
)
from backend.app.services.archive_service import archive_service
from backend.app.services.bigquery_archive_service import BigQueryGHArchiveService

client = TestClient(app)


@pytest.fixture
def sample_jsonl_events():
    events = [
        # PushEvent
        {
            "id": "ev-101",
            "type": "PushEvent",
            "actor": {"login": "dev1"},
            "repo": {"name": "test-org/history-repo"},
            "created_at": "2023-01-15T10:00:00Z",
            "payload": {"size": 2, "head": "sha123"},
        },
        # PullRequestEvent (opened)
        {
            "id": "ev-102",
            "type": "PullRequestEvent",
            "actor": {"login": "dev2"},
            "repo": {"name": "test-org/history-repo"},
            "created_at": "2023-02-10T11:00:00Z",
            "payload": {"action": "opened", "pull_request": {"number": 1, "merged": False, "state": "open"}},
        },
        # PullRequestEvent (merged)
        {
            "id": "ev-103",
            "type": "PullRequestEvent",
            "actor": {"login": "lead"},
            "repo": {"name": "test-org/history-repo"},
            "created_at": "2023-02-12T14:00:00Z",
            "payload": {"action": "closed", "pull_request": {"number": 1, "merged": True, "state": "closed"}},
        },
        # IssuesEvent
        {
            "id": "ev-104",
            "type": "IssuesEvent",
            "actor": {"login": "userA"},
            "repo": {"name": "test-org/history-repo"},
            "created_at": "2023-03-01T09:00:00Z",
            "payload": {"action": "opened", "issue": {"number": 5, "state": "open"}},
        },
        # IssueCommentEvent
        {
            "id": "ev-105",
            "type": "IssueCommentEvent",
            "actor": {"login": "lead"},
            "repo": {"name": "test-org/history-repo"},
            "created_at": "2023-03-02T10:00:00Z",
            "payload": {"action": "created", "comment": {"id": 999}},
        },
        # WatchEvent
        {
            "id": "ev-106",
            "type": "WatchEvent",
            "actor": {"login": "stargazer1"},
            "repo": {"name": "test-org/history-repo"},
            "created_at": "2023-04-01T12:00:00Z",
            "payload": {"action": "started"},
        },
        # Duplicate of ev-101
        {
            "id": "ev-101",
            "type": "PushEvent",
            "actor": {"login": "dev1"},
            "repo": {"name": "test-org/history-repo"},
            "created_at": "2023-01-15T10:00:00Z",
            "payload": {"size": 2},
        },
        # Event from a different repository (should be filtered out)
        {
            "id": "ev-999",
            "type": "PushEvent",
            "actor": {"login": "other"},
            "repo": {"name": "other-org/other-repo"},
            "created_at": "2023-01-15T10:00:00Z",
            "payload": {"size": 1},
        },
    ]
    return "\n".join(json.dumps(e) for e in events)


@pytest.mark.asyncio
async def test_gh_archive_ingestion_and_normalization(sample_jsonl_events):
    """Verify event normalization, filtering, and deduplication from GH Archive JSONL."""
    req = GHArchiveIngestionRequest(
        repository_name="test-org/history-repo",
        raw_events_jsonl=sample_jsonl_events,
    )

    resp = await archive_service.ingest_events(req)

    assert resp.success is True
    assert resp.repository_name == "test-org/history-repo"
    assert resp.records_ingested == 8
    assert resp.unique_records_retained == 6
    assert resp.duplicate_records_dropped == 1

    # Verify event types processed
    types_found = {ev.type for ev in resp.events}
    assert HistoricalEventType.PUSH in types_found
    assert HistoricalEventType.PULL_REQUEST in types_found
    assert HistoricalEventType.ISSUES in types_found
    assert HistoricalEventType.ISSUE_COMMENT in types_found
    assert HistoricalEventType.WATCH in types_found

    # Verify timeline summary
    summary = resp.timeline_summary
    assert summary.total_events == 6
    assert summary.unique_actors_count >= 4
    assert summary.first_event_at == "2023-01-15T10:00:00Z"
    assert summary.last_event_at == "2023-04-01T12:00:00Z"
    assert "2023-01" in summary.monthly_activity_distribution


@pytest.mark.asyncio
async def test_date_range_filtering(sample_jsonl_events):
    """Verify date range filtering bounds event retention."""
    req = GHArchiveIngestionRequest(
        repository_name="test-org/history-repo",
        raw_events_jsonl=sample_jsonl_events,
        start_date="2023-02-01",
        end_date="2023-03-15",
    )

    resp = await archive_service.ingest_events(req)
    # Only February & March events should be included (ev-102, ev-103, ev-104, ev-105)
    assert resp.unique_records_retained == 4
    for ev in resp.events:
        assert "2023-02" in ev.created_at or "2023-03" in ev.created_at


@pytest.mark.asyncio
async def test_archive_conversion_to_mining_data_and_indicators(sample_jsonl_events):
    """Verify that GH Archive events convert directly into M0.3-compatible mining data."""
    from backend.app.services.indicator_service import indicator_service
    from backend.app.services.survival_service import survival_service

    req = GHArchiveIngestionRequest(
        repository_name="test-org/history-repo",
        raw_events_jsonl=sample_jsonl_events,
    )
    resp = await archive_service.ingest_events(req)
    mining_data = archive_service.to_mining_data(resp)

    assert mining_data.repository is not None
    assert mining_data.repository.full_name == "test-org/history-repo"
    assert len(mining_data.pull_requests) >= 1
    assert len(mining_data.issues) >= 1
    assert len(mining_data.commits) >= 1

    # Pass directly to M0.3 Indicator Service
    ind_res = indicator_service.calculate_indicators(mining_data.model_dump())
    assert ind_res.repository_name == "test-org/history-repo"
    assert "A1" in ind_res.metrics

    # Pass to M0.4 Survival Service
    surv_res = survival_service.assess_single_repository(mining_data.repository.model_dump())
    assert surv_res.repository_name == "test-org/history-repo"
    assert surv_res.observed_lifespan_days >= 0



def test_api_archive_ingest_endpoint(sample_jsonl_events):
    """Test POST /api/archive/ingest endpoint."""
    payload = {
        "repository_name": "test-org/history-repo",
        "raw_events_jsonl": sample_jsonl_events,
    }

    response = client.post("/api/archive/ingest", json=payload)
    assert response.status_code == 200
    body = response.json()
    assert body["success"] is True
    assert body["unique_records_retained"] == 6
    assert "timeline_summary" in body
    assert body["timeline_summary"]["total_events"] == 6


# =====================================================================
# M2.2 Tests: BigQuery GH Archive Pipeline, Monthly Aggregation & Time-t Reconstruction
# =====================================================================

class _FakeBigQueryJob:
    def __init__(self, rows=None, total_bytes_processed=1024 * 1024):
        self._rows = rows or []
        self.total_bytes_processed = total_bytes_processed

    def result(self):
        return list(self._rows)


class _FakeBigQueryClient:
    def __init__(self, rows=None, total_bytes_processed=1024 * 1024, raise_on_exec=None):
        self.rows = rows or []
        self.total_bytes_processed = total_bytes_processed
        self.raise_on_exec = raise_on_exec
        self.calls = []

    def query(self, sql, job_config=None):
        self.calls.append((sql, job_config))
        if job_config and getattr(job_config, "dry_run", False):
            return _FakeBigQueryJob(rows=[], total_bytes_processed=self.total_bytes_processed)
        if self.raise_on_exec is not None:
            raise self.raise_on_exec
        return _FakeBigQueryJob(rows=self.rows, total_bytes_processed=self.total_bytes_processed)


@pytest.mark.asyncio
async def test_m22_utc_normalization_invalid_timestamps_and_none_id_duplicates():
    """Verify UTC offset conversion, invalid/missing timestamp filtering, and None-ID deduplication."""
    raw_lines = "\n".join([
        json.dumps({
            "id": "ev-tz",
            "type": "PushEvent",
            "actor": {"login": "alice"},
            "repo": {"name": "Octo/Demo"},
            "created_at": "2024-03-15T23:30:00+05:30",  # converts to 2024-03-15T18:00:00Z
            "payload": {"size": 3, "head": "sha_tz"},
        }),
        json.dumps({
            "id": None,
            "type": "IssuesEvent",
            "actor": {"login": "bob"},
            "repo": {"name": "octo/demo"},
            "created_at": "2024-03-15T12:00:00Z",
            "payload": {"action": "opened", "issue": {"number": 4, "state": "open"}},
        }),
        json.dumps({
            "id": None,
            "type": "IssuesEvent",
            "actor": {"login": "bob"},
            "repo": {"name": "octo/demo"},
            "created_at": "2024-03-15T12:00:00Z",  # identical fallback composite key -> duplicate!
            "payload": {"action": "opened", "issue": {"number": 4, "state": "open"}},
        }),
        json.dumps({
            "id": "ev-bad-ts",
            "type": "PushEvent",
            "actor": {"login": "bob"},
            "repo": {"name": "octo/demo"},
            "created_at": "not-a-valid-timestamp",
            "payload": {"size": 1},
        }),
        json.dumps({
            "id": "ev-missing-ts",
            "type": "PushEvent",
            "actor": {"login": "bob"},
            "repo": {"name": "octo/demo"},
            "payload": {"size": 1},
        }),
    ])

    req = GHArchiveIngestionRequest(
        repository_name="octo/demo",
        start_date="2024-03-15",
        end_date="2024-03-15",  # Inclusive end-of-day check
        raw_events_jsonl=raw_lines,
    )
    resp = await archive_service.ingest_events(req)

    assert resp.unique_records_retained == 2
    assert resp.duplicate_records_dropped == 1
    assert resp.invalid_records_dropped == 2
    # Check UTC conversion & chronological sorting
    assert resp.events[0].created_at == "2024-03-15T12:00:00Z"
    assert resp.events[1].created_at == "2024-03-15T18:00:00Z"


def test_m22_bigquery_mocked_collection_monthly_agg_and_snapshot_replay(tmp_path):
    """Verify parameterized SQL, dry-run cost estimation, monthly aggregation, and snapshot replay."""
    bq_rows = [
        # PushEvent in Jan
        {
            "id": "bq-1",
            "type": "PushEvent",
            "actor_login": "dev1",
            "repo_name": "octo/platform",
            "created_at": "2024-01-10T08:00:00Z",
            "push_size": "4",
            "push_head": "sha111",
        },
        # Duplicate of bq-1
        {
            "id": "bq-1",
            "type": "PushEvent",
            "actor_login": "dev1",
            "repo_name": "octo/platform",
            "created_at": "2024-01-10T08:00:00Z",
            "push_size": "4",
            "push_head": "sha111",
        },
        # PullRequestEvent opened in Jan
        {
            "id": "bq-2",
            "type": "PullRequestEvent",
            "actor_login": "dev2",
            "repo_name": "octo/platform",
            "created_at": "2024-01-20T09:00:00Z",
            "payload_action": "opened",
            "pr_number": "12",
            "pr_merged": "false",
            "pr_state": "open",
        },
        # PullRequestEvent merged in Feb
        {
            "id": "bq-3",
            "type": "PullRequestEvent",
            "actor_login": "maintainer",
            "repo_name": "octo/platform",
            "created_at": "2024-02-05T15:30:00Z",
            "payload_action": "closed",
            "pr_number": "12",
            "pr_merged": "true",
            "pr_state": "closed",
        },
        # IssuesEvent in Feb
        {
            "id": "bq-4",
            "type": "IssuesEvent",
            "actor_login": "user3",
            "repo_name": "octo/platform",
            "created_at": "2024-02-12T10:00:00Z",
            "payload_action": "closed",
            "issue_number": "9",
            "issue_state": "closed",
        },
        # Wrong repository row (must be filtered out client-side too)
        {
            "id": "bq-other",
            "type": "PushEvent",
            "actor_login": "intruder",
            "repo_name": "other/repo",
            "created_at": "2024-01-15T00:00:00Z",
            "push_size": "1",
        },
        # Invalid timestamp row
        {
            "id": "bq-bad",
            "type": "PushEvent",
            "actor_login": "dev1",
            "repo_name": "octo/platform",
            "created_at": "invalid-date",
        },
    ]

    service = BigQueryGHArchiveService(storage_dir=str(tmp_path))
    fake_client = _FakeBigQueryClient(rows=bq_rows, total_bytes_processed=2 * 1024 * 1024)

    req = BigQueryHistoricalRequest(
        repository_name="https://github.com/Octo/Platform",
        start_date="2024-01-01",
        end_date="2024-02-28",
        event_types=[
            HistoricalEventType.PUSH,
            HistoricalEventType.PULL_REQUEST,
            HistoricalEventType.ISSUES,
        ],
        save_snapshot=True,
        use_stored_snapshot=True,
    )

    res = service.collect_historical_events(req, bq_client=fake_client)
    assert res.success is True
    assert res.source == "bigquery"
    assert res.repository_name == "octo/platform"
    assert res.unique_records_retained == 4
    assert res.duplicate_records_dropped == 1
    assert res.invalid_records_dropped == 1

    # Verify dry-run + live execution SQL parameterization and partition pruning
    assert len(fake_client.calls) == 2
    dry_sql, dry_cfg = fake_client.calls[0]
    assert "_TABLE_SUFFIX BETWEEN @start_suffix AND @end_suffix" in dry_sql
    assert "LOWER(repo.name) = @repository_name" in dry_sql
    assert dry_cfg.dry_run is True
    assert dry_cfg.use_query_cache is True
    assert res.cost_estimate.dry_run_executed is True
    assert res.cost_estimate.estimated_bytes_processed == 2 * 1024 * 1024
    assert res.cost_estimate.start_suffix == "20240101"
    assert res.cost_estimate.end_suffix == "20240228"

    # Verify monthly aggregation
    assert len(res.monthly_activity) == 2
    jan, feb = res.monthly_activity[0], res.monthly_activity[1]
    assert jan.month == "2024-01"
    assert jan.push_events == 1
    assert jan.commits_count == 4
    assert jan.pull_request_events == 1
    assert jan.prs_opened == 1
    assert jan.unique_actors_count == 2

    assert feb.month == "2024-02"
    assert feb.pull_request_events == 1
    assert feb.prs_merged == 1
    assert feb.issues_events == 1
    assert feb.issues_closed == 1

    # Verify snapshot persisted and second call replays locally without hitting BigQuery
    assert res.stored_snapshot_path is not None
    snapshots = service.list_snapshots()
    assert len(snapshots) == 1
    assert snapshots[0]["unique_records_retained"] == 4

    replay = service.collect_historical_events(req, bq_client=fake_client)
    assert replay.source == "local_snapshot"
    assert len(fake_client.calls) == 2  # No additional BigQuery calls made!


def test_m22_bigquery_dry_run_budget_guard_and_error_handling(tmp_path):
    """Verify dry-run-only mode, bytes-billed budget guard rejection, and query error resilience."""
    service = BigQueryGHArchiveService(storage_dir=str(tmp_path))

    # 1. Dry-run-only mode executes only dry-run without reading rows
    fake_dry = _FakeBigQueryClient(total_bytes_processed=500_000)
    dry_req = BigQueryHistoricalRequest(
        repository_name="octo/platform",
        start_date="2024-01-01",
        end_date="2024-01-31",
        dry_run_only=True,
    )
    dry_res = service.collect_historical_events(dry_req, bq_client=fake_dry)
    assert dry_res.success is True
    assert dry_res.source == "dry_run"
    assert len(fake_dry.calls) == 1

    # 2. Exceeding max_bytes_billed aborts execution safely
    expensive_client = _FakeBigQueryClient(total_bytes_processed=10_000_000)
    over_req = BigQueryHistoricalRequest(
        repository_name="octo/platform",
        start_date="2024-01-01",
        end_date="2024-01-31",
        max_bytes_billed=1_000_000,
        use_stored_snapshot=False,
    )
    over_res = service.collect_historical_events(over_req, bq_client=expensive_client)
    assert over_res.success is False
    assert over_res.cost_estimate.within_budget is False
    assert "exceeds maximum_bytes_billed" in over_res.message
    assert len(expensive_client.calls) == 1  # Actual query was NOT run

    # 3. Runtime BigQuery execution failure returns clean error response
    failing_client = _FakeBigQueryClient(
        total_bytes_processed=100_000,
        raise_on_exec=RuntimeError("BigQuery quota or permission error"),
    )
    fail_res = service.collect_historical_events(
        BigQueryHistoricalRequest(
            repository_name="octo/platform",
            start_date="2024-01-01",
            end_date="2024-01-31",
            use_stored_snapshot=False,
        ),
        bq_client=failing_client,
    )
    assert fail_res.success is False
    assert fail_res.source == "error"
    assert "BigQuery query execution failed" in fail_res.message

    # 4. Missing credentials/library returns clean error without crashing
    no_cred_res = service.collect_historical_events(
        BigQueryHistoricalRequest(
            repository_name="octo/platform",
            start_date="2024-01-01",
            end_date="2024-01-31",
            use_stored_snapshot=False,
        ),
        bq_client=None,
    )
    assert no_cred_res.success is False
    assert no_cred_res.source == "error"


def test_m22_temporal_reconstruction_at_time_t_and_m03_compatibility(tmp_path):
    """Verify reconstructing state at historical cutoff t prevents future-event leakage."""
    from backend.app.services.indicator_service import indicator_service

    service = BigQueryGHArchiveService(storage_dir=str(tmp_path))
    bq_rows = [
        {
            "id": "e1",
            "type": "PullRequestEvent",
            "actor_login": "dev1",
            "repo_name": "octo/time-travel",
            "created_at": "2024-01-10T10:00:00Z",
            "payload_action": "opened",
            "pr_number": "7",
            "pr_merged": "false",
            "pr_state": "open",
        },
        {
            "id": "e2",
            "type": "PullRequestEvent",
            "actor_login": "lead",
            "repo_name": "octo/time-travel",
            "created_at": "2024-02-01T10:00:00Z",
            "payload_action": "closed",
            "pr_number": "7",
            "pr_merged": "true",
            "pr_state": "closed",
        },
        {
            "id": "e3",
            "type": "IssuesEvent",
            "actor_login": "user1",
            "repo_name": "octo/time-travel",
            "created_at": "2024-01-15T12:00:00Z",
            "payload_action": "opened",
            "issue_number": "2",
            "issue_state": "open",
        },
    ]

    fake_client = _FakeBigQueryClient(rows=bq_rows, total_bytes_processed=512_000)
    res = service.collect_historical_events(
        BigQueryHistoricalRequest(
            repository_name="octo/time-travel",
            start_date="2024-01-01",
            end_date="2024-02-28",
            as_of="2024-01-20T00:00:00Z",
            save_snapshot=False,
        ),
        bq_client=fake_client,
    )
    assert res.success is True
    assert res.reconstructed_snapshot is not None
    # At t = 2024-01-20, PR #7 must still be open (merge on Feb 1 excluded!)
    snap_mid = res.reconstructed_snapshot
    assert snap_mid.events_included_count == 2
    assert len(snap_mid.mining_data.pull_requests) == 1
    assert snap_mid.mining_data.pull_requests[0].state == "open"
    assert snap_mid.mining_data.pull_requests[0].is_merged is False

    # Reconstruct later at t = 2024-02-10 -> PR #7 transitions to closed/merged
    snap_after = archive_service.reconstruct_activity_at(
        "octo/time-travel", res.events, "2024-02-10T00:00:00Z"
    )
    assert snap_after.events_included_count == 3
    assert snap_after.mining_data.pull_requests[0].state == "closed"
    assert snap_after.mining_data.pull_requests[0].is_merged is True

    # Confirm reconstructed mining_data flows directly into M0.3 indicators
    ind_res = indicator_service.calculate_indicators(snap_after.mining_data.model_dump())
    assert ind_res.repository_name == "octo/time-travel"
    assert "A1" in ind_res.metrics


def test_m22_api_endpoints_reconstruct_and_snapshots(sample_jsonl_events):
    """Verify M2.2 FastAPI endpoints: /api/archive/reconstruct, /api/archive/snapshots, /api/archive/bigquery/estimate."""
    rec_res = client.post(
        "/api/archive/reconstruct",
        json={
            "repository_name": "test-org/history-repo",
            "as_of": "2023-02-11",
            "raw_events_jsonl": sample_jsonl_events,
        },
    )
    assert rec_res.status_code == 200
    rec_body = rec_res.json()
    assert rec_body["repository_name"] == "test-org/history-repo"
    # Before Feb 12 PR merge -> PR #1 is open!
    assert rec_body["mining_data"]["pull_requests"][0]["is_merged"] is False

    snap_res = client.get("/api/archive/snapshots")
    assert snap_res.status_code == 200
    assert snap_res.json()["success"] is True

    est_res = client.post(
        "/api/archive/bigquery/estimate",
        json={
            "repository_name": "test-org/history-repo",
            "start_date": "2024-01-01",
            "end_date": "2024-01-07",
        },
    )
    # Without GCP creds/package in local test env, returns structured JSON error (not 500 crash)
    assert est_res.status_code == 200
    est_body = est_res.json()
    assert est_body["success"] is False
    assert est_body["cost_estimate"]["table_pattern"] == "githubarchive.day.*"
    assert est_body["cost_estimate"]["start_suffix"] == "20240101"
    assert est_body["cost_estimate"]["end_suffix"] == "20240107"

