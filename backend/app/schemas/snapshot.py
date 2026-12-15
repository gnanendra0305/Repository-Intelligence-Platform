"""
Pydantic Schemas for M2.4: Time-Based Snapshot Storage.
Keyed uniquely by `(repository_full_name, snapshot_timestamp)` in UTC,
reusing M0.2/M2.1 mining models, M2.2 historical archive models, and M2.3 enrichment models.
"""

from typing import Optional, List, Dict, Any
from pydantic import BaseModel, Field, ConfigDict

from .repository import RepositoryInfo
from .mining import (
    CategoryCollectionStats,
    PullRequestRecord,
    IssueRecord,
    CommitRecord,
    RepositoryMiningData,
)
from .archive import (
    HistoricalTimelineSummary,
    MonthlyRepoActivityRecord,
)
from .enrichment import (
    DataAvailabilityStatus,
    ExternalEnrichmentBundle,
    PackageHint,
)
from .indicators import HealthIndexResult


class HashedContributorRecord(BaseModel):
    """Privacy-preserving contributor record keyed strictly by HMAC pseudonym."""
    model_config = ConfigDict(extra="ignore")

    contributor_id: str = Field(..., description="Deterministic keyed HMAC-SHA256 pseudonym (never raw login/email)")
    contributions_count: int = Field(0, ge=0)
    roles: List[str] = Field(default_factory=list, description="Observed contribution roles (author, reviewer, committer, actor)")
    user_type: str = Field(default="User", description="Account classification: 'User' or 'Bot'")


class ContributorPseudonymizationInfo(BaseModel):
    """Metadata describing how contributor identifiers were pseudonymized."""
    model_config = ConfigDict(extra="ignore")

    method: str = "hmac-sha256"
    scope: str = Field("global", description="'global' or repository-scoped pseudonymization")
    secret_configured: bool = Field(
        False,
        description="True when CONTRIBUTOR_HMAC_SECRET is explicitly configured; False if process-local fallback key was used",
    )
    raw_identifiers_stripped: bool = True
    warning: Optional[str] = None


class PullRequestMetricsSummary(BaseModel):
    """Aggregate PR summary stored inside a snapshot; missing metrics stay None."""
    model_config = ConfigDict(extra="ignore")

    status: DataAvailabilityStatus = DataAvailabilityStatus.UNAVAILABLE
    total_prs: Optional[int] = None
    open_prs: Optional[int] = None
    closed_prs: Optional[int] = None
    merged_prs: Optional[int] = None
    acceptance_rate: Optional[float] = None
    avg_resolution_days: Optional[float] = None
    median_resolution_days: Optional[float] = None


class IssueMetricsSummary(BaseModel):
    """Aggregate issue summary stored inside a snapshot; missing metrics stay None."""
    model_config = ConfigDict(extra="ignore")

    status: DataAvailabilityStatus = DataAvailabilityStatus.UNAVAILABLE
    total_issues: Optional[int] = None
    open_issues: Optional[int] = None
    closed_issues: Optional[int] = None
    resolution_rate: Optional[float] = None


class HistoricalActivitySnapshotSummary(BaseModel):
    """Reused M2.2 historical timeline and pseudonymized monthly activity inside a snapshot."""
    model_config = ConfigDict(extra="ignore")

    status: DataAvailabilityStatus = DataAvailabilityStatus.UNAVAILABLE
    timeline_summary: Optional[HistoricalTimelineSummary] = None
    monthly_activity: List[MonthlyRepoActivityRecord] = Field(default_factory=list)
    events_count: Optional[int] = None


class SnapshotDataAvailability(BaseModel):
    """Domain-level availability & coverage diagnostics for a longitudinal snapshot."""
    model_config = ConfigDict(extra="ignore")

    domain_statuses: Dict[str, DataAvailabilityStatus] = Field(default_factory=dict)
    available_domains: List[str] = Field(default_factory=list)
    missing_domains: List[str] = Field(default_factory=list)
    coverage_ratio: float = Field(0.0, ge=0.0, le=1.0)


class RepositorySnapshot(BaseModel):
    """Complete reproducible snapshot keyed uniquely by `(repository_full_name, snapshot_timestamp)`."""
    model_config = ConfigDict(extra="ignore")

    snapshot_id: str = Field(..., description="Deterministic unique snapshot identifier")
    schema_version: str = "m2.4.v1"
    repository_full_name: str = Field(..., description="Canonical lowercase owner/repo identifier")
    snapshot_timestamp: str = Field(..., description="Canonical UTC ISO-8601 timestamp (Z suffix)")
    created_at: str = Field(..., description="UTC ISO-8601 timestamp when snapshot was persisted")
    collection_source: str = Field(..., description="e.g. 'rest', 'graphql', 'gharchive_bigquery', 'combined', 'provided'")
    collection_status: str = Field(..., description="'complete', 'partial', or 'empty'")

    repository_metadata: Optional[RepositoryInfo] = None
    pull_requests_summary: PullRequestMetricsSummary = Field(default_factory=PullRequestMetricsSummary)
    issues_summary: IssueMetricsSummary = Field(default_factory=IssueMetricsSummary)
    commits_count: Optional[int] = None

    # Sanitized records (author_login replaced with HMAC pseudonym; raw emails/names stripped)
    pull_requests: List[PullRequestRecord] = Field(default_factory=list)
    issues: List[IssueRecord] = Field(default_factory=list)
    commits: List[CommitRecord] = Field(default_factory=list)
    contributors: List[HashedContributorRecord] = Field(default_factory=list)
    pseudonymization: ContributorPseudonymizationInfo = Field(default_factory=ContributorPseudonymizationInfo)

    historical_activity: HistoricalActivitySnapshotSummary = Field(default_factory=HistoricalActivitySnapshotSummary)
    external_enrichment: Optional[ExternalEnrichmentBundle] = None
    data_availability: SnapshotDataAvailability = Field(default_factory=SnapshotDataAvailability)
    quality_report: Optional[Dict[str, Any]] = Field(
        None, description="M2.5 data-quality report attached at snapshot creation time"
    )
    notes: List[str] = Field(default_factory=list)


class SnapshotIndexItem(BaseModel):
    """Lightweight summary entry returned when listing snapshots for a repository."""
    model_config = ConfigDict(extra="ignore")

    snapshot_id: str
    repository_full_name: str
    snapshot_timestamp: str
    created_at: str
    collection_source: str
    collection_status: str
    coverage_ratio: float
    contributors_count: int
    stored_path: Optional[str] = None


class CreateSnapshotRequest(BaseModel):
    """Payload to create and persist a time-based repository snapshot."""
    url: str = Field(..., description="GitHub repository URL or owner/repo")
    snapshot_timestamp: Optional[str] = Field(
        None,
        description="Optional snapshot timestamp (ISO-8601; defaults to current UTC time)",
    )
    collector_mode: str = Field(
        "provided",
        description="Source mode: 'provided' (use payload data), 'rest', 'graphql', or 'combined'",
    )
    mining_data: Optional[RepositoryMiningData] = None
    raw_events_jsonl: Optional[str] = None
    historical_timeline: Optional[HistoricalTimelineSummary] = None
    historical_monthly_activity: List[MonthlyRepoActivityRecord] = Field(default_factory=list)
    external_enrichment: Optional[ExternalEnrichmentBundle] = None
    fetch_external_enrichment: bool = False
    package_hints: List[PackageHint] = Field(default_factory=list)
    category_stats: Dict[str, CategoryCollectionStats] = Field(default_factory=dict)
    previous_full_name: Optional[str] = None
    previous_repository_id: Optional[int] = None
    use_cache: bool = True
    notes: List[str] = Field(default_factory=list)


class CreateSnapshotResponse(BaseModel):
    success: bool = True
    message: str
    stored_path: str
    snapshot: RepositorySnapshot


class SnapshotListResponse(BaseModel):
    success: bool = True
    repository_full_name: str
    count: int
    snapshots: List[SnapshotIndexItem] = Field(default_factory=list)


class SnapshotComparisonResult(BaseModel):
    """Comparison between two persisted time-based snapshots of the same repository."""
    model_config = ConfigDict(extra="ignore")

    repository_full_name: str
    timestamp_earlier: str
    timestamp_later: str
    snapshot_id_earlier: str
    snapshot_id_later: str
    elapsed_hours: float
    stars_delta: Optional[int] = None
    forks_delta: Optional[int] = None
    open_issues_delta: Optional[int] = None
    total_prs_delta: Optional[int] = None
    merged_prs_delta: Optional[int] = None
    pr_acceptance_rate_delta: Optional[float] = None
    total_issues_delta: Optional[int] = None
    closed_issues_delta: Optional[int] = None
    issue_resolution_rate_delta: Optional[float] = None
    commits_delta: Optional[int] = None
    contributors_delta: int
    new_contributors_count: int
    retained_contributors_count: int
    departed_contributors_count: int
    scorecard_overall_delta: Optional[float] = None
    coverage_ratio_delta: float
    availability_gained: List[str] = Field(default_factory=list)
    availability_lost: List[str] = Field(default_factory=list)


class SnapshotReplayResponse(BaseModel):
    """Result of replaying a saved snapshot offline without calling GitHub APIs."""
    success: bool = True
    message: str
    replayed_from_storage: bool = True
    snapshot: RepositorySnapshot
    reconstructed_mining_data: RepositoryMiningData
    indicator_preview: Optional[HealthIndexResult] = Field(
        None,
        description="Optional M0.3 RHI evaluation computed strictly from saved snapshot data without modifying RHI formulas",
    )
