"""
Pydantic Schemas for M2.6: Software Heritage Integration and Survivorship Bias Analysis.
Supports granular GitHub availability classification, Software Heritage archive visit/snapshot tracking,
append-only historical archive persistence under M2.4 snapshot storage, and transparent cohort survivorship bias metrics.
"""

from enum import Enum
from typing import Optional, List, Dict, Any
from pydantic import BaseModel, Field, ConfigDict


class GitHubAvailabilityStatus(str, Enum):
    """Distinguishes genuine 404 deletion/unavailability from renames and transient API failures."""
    ACCESSIBLE = "accessible"
    RENAMED_OR_TRANSFERRED = "renamed_or_transferred"
    DELETED_OR_UNAVAILABLE = "deleted_or_unavailable"
    VERIFICATION_FAILED_UNKNOWN = "verification_failed_unknown"
    NOT_CHECKED = "not_checked"


class SoftwareHeritageStatus(str, Enum):
    """Availability of Software Heritage archival evidence without assuming 100% coverage."""
    AVAILABLE = "available"
    UNAVAILABLE = "unavailable"
    UNVERIFIED_ERROR = "unverified_error"
    NOT_CHECKED = "not_checked"


class ArchivalCrossClassification(str, Enum):
    """Combined repository identity/availability state across GitHub and Software Heritage."""
    ACCESSIBLE_AND_ARCHIVED = "accessible_and_archived"
    ACCESSIBLE_WITHOUT_ARCHIVE = "accessible_without_archive"
    RENAMED_AND_ARCHIVED = "renamed_or_transferred_and_archived"
    RENAMED_WITHOUT_ARCHIVE = "renamed_or_transferred_without_archive"
    UNAVAILABLE_WITH_ARCHIVE_EVIDENCE = "unavailable_with_archive_evidence"
    UNAVAILABLE_WITHOUT_ARCHIVE_EVIDENCE = "unavailable_without_archive_evidence"
    UNVERIFIED_UNKNOWN = "unverified_unknown"


class SWHVisitRecord(BaseModel):
    """Single Software Heritage origin archival visit record normalized to UTC."""
    model_config = ConfigDict(extra="ignore")

    visit_id: Optional[int] = None
    visit_date: Optional[str] = Field(None, description="Canonical UTC ISO-8601 timestamp (Z suffix)")
    status: str = Field("unknown", description="Visit status reported by SWH (full, partial, ongoing, etc.)")
    snapshot_id: Optional[str] = Field(None, description="SWH snapshot SHA1/hex identifier if created")
    origin_url: Optional[str] = None
    visit_type: Optional[str] = None


class SWHOriginArchiveRecord(BaseModel):
    """Comprehensive Software Heritage & GitHub availability record for a repository check."""
    model_config = ConfigDict(extra="ignore")

    schema_version: str = "m2.6.v1"
    repository_full_name: str
    original_repository_url: str
    github_repository_id: Optional[int] = Field(
        None, description="Numeric GitHub repository ID when observed or matched in snapshot identity index"
    )
    github_availability: GitHubAvailabilityStatus = GitHubAvailabilityStatus.NOT_CHECKED
    github_canonical_full_name: Optional[str] = None
    github_check_error: Optional[str] = None

    swh_status: SoftwareHeritageStatus
    archival_classification: ArchivalCrossClassification
    origin_url: str
    origin_visits_url: Optional[str] = None
    latest_visit_at: Optional[str] = None
    first_visit_at: Optional[str] = None
    latest_snapshot_id: Optional[str] = None
    total_visits_observed: Optional[int] = Field(
        None, description="Visit count observed when SWH archive checked cleanly; None when unavailable/error"
    )
    snapshot_ids: List[str] = Field(default_factory=list)
    visits: List[SWHVisitRecord] = Field(default_factory=list)

    checked_at: str = Field(..., description="UTC ISO-8601 timestamp of verification check")
    cache_hit: bool = False
    api_verification_status: str = Field(
        "verified", description="'verified', 'partial', 'unverified_api_error', or 'not_checked'"
    )
    error_message: Optional[str] = None
    warnings: List[str] = Field(default_factory=list)


class RepositoryArchivalQualityInfo(BaseModel):
    """M2.6 archival availability block integrated cleanly into M2.5 DataQualityReport."""
    model_config = ConfigDict(extra="ignore")

    github_availability: GitHubAvailabilityStatus = GitHubAvailabilityStatus.NOT_CHECKED
    swh_archive_availability: SoftwareHeritageStatus = SoftwareHeritageStatus.NOT_CHECKED
    archival_classification: ArchivalCrossClassification = ArchivalCrossClassification.UNVERIFIED_UNKNOWN
    last_swh_check_at: Optional[str] = None
    archive_metadata_available: bool = False
    latest_snapshot_id: Optional[str] = None
    total_visits_observed: Optional[int] = None
    api_verification_status: str = "not_checked"
    warnings: List[str] = Field(default_factory=list)


class SWHCheckRequest(BaseModel):
    """Request to verify Software Heritage archival status (and optional GitHub availability) for a repository."""
    url: str = Field(..., description="GitHub repository URL or 'owner/repo'")
    verify_github: bool = Field(
        True, description="Also check GitHub REST availability to distinguish deleted/renamed vs active repos"
    )
    github_repository_id: Optional[int] = Field(
        None, description="Optional known numeric GitHub repository ID to associate with archive records"
    )
    max_visits: int = Field(25, ge=1, le=200)
    use_cache: bool = True
    save_history: bool = Field(
        True, description="Append verification record to M2.4 snapshot storage without overwriting prior records"
    )


class SWHCheckResponse(BaseModel):
    success: bool = True
    message: str
    stored_history_path: Optional[str] = None
    record: SWHOriginArchiveRecord


class SWHArchiveHistoryResponse(BaseModel):
    success: bool = True
    repository_full_name: str
    count: int
    stored_history_path: Optional[str] = None
    latest_record: Optional[SWHOriginArchiveRecord] = None
    records: List[SWHOriginArchiveRecord] = Field(default_factory=list)


# ---------------------------------------------------------------------
# Survivorship Bias Analysis Schemas
# ---------------------------------------------------------------------

class CohortRepositoryInput(BaseModel):
    """Single repository entry in a cohort survivorship bias evaluation."""
    url: str = Field(..., description="GitHub repository URL or owner/repo")
    github_repository_id: Optional[int] = None
    github_availability: Optional[GitHubAvailabilityStatus] = Field(
        None, description="Pre-observed GitHub availability (or leave None to check / inspect stored state)"
    )
    swh_status: Optional[SoftwareHeritageStatus] = Field(
        None, description="Pre-observed SWH availability (or leave None to check / inspect stored history)"
    )
    has_local_snapshot_evidence: Optional[bool] = None
    has_gharchive_evidence: Optional[bool] = None


class CohortRepositoryAssessment(BaseModel):
    """Evaluated survivorship classification for one cohort repository."""
    model_config = ConfigDict(extra="ignore")

    repository_full_name: str
    original_repository_url: str
    github_repository_id: Optional[int] = None
    github_availability: GitHubAvailabilityStatus
    swh_status: SoftwareHeritageStatus
    has_local_snapshot_evidence: bool = False
    has_gharchive_evidence: bool = False
    has_any_archive_evidence: bool = False
    archival_classification: ArchivalCrossClassification
    notes: List[str] = Field(default_factory=list)


class SurvivorshipBiasRequest(BaseModel):
    """Request to evaluate survivorship bias exposure across a repository cohort."""
    cohort_name: str = Field(default="custom_cohort", description="Label for the evaluated cohort")
    repositories: List[CohortRepositoryInput] = Field(..., min_length=1)
    check_github_live: bool = Field(
        False, description="When true and availability not supplied, probe GitHub REST API"
    )
    check_swh_live: bool = Field(
        False, description="When true and swh_status not supplied, probe Software Heritage API"
    )
    use_cache: bool = True
    save_swh_history: bool = False


class SurvivorshipBiasReport(BaseModel):
    """Transparent survivorship bias assessment distinguishing verified counts from unknown status."""
    model_config = ConfigDict(extra="ignore")

    cohort_name: str
    analyzed_at: str = Field(..., description="UTC ISO-8601 analysis timestamp")

    total_repositories: int
    verified_github_repositories_count: int
    accessible_repositories_count: int
    renamed_or_transferred_count: int
    unavailable_or_deleted_count: int
    unverified_or_unknown_github_count: int

    swh_archived_total_count: int
    swh_archived_accessible_count: int
    swh_archived_unavailable_count: int
    swh_unavailable_count: int
    swh_unverified_or_not_checked_count: int

    unavailable_with_any_archive_evidence_count: int = Field(
        ..., description="GitHub-unavailable repositories that still have SWH, GH Archive, or local snapshot evidence"
    )
    unavailable_without_archive_evidence_count: int

    # Percentages strictly None when valid denominator == 0
    accessible_percentage: Optional[float] = None
    unavailable_percentage_of_verified_github: Optional[float] = None
    unavailable_percentage_of_total: Optional[float] = None
    swh_coverage_percentage_of_checked: Optional[float] = None
    swh_coverage_percentage_among_unavailable: Optional[float] = None
    survivorship_loss_percentage_without_archives: Optional[float] = Field(
        None,
        description="Percentage of GitHub-verified cohort unavailable on live GitHub (would be lost under live-only sampling)",
    )

    bias_risk_level: str = Field(..., description="'low', 'moderate', 'high', or 'insufficient_verification'")
    methodology_notes: List[str] = Field(default_factory=list)
    limitations: List[str] = Field(default_factory=list)
    repositories: List[CohortRepositoryAssessment] = Field(default_factory=list)
