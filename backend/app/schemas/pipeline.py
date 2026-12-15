"""
Pydantic Schemas for Unified M2 End-to-End Pipeline Orchestration (M2.1 -> M2.6).
"""

from typing import Optional, List, Dict, Any
from pydantic import BaseModel, Field, ConfigDict

from .mining import APIBudgetDiagnostics, CategoryCollectionStats, RateLimitInfo, RepositoryMiningData
from .archive import HistoricalTimelineSummary, MonthlyRepoActivityRecord
from .enrichment import ExternalEnrichmentBundle, PackageHint
from .snapshot import RepositorySnapshot
from .quality import DataQualityReport
from .software_heritage import CohortRepositoryAssessment, SWHOriginArchiveRecord


class M2PipelineCollectRequest(BaseModel):
    """Unified request executing M2.1 -> M2.2 -> M2.3 -> M2.6 -> M2.4 -> M2.5 in sequence."""
    url: str = Field(..., description="GitHub repository URL or 'owner/repo'")
    collector_mode: str = Field("rest", description="'rest' or 'graphql'")
    snapshot_timestamp: Optional[str] = Field(
        None, description="Optional UTC ISO-8601 timestamp for M2.4 snapshot identity"
    )
    max_pages_per_category: int = Field(3, ge=1, le=50)
    per_page: int = Field(100, ge=1, le=100)
    since: Optional[str] = None
    existing_data: Optional[RepositoryMiningData] = None

    # Optional M2.2 GH Archive / BigQuery controls
    raw_events_jsonl: Optional[str] = None
    include_bigquery_history: bool = False
    history_start_date: Optional[str] = None
    history_end_date: Optional[str] = None
    history_as_of: Optional[str] = None

    # M2.3 External Enrichment controls
    include_external_enrichment: bool = True
    package_hints: List[PackageHint] = Field(default_factory=list)

    # M2.6 Software Heritage controls
    include_software_heritage: bool = True

    # M2.4 Snapshot persistence controls
    save_snapshot: bool = True
    reuse_existing_snapshot_on_duplicate: bool = True
    previous_full_name: Optional[str] = None
    previous_repository_id: Optional[int] = None
    use_cache: bool = True


class PipelineStageStatus(BaseModel):
    stage: str
    status: str  # 'completed', 'partial', 'skipped', 'unavailable', 'error'
    detail: Optional[str] = None


class M2PipelineResponse(BaseModel):
    """End-to-end repository intelligence output integrating M2.1 through M2.6."""
    model_config = ConfigDict(extra="ignore")

    success: bool = True
    message: str
    requested_identifier: str
    canonical_full_name: str
    github_repository_id: Optional[int] = None
    snapshot_timestamp: str

    stages_executed: List[PipelineStageStatus] = Field(default_factory=list)
    api_budget: Optional[APIBudgetDiagnostics] = None
    rate_limit: Optional[RateLimitInfo] = None
    category_stats: Dict[str, CategoryCollectionStats] = Field(default_factory=dict)

    mining_data: Optional[RepositoryMiningData] = None
    historical_timeline: Optional[HistoricalTimelineSummary] = None
    historical_monthly_activity: List[MonthlyRepoActivityRecord] = Field(default_factory=list)
    external_enrichment: Optional[ExternalEnrichmentBundle] = None
    software_heritage: Optional[SWHOriginArchiveRecord] = None
    snapshot: RepositorySnapshot
    stored_snapshot_path: Optional[str] = None
    duplicate_snapshot_reused: bool = False
    quality_report: DataQualityReport
    survivorship_assessment: Optional[CohortRepositoryAssessment] = None
    warnings: List[str] = Field(default_factory=list)
