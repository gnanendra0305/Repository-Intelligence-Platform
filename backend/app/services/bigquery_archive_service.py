"""
M2.2: Historical Events Collection Service using GH Archive and Google BigQuery.

Provides:
- Cost-guarded, partitioned, parameterized BigQuery SQL for GH Archive (`githubarchive.day.*` / `month.*`)
- Dry-run byte scan and USD cost estimation before executing queries
- Graceful handling of missing `google-cloud-bigquery`, missing GCP credentials, and BigQuery errors
- Unified UTC normalization, deduplication, monthly per-repo aggregation, and temporal state reconstruction
- Reproducible local snapshot persistence compatible with M0.3 indicators & M0.4 survival analysis
"""

from dataclasses import dataclass
import datetime
import hashlib
import json
import logging
import os
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from ..config import settings
from ..schemas.archive import (
    BigQueryCostEstimate,
    BigQueryHistoricalRequest,
    BigQueryHistoricalResponse,
    HistoricalEventRecord,
    HistoricalEventType,
    HistoricalReconstructionResult,
    HistoricalTimelineSummary,
    MonthlyRepoActivityRecord,
)
from ..utils.validators import parse_github_repo
from .archive_service import archive_service, format_utc_iso, parse_iso_datetime

logger = logging.getLogger("rip-bigquery-archive")

ALLOWED_BIGQUERY_DATASETS = {
    "githubarchive.day": ("githubarchive.day.*", "day", "%Y%m%d"),
    "githubarchive.month": ("githubarchive.month.*", "month", "%Y%m"),
}

BIGQUERY_HISTORICAL_SQL_TEMPLATE = """
SELECT
  id,
  type,
  actor.login AS actor_login,
  repo.name AS repo_name,
  FORMAT_TIMESTAMP('%Y-%m-%dT%H:%M:%SZ', created_at, 'UTC') AS created_at,
  JSON_VALUE(payload, '$.action') AS payload_action,
  JSON_VALUE(payload, '$.size') AS push_size,
  JSON_VALUE(payload, '$.head') AS push_head,
  JSON_VALUE(payload, '$.pull_request.number') AS pr_number,
  JSON_VALUE(payload, '$.pull_request.merged') AS pr_merged,
  JSON_VALUE(payload, '$.pull_request.state') AS pr_state,
  JSON_VALUE(payload, '$.issue.number') AS issue_number,
  JSON_VALUE(payload, '$.issue.state') AS issue_state,
  JSON_VALUE(payload, '$.number') AS top_number
FROM `{table_pattern}`
WHERE _TABLE_SUFFIX BETWEEN @start_suffix AND @end_suffix
  AND LOWER(repo.name) = @repository_name
  AND type IN UNNEST(@event_types)
  AND created_at >= @start_ts
  AND created_at <= @end_ts
ORDER BY created_at ASC
LIMIT @limit
""".strip()


@dataclass
class LocalQueryParameter:
    name: str
    param_type: str
    value: Any


@dataclass
class LocalQueryJobConfig:
    query_parameters: List[Any]
    dry_run: bool = False
    use_query_cache: bool = True
    maximum_bytes_billed: Optional[int] = None


def _import_bigquery_module():
    """Lazy-import google.cloud.bigquery without failing backend startup when absent."""
    try:
        from google.cloud import bigquery  # type: ignore
        return bigquery
    except ImportError:
        return None


def _has_gcp_credentials_configured() -> bool:
    """Detect whether basic GCP project/credential environment signals exist (never exposes values)."""
    if settings.GCP_PROJECT_ID:
        return True
    if os.getenv("GOOGLE_APPLICATION_CREDENTIALS", "").strip():
        return True
    if os.getenv("GOOGLE_CLOUD_PROJECT", "").strip():
        return True
    return False


class BigQueryGHArchiveService:
    """Service for cost-guarded, reproducible historical event extraction from BigQuery GH Archive."""

    def __init__(self, storage_dir: Optional[str] = None):
        self.storage_dir = storage_dir or settings.HISTORICAL_ARCHIVE_DIR

    def _get_storage_root(self) -> Path:
        root = Path(self.storage_dir).resolve()
        root.mkdir(parents=True, exist_ok=True)
        return root

    def _dataset_spec(self) -> Tuple[str, str, str]:
        dataset = (settings.BIGQUERY_DATASET or "githubarchive.day").strip()
        if dataset not in ALLOWED_BIGQUERY_DATASETS:
            raise ValueError(
                f"Unsupported BigQuery dataset '{dataset}'. Allowed: {sorted(ALLOWED_BIGQUERY_DATASETS.keys())}"
            )
        return ALLOWED_BIGQUERY_DATASETS[dataset]

    def build_parameterized_query(
        self,
        repository_name: str,
        start_dt: datetime.datetime,
        end_dt: datetime.datetime,
        event_types: List[str],
        max_events: int = 5000,
    ) -> Tuple[str, Dict[str, Any], str, str, str, str]:
        """
        Builds partitioned, parameterized Standard SQL targeting GH Archive tables.
        Returns `(sql, param_dict, table_pattern, granularity, start_suffix, end_suffix)`.
        """
        table_pattern, granularity, suffix_fmt = self._dataset_spec()
        start_suffix = start_dt.strftime(suffix_fmt)
        end_suffix = end_dt.strftime(suffix_fmt)
        sql = BIGQUERY_HISTORICAL_SQL_TEMPLATE.format(table_pattern=table_pattern)

        params = {
            "repository_name": repository_name.strip().lower(),
            "event_types": list(event_types),
            "start_ts": format_utc_iso(start_dt),
            "end_ts": format_utc_iso(end_dt),
            "start_suffix": start_suffix,
            "end_suffix": end_suffix,
            "limit": int(max_events),
        }
        return sql, params, table_pattern, granularity, start_suffix, end_suffix

    def _build_job_config(
        self,
        param_dict: Dict[str, Any],
        start_dt: datetime.datetime,
        end_dt: datetime.datetime,
        dry_run: bool,
        max_bytes_billed: int,
    ) -> Any:
        bq = _import_bigquery_module()
        if bq is not None:
            bq_params = [
                bq.ScalarQueryParameter("repository_name", "STRING", param_dict["repository_name"]),
                bq.ArrayQueryParameter("event_types", "STRING", param_dict["event_types"]),
                bq.ScalarQueryParameter("start_ts", "TIMESTAMP", start_dt),
                bq.ScalarQueryParameter("end_ts", "TIMESTAMP", end_dt),
                bq.ScalarQueryParameter("start_suffix", "STRING", param_dict["start_suffix"]),
                bq.ScalarQueryParameter("end_suffix", "STRING", param_dict["end_suffix"]),
                bq.ScalarQueryParameter("limit", "INT64", param_dict["limit"]),
            ]
            return bq.QueryJobConfig(
                query_parameters=bq_params,
                dry_run=dry_run,
                use_query_cache=True,
                maximum_bytes_billed=max_bytes_billed,
            )

        local_params = [
            LocalQueryParameter("repository_name", "STRING", param_dict["repository_name"]),
            LocalQueryParameter("event_types", "ARRAY<STRING>", param_dict["event_types"]),
            LocalQueryParameter("start_ts", "TIMESTAMP", format_utc_iso(start_dt)),
            LocalQueryParameter("end_ts", "TIMESTAMP", format_utc_iso(end_dt)),
            LocalQueryParameter("start_suffix", "STRING", param_dict["start_suffix"]),
            LocalQueryParameter("end_suffix", "STRING", param_dict["end_suffix"]),
            LocalQueryParameter("limit", "INT64", param_dict["limit"]),
        ]
        return LocalQueryJobConfig(
            query_parameters=local_params,
            dry_run=dry_run,
            use_query_cache=True,
            maximum_bytes_billed=max_bytes_billed,
        )

    def _snapshot_filename(
        self,
        repository_name: str,
        start_dt: datetime.datetime,
        end_dt: datetime.datetime,
        event_types: List[str],
    ) -> str:
        safe_repo = repository_name.strip().lower().replace("/", "__")
        safe_repo = "".join(c if (c.isalnum() or c in ("-", "_", ".")) else "_" for c in safe_repo)
        type_digest = hashlib.sha256(",".join(sorted(event_types)).encode("utf-8")).hexdigest()[:8]
        return f"{safe_repo}__{start_dt.strftime('%Y%m%d')}__{end_dt.strftime('%Y%m%d')}__{type_digest}.json"

    def save_snapshot(
        self,
        filename: str,
        payload: Dict[str, Any],
    ) -> str:
        """Persist normalized historical collection artifact as deterministic JSON."""
        root = self._get_storage_root()
        target = (root / filename).resolve()
        if target.parent != root:
            raise ValueError("Invalid snapshot filename path.")
        with open(target, "w", encoding="utf-8") as fh:
            json.dump(payload, fh, indent=2, sort_keys=True)
        return str(target)

    def load_snapshot(self, filename: str) -> Optional[Dict[str, Any]]:
        """Load a saved reproducible snapshot file safely from HISTORICAL_ARCHIVE_DIR."""
        root = self._get_storage_root()
        target = (root / filename).resolve()
        if target.parent != root or not target.is_file():
            return None
        with open(target, "r", encoding="utf-8") as fh:
            data = json.load(fh)
        return data if isinstance(data, dict) else None

    def list_snapshots(self) -> List[Dict[str, Any]]:
        """List saved local historical event snapshots (metadata only, never secrets)."""
        root = self._get_storage_root()
        items: List[Dict[str, Any]] = []
        for path in sorted(root.glob("*.json")):
            try:
                with open(path, "r", encoding="utf-8") as fh:
                    data = json.load(fh)
                items.append(
                    {
                        "filename": path.name,
                        "repository_name": data.get("repository_name"),
                        "start_date": data.get("start_date"),
                        "end_date": data.get("end_date"),
                        "unique_records_retained": data.get("unique_records_retained", 0),
                        "saved_at": data.get("saved_at"),
                    }
                )
            except Exception:
                continue
        return items

    def _create_live_bigquery_client(self) -> Tuple[Optional[Any], Optional[str]]:
        """Instantiate a Google BigQuery client when library and credentials are available."""
        bq = _import_bigquery_module()
        if bq is None:
            return None, (
                "google-cloud-bigquery package is not installed in the backend environment. "
                "Install it and configure GCP credentials (GCP_PROJECT_ID / GOOGLE_APPLICATION_CREDENTIALS) "
                "to run live BigQuery queries, or supply offline JSONL / stored snapshots."
            )
        if not _has_gcp_credentials_configured():
            return None, (
                "Google Cloud credentials/project are not configured (set GCP_PROJECT_ID and "
                "GOOGLE_APPLICATION_CREDENTIALS in backend/.env). Never commit key files."
            )
        try:
            kwargs: Dict[str, Any] = {}
            if settings.GCP_PROJECT_ID:
                kwargs["project"] = settings.GCP_PROJECT_ID
            client = bq.Client(**kwargs)
            return client, None
        except Exception as exc:
            return None, f"Failed to initialize BigQuery client: {str(exc)}"

    def collect_historical_events(
        self,
        request: BigQueryHistoricalRequest,
        bq_client: Optional[Any] = None,
    ) -> BigQueryHistoricalResponse:
        """
        Execute M2.2 historical GH Archive collection through BigQuery (or dry-run / local snapshot replay).
        Accepts an optional injectable `bq_client` for deterministic unit testing with mocked BigQuery responses.
        """
        owner, repo = parse_github_repo(request.repository_name)
        canonical_repo = f"{owner}/{repo}".lower()

        start_dt = parse_iso_datetime(request.start_date)
        end_dt = parse_iso_datetime(request.end_date, end_of_day_if_date_only=True)
        if not start_dt or not end_dt:
            raise ValueError("Invalid start_date or end_date. Expected YYYY-MM-DD or ISO-8601 timestamp.")
        if start_dt > end_dt:
            raise ValueError("start_date must be earlier than or equal to end_date.")

        selected_types = [
            t.value if isinstance(t, HistoricalEventType) else str(t)
            for t in (request.event_types or [
                HistoricalEventType.PUSH,
                HistoricalEventType.PULL_REQUEST,
                HistoricalEventType.ISSUES,
            ])
        ]
        max_bytes = request.max_bytes_billed or settings.BIGQUERY_MAX_BYTES_BILLED

        sql, param_dict, table_pattern, granularity, start_suffix, end_suffix = (
            self.build_parameterized_query(
                repository_name=canonical_repo,
                start_dt=start_dt,
                end_dt=end_dt,
                event_types=selected_types,
                max_events=request.max_events,
            )
        )

        cost_estimate = BigQueryCostEstimate(
            dry_run_executed=False,
            max_bytes_billed_limit=max_bytes,
            within_budget=True,
            partition_granularity=granularity,
            table_pattern=table_pattern,
            start_suffix=start_suffix,
            end_suffix=end_suffix,
            sql_preview=sql,
            query_parameters=param_dict,
        )

        warnings: List[str] = []
        errors: List[str] = []
        creds_ok = bool(bq_client is not None) or _has_gcp_credentials_configured()
        snapshot_name = self._snapshot_filename(canonical_repo, start_dt, end_dt, selected_types)

        # 1. Check local reproducible snapshot cache when allowed and not dry_run_only
        if request.use_stored_snapshot and not request.dry_run_only:
            saved = self.load_snapshot(snapshot_name)
            if saved is not None:
                events = [HistoricalEventRecord(**ev) for ev in saved.get("events", [])]
                timeline_summary = (
                    HistoricalTimelineSummary(**saved["timeline_summary"])
                    if saved.get("timeline_summary")
                    else archive_service._generate_timeline_summary(canonical_repo, events)
                )
                monthly_activity = (
                    [MonthlyRepoActivityRecord(**m) for m in saved.get("monthly_activity", [])]
                    if saved.get("monthly_activity") is not None
                    else archive_service.aggregate_monthly_activity(canonical_repo, events)
                )
                reconstructed = (
                    archive_service.reconstruct_activity_at(canonical_repo, events, request.as_of)
                    if request.as_of
                    else None
                )
                return BigQueryHistoricalResponse(
                    success=True,
                    message="Loaded reproducible historical events from local snapshot.",
                    source="local_snapshot",
                    repository_name=canonical_repo,
                    start_date=request.start_date,
                    end_date=request.end_date,
                    credentials_configured=creds_ok,
                    cost_estimate=BigQueryCostEstimate(**saved["cost_estimate"])
                    if saved.get("cost_estimate")
                    else cost_estimate,
                    records_fetched=saved.get("records_fetched", len(events)),
                    unique_records_retained=len(events),
                    duplicate_records_dropped=saved.get("duplicate_records_dropped", 0),
                    invalid_records_dropped=saved.get("invalid_records_dropped", 0),
                    timeline_summary=timeline_summary,
                    monthly_activity=monthly_activity,
                    events=events,
                    reconstructed_snapshot=reconstructed,
                    stored_snapshot_path=str((self._get_storage_root() / snapshot_name).resolve()),
                    warnings=warnings,
                )

        # 2. Obtain BigQuery client (injected mock client or live GCP client)
        client = bq_client
        if client is None:
            client, client_err = self._create_live_bigquery_client()
            if client is None:
                cost_estimate.error_message = client_err
                errors.append(client_err or "BigQuery client unavailable.")
                return BigQueryHistoricalResponse(
                    success=False,
                    message=client_err or "BigQuery client unavailable.",
                    source="error",
                    repository_name=canonical_repo,
                    start_date=request.start_date,
                    end_date=request.end_date,
                    credentials_configured=False,
                    cost_estimate=cost_estimate,
                    errors=errors,
                    warnings=warnings,
                )

        # 3. Execute cost estimation dry run before scanning data
        try:
            dry_cfg = self._build_job_config(
                param_dict=param_dict,
                start_dt=start_dt,
                end_dt=end_dt,
                dry_run=True,
                max_bytes_billed=max_bytes,
            )
            dry_job = client.query(sql, job_config=dry_cfg)
            est_bytes = int(getattr(dry_job, "total_bytes_processed", 0) or 0)
            est_gb = round(est_bytes / (1024 ** 3), 6)
            est_usd = round((est_bytes / 1e12) * settings.BIGQUERY_USD_PER_TB, 6)
            within_budget = est_bytes <= max_bytes

            cost_estimate.dry_run_executed = True
            cost_estimate.estimated_bytes_processed = est_bytes
            cost_estimate.estimated_gb_processed = est_gb
            cost_estimate.estimated_cost_usd = est_usd
            cost_estimate.within_budget = within_budget

            if not within_budget:
                msg = (
                    f"Aborted BigQuery query: estimated scan {est_bytes} bytes "
                    f"({est_gb} GiB) exceeds maximum_bytes_billed limit ({max_bytes} bytes)."
                )
                cost_estimate.error_message = msg
                errors.append(msg)
                return BigQueryHistoricalResponse(
                    success=False,
                    message=msg,
                    source="dry_run",
                    repository_name=canonical_repo,
                    start_date=request.start_date,
                    end_date=request.end_date,
                    credentials_configured=creds_ok,
                    cost_estimate=cost_estimate,
                    errors=errors,
                )

            if request.dry_run_only:
                return BigQueryHistoricalResponse(
                    success=True,
                    message="BigQuery dry-run cost estimation completed without scanning table rows.",
                    source="dry_run",
                    repository_name=canonical_repo,
                    start_date=request.start_date,
                    end_date=request.end_date,
                    credentials_configured=creds_ok,
                    cost_estimate=cost_estimate,
                    warnings=warnings,
                )

        except Exception as exc:
            err_msg = f"BigQuery dry-run estimation failed: {str(exc)}"
            logger.error(err_msg)
            cost_estimate.error_message = err_msg
            errors.append(err_msg)
            return BigQueryHistoricalResponse(
                success=False,
                message=err_msg,
                source="error",
                repository_name=canonical_repo,
                start_date=request.start_date,
                end_date=request.end_date,
                credentials_configured=creds_ok,
                cost_estimate=cost_estimate,
                errors=errors,
            )

        # 4. Execute actual parameterized query within budget guardrail
        raw_rows: List[Dict[str, Any]] = []
        try:
            exec_cfg = self._build_job_config(
                param_dict=param_dict,
                start_dt=start_dt,
                end_dt=end_dt,
                dry_run=False,
                max_bytes_billed=max_bytes,
            )
            query_job = client.query(sql, job_config=exec_cfg)
            result_iter = query_job.result()
            for row in result_iter:
                if isinstance(row, dict):
                    raw_rows.append(row)
                elif hasattr(row, "items"):
                    raw_rows.append(dict(row.items()))
                else:
                    raw_rows.append(dict(row))
        except Exception as exc:
            err_msg = f"BigQuery query execution failed: {str(exc)}"
            logger.error(err_msg)
            errors.append(err_msg)
            return BigQueryHistoricalResponse(
                success=False,
                message=err_msg,
                source="error",
                repository_name=canonical_repo,
                start_date=request.start_date,
                end_date=request.end_date,
                credentials_configured=creds_ok,
                cost_estimate=cost_estimate,
                errors=errors,
            )

        # 5. Normalize to UTC, deduplicate, and aggregate monthly activity
        events, dup_dropped, invalid_dropped, norm_warnings = archive_service.normalize_raw_events(
            raw_records=raw_rows,
            target_repository=canonical_repo,
            start_dt=start_dt,
            end_dt=end_dt,
            allowed_event_types=set(selected_types),
        )
        warnings.extend(norm_warnings)

        timeline_summary = archive_service._generate_timeline_summary(canonical_repo, events)
        monthly_activity = archive_service.aggregate_monthly_activity(canonical_repo, events)
        reconstructed = (
            archive_service.reconstruct_activity_at(canonical_repo, events, request.as_of)
            if request.as_of
            else None
        )

        # 6. Persist reproducible snapshot on disk if requested
        saved_path: Optional[str] = None
        if request.save_snapshot:
            snapshot_payload = {
                "schema_version": "m2.2.v1",
                "saved_at": format_utc_iso(datetime.datetime.now(datetime.timezone.utc)),
                "repository_name": canonical_repo,
                "start_date": request.start_date,
                "end_date": request.end_date,
                "event_types": selected_types,
                "cost_estimate": cost_estimate.model_dump(),
                "records_fetched": len(raw_rows),
                "unique_records_retained": len(events),
                "duplicate_records_dropped": dup_dropped,
                "invalid_records_dropped": invalid_dropped,
                "timeline_summary": timeline_summary.model_dump(),
                "monthly_activity": [m.model_dump() for m in monthly_activity],
                "events": [e.model_dump() for e in events],
            }
            saved_path = self.save_snapshot(snapshot_name, snapshot_payload)

        return BigQueryHistoricalResponse(
            success=True,
            message="BigQuery GH Archive historical events collected and normalized successfully.",
            source="bigquery",
            repository_name=canonical_repo,
            start_date=request.start_date,
            end_date=request.end_date,
            credentials_configured=creds_ok,
            cost_estimate=cost_estimate,
            records_fetched=len(raw_rows),
            unique_records_retained=len(events),
            duplicate_records_dropped=dup_dropped,
            invalid_records_dropped=invalid_dropped,
            timeline_summary=timeline_summary,
            monthly_activity=monthly_activity,
            events=events,
            reconstructed_snapshot=reconstructed,
            stored_snapshot_path=saved_path,
            warnings=warnings,
        )


bigquery_archive_service = BigQueryGHArchiveService()
