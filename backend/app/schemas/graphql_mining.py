"""
Pydantic Schemas for M0.2: GitHub GraphQL Mining Pipeline.
"""

from typing import Optional, List, Dict, Any
from pydantic import BaseModel, Field, ConfigDict
from .mining import (
    CategoryCollectionStats,
    RepositoryMiningData,
    RateLimitInfo,
    APIBudgetDiagnostics,
    IncrementalSyncDiagnostics,
)


class GraphQLRateLimit(BaseModel):
    """GitHub GraphQL API rate limit information."""
    model_config = ConfigDict(extra="ignore")

    limit: int = Field(5000, description="Total hourly point limit")
    cost: int = Field(1, description="Point cost of the executed query")
    remaining: int = Field(5000, description="Remaining point quota")
    reset_at: Optional[str] = Field(None, description="ISO-8601 reset timestamp")


class GraphQLMiningRequest(BaseModel):
    """Request payload for GraphQL-based repository mining."""
    url: str = Field(
        ...,
        description="GitHub repository URL (e.g. https://github.com/fastapi/fastapi) or owner/repo shorthand."
    )
    max_prs: int = Field(
        default=100, ge=1, le=500, description="Max pull requests to collect via cursor pagination"
    )
    max_issues: int = Field(
        default=100, ge=1, le=500, description="Max issues to collect via cursor pagination"
    )
    max_commits: int = Field(
        default=100, ge=1, le=500, description="Max commits to collect via cursor pagination"
    )
    since: Optional[str] = Field(
        default=None,
        description="ISO-8601 timestamp string for incremental sync. Collects records updated/created since this date."
    )
    existing_data: Optional[RepositoryMiningData] = Field(
        default=None,
        description="Existing records from prior collections to merge incrementally without duplicates."
    )
    use_cache: bool = Field(
        default=True,
        description="Whether to utilize and update API cache."
    )


class GraphQLMiningMetadata(BaseModel):
    """Audit and diagnostic metadata for GraphQL mining operation."""
    model_config = ConfigDict(extra="ignore")

    repository_full_name: str
    collection_timestamp: str
    status: str  # 'complete', 'partial', 'failed'
    rate_limit: GraphQLRateLimit
    pages_fetched: int
    api_budget: APIBudgetDiagnostics = Field(
        default_factory=APIBudgetDiagnostics,
        description="API budget metrics according to Requests = Repositories × Endpoints × Pages",
    )
    incremental_sync: IncrementalSyncDiagnostics = Field(
        default_factory=IncrementalSyncDiagnostics,
        description="Incremental sync record counters and timestamps",
    )
    cache_hit: bool = Field(False, description="True if response was served from cache")
    cached_requests_avoided: int = Field(0, description="Count of API calls saved by caching")
    categories: Dict[str, CategoryCollectionStats] = Field(
        default_factory=dict,
        description="Per-category counts and truncation indicators (compatible with REST mining & M2.5 quality checks)",
    )
    errors: List[str] = Field(default_factory=list)
    warnings: List[str] = Field(default_factory=list)


class GraphQLMiningResponse(BaseModel):
    """Top-level response schema for GraphQL repository mining API."""
    success: bool = True
    message: str = "GraphQL repository mining completed successfully."
    metadata: GraphQLMiningMetadata
    data: RepositoryMiningData

