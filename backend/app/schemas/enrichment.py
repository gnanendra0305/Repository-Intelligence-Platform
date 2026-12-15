"""
Pydantic Schemas for M2.3: External Data Enrichment.
Sources:
1. OpenSSF Scorecard REST API (api.securityscorecards.dev)
2. Google deps.dev API v3 (api.deps.dev/v3)
3. ecosyste.ms Packages API (packages.ecosyste.ms/api/v1)

All missing, unavailable, and not-applicable fields use explicit availability statuses
and `None` numeric fields rather than coercing missing values to zero.
"""

from enum import Enum
from typing import Optional, List, Dict, Any
from pydantic import BaseModel, Field, ConfigDict


class DataAvailabilityStatus(str, Enum):
    """Distinguishes present values from missing, unavailable, not-applicable, or errored lookups."""
    AVAILABLE = "available"
    UNAVAILABLE = "unavailable"
    NOT_APPLICABLE = "not_applicable"
    ERROR = "error"


class PackageHint(BaseModel):
    """Optional caller-provided ecosystem + package hint to assist repository-to-package lookup."""
    system: str = Field(..., description="Package system/ecosystem (e.g. PYPI, NPM, CARGO)")
    name: str = Field(..., description="Published package name (e.g. fastapi, @org/pkg)")


class PackageMappingRecord(BaseModel):
    """Unified mapping from a GitHub repository to a published package."""
    model_config = ConfigDict(extra="ignore")

    system: str = Field(..., description="Normalized ecosystem identifier (e.g. PYPI, NPM, CARGO)")
    name: str = Field(..., description="Canonical package name")
    source_names: List[str] = Field(default_factory=list, description="Sources confirming this mapping")
    latest_version: Optional[str] = None


# ---------------------------------------------------------------------
# 1. OpenSSF Scorecard Models
# ---------------------------------------------------------------------

class ScorecardCheckRecord(BaseModel):
    """Individual OpenSSF Scorecard check result."""
    model_config = ConfigDict(extra="ignore")

    name: str
    score: Optional[float] = Field(
        None,
        description="Check score [0..10], or None if N/A (-1) or missing",
    )
    raw_score: Optional[int] = Field(
        None,
        description="Raw Scorecard integer score (including -1 when inconclusive/N/A)",
    )
    status: DataAvailabilityStatus = DataAvailabilityStatus.AVAILABLE
    reason: Optional[str] = None
    documentation_url: Optional[str] = None


class OpenSSFScorecardResult(BaseModel):
    """Structured OpenSSF Scorecard API enrichment result."""
    model_config = ConfigDict(extra="ignore")

    source_name: str = "openssf_scorecard"
    repository_full_name: str
    status: DataAvailabilityStatus
    collected_at: str = Field(..., description="UTC ISO-8601 collection timestamp")
    cache_hit: bool = False
    source_url: Optional[str] = None
    scorecard_date: Optional[str] = None
    scorecard_version: Optional[str] = None
    commit_sha: Optional[str] = None
    overall_score: Optional[float] = Field(
        None,
        description="Overall Scorecard score [0..10], or None when unavailable/N/A",
    )
    checks: List[ScorecardCheckRecord] = Field(default_factory=list)
    available_checks_count: int = 0
    not_applicable_checks_count: int = 0
    error_message: Optional[str] = None


# ---------------------------------------------------------------------
# 2. deps.dev API v3 Models
# ---------------------------------------------------------------------

class DepsDevVersionRecord(BaseModel):
    """Published package version metadata from deps.dev v3."""
    model_config = ConfigDict(extra="ignore")

    version: str
    published_at: Optional[str] = None
    is_default: bool = False
    is_deprecated: Optional[bool] = None
    dependent_count: Optional[int] = Field(
        None, description="Total dependents count for this version (None if unqueried/unavailable)"
    )
    direct_dependent_count: Optional[int] = None
    indirect_dependent_count: Optional[int] = None


class DepsDevPackageRecord(BaseModel):
    """Single package enriched from deps.dev API v3."""
    model_config = ConfigDict(extra="ignore")

    system: str
    name: str
    status: DataAvailabilityStatus = DataAvailabilityStatus.AVAILABLE
    default_version: Optional[str] = None
    versions_count: Optional[int] = None
    versions: List[DepsDevVersionRecord] = Field(default_factory=list)
    dependent_count: Optional[int] = Field(
        None, description="Dependent count on queried/default version (None if unsupported or unavailable)"
    )
    direct_dependent_count: Optional[int] = None
    indirect_dependent_count: Optional[int] = None
    error_message: Optional[str] = None


class DepsDevResult(BaseModel):
    """Structured deps.dev API v3 enrichment result for a GitHub repository."""
    model_config = ConfigDict(extra="ignore")

    source_name: str = "deps_dev_v3"
    repository_full_name: str
    status: DataAvailabilityStatus
    collected_at: str = Field(..., description="UTC ISO-8601 query timestamp")
    cache_hit: bool = False
    source_url: Optional[str] = None
    packages: List[DepsDevPackageRecord] = Field(default_factory=list)
    packages_identified_count: int = 0
    error_message: Optional[str] = None


# ---------------------------------------------------------------------
# 3. ecosyste.ms Models
# ---------------------------------------------------------------------

class EcosystemsPackageRecord(BaseModel):
    """Package metadata, versions, and adoption indicators from ecosyste.ms."""
    model_config = ConfigDict(extra="ignore")

    ecosystem: str
    name: str
    registry_url: Optional[str] = None
    description: Optional[str] = None
    licenses: Optional[str] = None
    latest_release_number: Optional[str] = None
    latest_release_published_at: Optional[str] = None
    first_release_published_at: Optional[str] = None
    versions_count: Optional[int] = None
    downloads: Optional[int] = Field(None, description="Download count if tracked by ecosystem")
    downloads_period: Optional[str] = None
    dependent_packages_count: Optional[int] = None
    dependent_repos_count: Optional[int] = None
    dependents_count: Optional[int] = None
    homepage: Optional[str] = None
    repository_url: Optional[str] = None


class EcosystemsResult(BaseModel):
    """Structured ecosyste.ms enrichment result."""
    model_config = ConfigDict(extra="ignore")

    source_name: str = "ecosystems"
    repository_full_name: str
    status: DataAvailabilityStatus
    collected_at: str = Field(..., description="UTC ISO-8601 collection timestamp")
    cache_hit: bool = False
    source_url: Optional[str] = None
    packages: List[EcosystemsPackageRecord] = Field(default_factory=list)
    packages_identified_count: int = 0
    error_message: Optional[str] = None


# ---------------------------------------------------------------------
# Unified Enrichment Request / Bundle Response
# ---------------------------------------------------------------------

class ExternalEnrichmentRequest(BaseModel):
    """Request to enrich a GitHub repository using OpenSSF Scorecard, deps.dev v3, and ecosyste.ms."""
    url: str = Field(..., description="GitHub repository URL or 'owner/repo'")
    include_scorecard: bool = True
    include_deps_dev: bool = True
    include_ecosystems: bool = True
    package_hints: List[PackageHint] = Field(
        default_factory=list,
        description="Optional package hints if repo-to-package auto-discovery is ambiguous",
    )
    max_packages_to_enrich: int = Field(
        5, ge=1, le=20, description="Cap on per-repository package API lookups to stay within limits"
    )
    max_versions_per_package: int = Field(
        20, ge=1, le=100, description="Cap on retained version entries per package"
    )
    use_cache: bool = True
    save_snapshot: bool = False


class ExternalEnrichmentBundle(BaseModel):
    """Complete deduplicated external enrichment payload associated with a GitHub repository."""
    model_config = ConfigDict(extra="ignore")

    repository_full_name: str
    collected_at: str = Field(..., description="UTC ISO-8601 bundle collection timestamp")
    sources_succeeded: List[str] = Field(default_factory=list)
    sources_unavailable: List[str] = Field(default_factory=list)
    sources_not_applicable: List[str] = Field(default_factory=list)
    sources_errored: List[str] = Field(default_factory=list)
    package_mappings: List[PackageMappingRecord] = Field(default_factory=list)
    scorecard: Optional[OpenSSFScorecardResult] = None
    deps_dev: Optional[DepsDevResult] = None
    ecosystems: Optional[EcosystemsResult] = None
    stored_snapshot_path: Optional[str] = None
    rhi_unchanged_notice: str = (
        "External enrichment metadata is stored alongside repository intelligence; "
        "existing M0.3 RHI formulas and weights remain unchanged."
    )


class ExternalEnrichmentResponse(BaseModel):
    """API response wrapper for M2.3 external repository enrichment."""
    success: bool = True
    message: str
    data: ExternalEnrichmentBundle
