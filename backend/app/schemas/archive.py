"""
Pydantic Schemas for M0.2: GH Archive Historical Event Ingestion.
"""

from enum import Enum
from typing import Optional, List, Dict, Any
from pydantic import BaseModel, Field, ConfigDict

from .mining import RepositoryMiningData


class HistoricalEventType(str, Enum):
    """Supported GH Archive event types relevant to OSS health and survival."""
    PUSH = "PushEvent"
    PULL_REQUEST = "PullRequestEvent"
    ISSUES = "IssuesEvent"
    ISSUE_COMMENT = "IssueCommentEvent"
    PULL_REQUEST_REVIEW = "PullRequestReviewEvent"
    WATCH = "WatchEvent"


class HistoricalEventRecord(BaseModel):
    """Normalized, deduplicated historical event record from GH Archive or BigQuery."""
    model_config = ConfigDict(extra="ignore")

    id: str = Field(..., description="Unique GH Archive event ID")
    type: HistoricalEventType = Field(..., description="GitHub event type")
    repository_name: str = Field(..., description="Repository full name (owner/repo)")
    actor_login: str = Field(..., description="GitHub username of the event actor")
    created_at: str = Field(..., description="Event ISO-8601 timestamp")
    action: Optional[str] = Field(None, description="Action subtype (opened, closed, merged, created, etc.)")
    payload_summary: Dict[str, Any] = Field(
        default_factory=dict, description="Key extracted payload fields (e.g. pr_number, commit_count)"
    )


class HistoricalTimelineSummary(BaseModel):
    """Longitudinal aggregation of historical events supporting M0.3 indicators and M0.4 survival."""
    model_config = ConfigDict(extra="ignore")

    repository_name: str
    first_event_at: Optional[str]
    last_event_at: Optional[str]
    total_events: int
    event_type_counts: Dict[str, int]
    unique_actors_count: int
    monthly_activity_distribution: Dict[str, int]
    is_dormant_last_12m: bool = Field(
        ..., description="True if no push or PR merge events observed in the final 12 months of timeline"
    )


class GHArchiveIngestionRequest(BaseModel):
    """Payload to trigger historical event ingestion."""
    repository_name: str = Field(
        ..., description="Target repository name to filter (owner/repo)"
    )
    start_date: Optional[str] = Field(
        None, description="Start date filter (YYYY-MM-DD)"
    )
    end_date: Optional[str] = Field(
        None, description="End date filter (YYYY-MM-DD)"
    )
    raw_events_jsonl: Optional[str] = Field(
        None, description="Raw newline-delimited JSON string of GH Archive or BigQuery events"
    )
    hourly_archive_urls: Optional[List[str]] = Field(
        None, description="Explicit list of data.gharchive.org URLs to fetch and parse"
    )


class GHArchiveIngestionResponse(BaseModel):
    """API response for historical event ingestion."""
    success: bool = True
    message: str = "GH Archive events ingested successfully."
    repository_name: str
    records_ingested: int
    unique_records_retained: int
    duplicate_records_dropped: int
    invalid_records_dropped: int = 0
    timeline_summary: HistoricalTimelineSummary
    monthly_activity: List["MonthlyRepoActivityRecord"] = Field(
        default_factory=list, description="Structured per-repository monthly activity aggregates"
    )
    events: List[HistoricalEventRecord] = Field(
        default_factory=list, description="Normalized event records"
    )
    warnings: List[str] = Field(default_factory=list)


# =============================================================================
# M2.2: GH Archive BigQuery Pipeline, Monthly Aggregation & Temporal Reconstruction
# =============================================================================

class MonthlyRepoActivityRecord(BaseModel):
    """Aggregated historical repository activity for a single calendar month (YYYY-MM)."""
    model_config = ConfigDict(extra="ignore")

    repository_name: str
    month: str = Field(..., description="Calendar month in YYYY-MM UTC format")
    total_events: int = 0
    push_events: int = 0
    pull_request_events: int = 0
    issues_events: int = 0
    issue_comment_events: int = 0
    pull_request_review_events: int = 0
    watch_events: int = 0
    commits_count: int = 0
    prs_opened: int = 0
    prs_merged: int = 0
    issues_opened: int = 0
    issues_closed: int = 0
    unique_actors_count: int = 0
    actors: List[str] = Field(default_factory=list)


class BigQueryCostEstimate(BaseModel):
    """BigQuery query-cost & partition estimation metadata."""
    model_config = ConfigDict(extra="ignore")

    dry_run_executed: bool = False
    estimated_bytes_processed: Optional[int] = None
    estimated_gb_processed: Optional[float] = None
    estimated_cost_usd: Optional[float] = None
    max_bytes_billed_limit: int
    within_budget: bool = True
    partition_granularity: str = "day"
    table_pattern: str
    start_suffix: str
    end_suffix: str
    sql_preview: str
    query_parameters: Dict[str, Any] = Field(default_factory=dict)
    error_message: Optional[str] = None


class HistoricalReconstructionResult(BaseModel):
    """Repository activity and M0.3-compatible mining state reconstructed up to historical time t."""
    model_config = ConfigDict(extra="ignore")

    repository_name: str
    as_of: str = Field(..., description="UTC cutoff timestamp t used for state reconstruction")
    events_included_count: int
    timeline_summary: HistoricalTimelineSummary
    monthly_activity: List[MonthlyRepoActivityRecord] = Field(default_factory=list)
    mining_data: RepositoryMiningData


class BigQueryHistoricalRequest(BaseModel):
    """Request to query GH Archive historical events via Google BigQuery or estimate query cost."""
    repository_name: str = Field(
        ..., description="Target GitHub repository identifier (owner/repo or URL)"
    )
    start_date: str = Field(
        ..., description="Inclusive UTC start date (YYYY-MM-DD or ISO-8601)"
    )
    end_date: str = Field(
        ..., description="Inclusive UTC end date (YYYY-MM-DD or ISO-8601)"
    )
    event_types: List[HistoricalEventType] = Field(
        default_factory=lambda: [
            HistoricalEventType.PUSH,
            HistoricalEventType.PULL_REQUEST,
            HistoricalEventType.ISSUES,
        ],
        description="Event types to extract (defaults to PushEvent, PullRequestEvent, IssuesEvent)",
    )
    as_of: Optional[str] = Field(
        None, description="Optional historical cutoff timestamp t for activity reconstruction"
    )
    dry_run_only: bool = Field(
        False, description="When true, runs cost/bytes dry-run estimation only without scanning rows"
    )
    max_bytes_billed: Optional[int] = Field(
        None, ge=1, description="Optional override for maximum bytes billed safety cap"
    )
    max_events: int = Field(
        5000, ge=1, le=50000, description="Maximum event rows returned per query"
    )
    save_snapshot: bool = Field(
        True, description="Persist normalized collection bundle locally for reproducible replay"
    )
    use_stored_snapshot: bool = Field(
        True, description="Reuse matching local snapshot if already collected and saved"
    )


class BigQueryHistoricalResponse(BaseModel):
    """Response from M2.2 BigQuery / GH Archive historical collection pipeline."""
    success: bool = True
    message: str
    source: str = Field(
        "bigquery",
        description="Data origin: 'bigquery', 'dry_run', 'local_snapshot', or 'error'",
    )
    repository_name: str
    start_date: str
    end_date: str
    credentials_configured: bool = False
    cost_estimate: BigQueryCostEstimate
    records_fetched: int = 0
    unique_records_retained: int = 0
    duplicate_records_dropped: int = 0
    invalid_records_dropped: int = 0
    timeline_summary: Optional[HistoricalTimelineSummary] = None
    monthly_activity: List[MonthlyRepoActivityRecord] = Field(default_factory=list)
    events: List[HistoricalEventRecord] = Field(default_factory=list)
    reconstructed_snapshot: Optional[HistoricalReconstructionResult] = None
    stored_snapshot_path: Optional[str] = None
    warnings: List[str] = Field(default_factory=list)
    errors: List[str] = Field(default_factory=list)


class HistoricalReconstructRequest(BaseModel):
    """Request to reconstruct repository activity up to historical timestamp t."""
    repository_name: str = Field(..., description="Repository full name (owner/repo or URL)")
    as_of: str = Field(..., description="Cutoff timestamp t (YYYY-MM-DD or ISO-8601)")
    raw_events_jsonl: Optional[str] = Field(
        None, description="Optional raw GH Archive / BigQuery JSONL events"
    )
    snapshot_filename: Optional[str] = Field(
        None, description="Optional saved snapshot filename inside HISTORICAL_ARCHIVE_DIR"
    )
    start_date: Optional[str] = None
    end_date: Optional[str] = None

