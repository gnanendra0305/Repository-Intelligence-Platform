"""
Pydantic Schemas for M2.5: Data Quality Checks.
Defines transparent, rule-based quality reports, missing-vs-zero distinctions,
repository rename/move indicators, and fork/parent detection metadata.
"""

from enum import Enum
from typing import Optional, List, Dict, Any
from pydantic import BaseModel, Field, ConfigDict

from .mining import CategoryCollectionStats, RepositoryMiningData
from .snapshot import SnapshotDataAvailability
from .software_heritage import RepositoryArchivalQualityInfo


class DataQualityStatus(str, Enum):
    """Rule-based overall quality status without arbitrary numeric scores."""
    PASS = "pass"
    WARNING = "warning"
    INCOMPLETE = "incomplete"
    INSUFFICIENT = "insufficient"


class FieldObservationKind(str, Enum):
    """Explicitly distinguishes genuine zero activity from missing/unavailable or errored fields."""
    PRESENT = "present"
    GENUINE_ZERO = "genuine_zero"
    UNAVAILABLE = "unavailable"
    INCOMPLETE_PARTIAL = "incomplete_partial"
    NOT_APPLICABLE = "not_applicable"
    ERROR = "error"


class ZeroVsMissingEntry(BaseModel):
    """Explains whether a domain is non-zero present, genuine zero, or missing/unavailable."""
    model_config = ConfigDict(extra="ignore")

    field_name: str
    classification: FieldObservationKind
    observed_count: Optional[int] = Field(
        None, description="Actual integer count when collected; strictly None when missing/unavailable"
    )
    explanation: str


class RenameDetectionInfo(BaseModel):
    """Repository rename/move detection metadata anchored by immutable GitHub repository_id."""
    model_config = ConfigDict(extra="ignore")

    renamed_or_moved: bool = False
    repository_id: Optional[int] = None
    canonical_full_name: str
    requested_name: Optional[str] = None
    known_previous_names: List[str] = Field(default_factory=list)
    identity_source: str = Field(
        "full_name_only",
        description="'github_numeric_id' when immutable repository_id matched, else 'full_name_only'",
    )
    notes: Optional[str] = None


class ForkDetectionInfo(BaseModel):
    """Fork status and upstream parent repository metadata."""
    model_config = ConfigDict(extra="ignore")

    is_fork: Optional[bool] = Field(
        None, description="True if fork, False if original, None if fork flag unavailable"
    )
    fork_classification: str = Field(
        "unknown", description="'fork', 'original', or 'unknown'"
    )
    parent_full_name: Optional[str] = None
    parent_id: Optional[int] = None
    source_full_name: Optional[str] = None
    fork_isolation_warning: Optional[str] = None


class DataQualityReport(BaseModel):
    """Structured M2.5 quality assessment attached to or derived from a repository snapshot."""
    model_config = ConfigDict(extra="ignore")

    repository_full_name: str
    snapshot_id: Optional[str] = None
    snapshot_timestamp: Optional[str] = None
    collection_source: str
    evaluated_at: str = Field(..., description="UTC ISO-8601 timestamp when quality check ran")

    overall_status: DataQualityStatus
    status_rule_explanation: str
    missing_fields: List[str] = Field(default_factory=list)
    incomplete_collection_warnings: List[str] = Field(default_factory=list)
    zero_vs_missing: List[ZeroVsMissingEntry] = Field(default_factory=list)

    rename_info: RenameDetectionInfo
    fork_info: ForkDetectionInfo
    data_availability: SnapshotDataAvailability
    archival_status: Optional[RepositoryArchivalQualityInfo] = Field(
        None, description="M2.6 GitHub availability and Software Heritage archive status"
    )


class EvaluateQualityRequest(BaseModel):
    """Payload to run M2.5 data quality checks directly on mining/snapshot inputs or a repository URL."""
    url: str = Field(..., description="GitHub repository URL or owner/repo")
    mining_data: Optional[RepositoryMiningData] = None
    category_stats: Dict[str, CategoryCollectionStats] = Field(default_factory=dict)
    previous_full_name: Optional[str] = None
    previous_repository_id: Optional[int] = None
    collection_source: str = "provided"
    snapshot_timestamp: Optional[str] = None


class QualityCheckResponse(BaseModel):
    """API response wrapper for M2.5 repository/snapshot data quality reports."""
    success: bool = True
    message: str
    report: DataQualityReport
