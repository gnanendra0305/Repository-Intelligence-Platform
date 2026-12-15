import logging
from typing import Optional
from fastapi import FastAPI, Query, HTTPException, status
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse

from .config import settings
from .schemas.repository import (
    RepositoryAnalyzeRequest,
    RepositoryAnalyzeResponse,
    ErrorResponse,
)
from .schemas.metric import (
    MetricDefinition,
    MetricListResponse,
    MetricDetailResponse,
    CHAOSSFamily,
    LinakerArea,
    MetricType,
)
from .schemas.mining import (
    RepositoryMiningRequest,
    RepositoryMiningResponse,
)
from .schemas.graphql_mining import (
    GraphQLMiningRequest,
    GraphQLMiningResponse,
)
from .schemas.archive import (
    GHArchiveIngestionRequest,
    GHArchiveIngestionResponse,
    BigQueryHistoricalRequest,
    BigQueryHistoricalResponse,
    HistoricalReconstructRequest,
    HistoricalReconstructionResult,
    HistoricalEventRecord,
)
from .schemas.enrichment import (
    ExternalEnrichmentRequest,
    ExternalEnrichmentResponse,
)
from .schemas.snapshot import (
    CreateSnapshotRequest,
    CreateSnapshotResponse,
    RepositorySnapshot,
    SnapshotListResponse,
    SnapshotComparisonResult,
    SnapshotReplayResponse,
)
from .schemas.quality import (
    EvaluateQualityRequest,
    QualityCheckResponse,
)
from .schemas.software_heritage import (
    SWHCheckRequest,
    SWHCheckResponse,
    SWHArchiveHistoryResponse,
    SurvivorshipBiasRequest,
    SurvivorshipBiasReport,
)
from .schemas.pipeline import (
    M2PipelineCollectRequest,
    M2PipelineResponse,
)
from .schemas.indicators import (
    CalculateIndicatorsRequest,
    CalculateIndicatorsResponse,
    HealthIndexResult,
)
from .schemas.survival import (
    SurvivalObservation,
    SurvivalEstimateRequest,
    SurvivalAnalysisReport,
    SingleRepoSurvivalAssessment,
)
from .schemas.report import (
    GenerateReportRequest,
    GenerateReportResponse,
    RepositoryHealthReport,
)
from .services.github_service import (
    github_service,
    GitHubAPIException,
    RepositoryNotFoundError,
    RateLimitExceededError,
)
from .services.metric_registry import metric_registry_service
from .services.mining_service import mining_service
from .services.indicator_service import indicator_service
from .services.survival_service import survival_service
from .services.report_service import report_service
from .services.graphql_service import graphql_service
from .services.archive_service import archive_service
from .services.bigquery_archive_service import bigquery_archive_service
from .services.enrichment_service import enrichment_service
from .services.snapshot_service import snapshot_service, DuplicateSnapshotError
from .services.quality_service import quality_service
from .services.software_heritage_service import software_heritage_service
from .services.pipeline_service import pipeline_service
from .utils.validators import parse_github_repo

# Configure logging
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s"
)
logger = logging.getLogger("rip-backend")

app = FastAPI(
    title=settings.PROJECT_NAME,
    version=settings.PROJECT_VERSION,
    description=(
        "Backend API for AI-Assisted Developer Decision Support and Repository Intelligence Platform. "
        "Phase 1: GitHub Repository Data Collection."
    ),
    docs_url="/docs",
    redoc_url="/redoc",
)

# Configure CORS so the React frontend can seamlessly connect
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],  # Permits local dev frontends (Vite on 5173, etc.)
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)


@app.get("/health", tags=["System"])
async def health_check():
    """Health check endpoint to verify backend service status."""
    return {
        "status": "healthy",
        "service": settings.PROJECT_NAME,
        "version": settings.PROJECT_VERSION,
        "phase": "Phase 1: GitHub Repository Data Collection"
    }


@app.post(
    f"{settings.API_V1_PREFIX}/repository/analyze",
    response_model=RepositoryAnalyzeResponse,
    responses={
        400: {"model": ErrorResponse, "description": "Invalid repository URL or identifier"},
        404: {"model": ErrorResponse, "description": "Repository not found on GitHub"},
        429: {"model": ErrorResponse, "description": "GitHub API rate limit exceeded"},
        500: {"model": ErrorResponse, "description": "Internal server or API error"},
    },
    tags=["Repository Data Collection"]
)
async def analyze_repository_post(payload: RepositoryAnalyzeRequest):
    """
    Step 1 & Step 2: Accept a repository URL, validate it, and fetch metadata via GitHub REST API.
    """
    logger.info("Received analyze request for URL: %s", payload.url)
    try:
        repo_info, meta = await github_service.fetch_repository(payload.url)
        return RepositoryAnalyzeResponse(
            success=True,
            message="Repository information collected successfully.",
            data=repo_info,
            rate_limit_remaining=meta.get("remaining"),
            rate_limit_reset=meta.get("reset")
        )
    except ValueError as ve:
        logger.warning("Validation error for '%s': %s", payload.url, str(ve))
        return JSONResponse(
            status_code=status.HTTP_400_BAD_REQUEST,
            content=ErrorResponse(
                success=False,
                error_code="INVALID_REPOSITORY_URL",
                message=str(ve),
                details="Please provide a valid GitHub repository URL (e.g., https://github.com/fastapi/fastapi) or shorthand (owner/repo)."
            ).model_dump()
        )
    except GitHubAPIException as ge:
        logger.error("GitHub API error: %s (status %d)", ge.message, ge.status_code)
        return JSONResponse(
            status_code=ge.status_code,
            content=ErrorResponse(
                success=False,
                error_code=f"GITHUB_API_ERROR_{ge.status_code}",
                message=ge.message,
                details=ge.details
            ).model_dump()
        )
    except Exception as e:
        logger.exception("Unexpected server error processing '%s': %s", payload.url, str(e))
        return JSONResponse(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            content=ErrorResponse(
                success=False,
                error_code="INTERNAL_SERVER_ERROR",
                message="An unexpected server error occurred while retrieving repository information.",
                details=str(e)
            ).model_dump()
        )


@app.get(
    f"{settings.API_V1_PREFIX}/repository",
    response_model=RepositoryAnalyzeResponse,
    tags=["Repository Data Collection"]
)
async def analyze_repository_get(url: str = Query(..., description="GitHub repository URL or owner/repo")):
    """
    GET endpoint for repository analysis to allow easy browser or cURL testing.
    """
    req = RepositoryAnalyzeRequest(url=url)
    return await analyze_repository_post(req)


@app.get(
    f"{settings.API_V1_PREFIX}/metrics",
    response_model=MetricListResponse,
    tags=["Metric Registry (M0.1)"]
)
async def get_metrics(
    chaoss_family: Optional[str] = Query(None, description="Filter by CHAOSS Metric Family (e.g. 'Evolution', 'Risk', 'Value', 'Common Metrics')"),
    linaker_area: Optional[str] = Query(None, description="Filter by Linåker et al. (2026) Health Area (e.g. 'Community Productivity', 'Production Process')"),
    metric_type: Optional[str] = Query(None, description="Filter by metric type ('health', 'context', 'data_quality', 'derived')")
):
    """
    M0.1: Retrieve repository health and sustainability metrics from the canonical Metric Registry.
    Supports primary filtering by CHAOSS Working Group Family and secondary filtering by Linåker Health Area.
    """
    metrics = metric_registry_service.get_all_metrics()
    total = len(metrics)

    if chaoss_family:
        metrics = [m for m in metrics if m.chaoss_family.lower() == chaoss_family.strip().lower()]
    if linaker_area:
        metrics = [m for m in metrics if m.linaker_area.lower() == linaker_area.strip().lower()]
    if metric_type:
        metrics = [m for m in metrics if m.metric_type.lower() == metric_type.strip().lower()]

    return MetricListResponse(
        success=True,
        count=len(metrics),
        total_registered=total,
        chaoss_family_filter=chaoss_family,
        linaker_area_filter=linaker_area,
        metric_type_filter=metric_type,
        data=metrics
    )


@app.get(
    f"{settings.API_V1_PREFIX}/metrics/{{metric_id}}",
    response_model=MetricDetailResponse,
    responses={
        404: {"model": ErrorResponse, "description": "Metric not found in registry"}
    },
    tags=["Metric Registry (M0.1)"]
)
async def get_metric_by_id(metric_id: str):
    """
    M0.1: Retrieve detailed metadata, formula, payload dependencies, and research provenance for a single metric.
    """
    metric = metric_registry_service.get_metric_by_id(metric_id)
    if not metric:
        return JSONResponse(
            status_code=status.HTTP_404_NOT_FOUND,
            content=ErrorResponse(
                success=False,
                error_code="METRIC_NOT_FOUND",
                message=f"Metric '{metric_id}' was not found in the Metric Registry.",
                details="Use GET /api/metrics to view all registered canonical metric IDs."
            ).model_dump()
        )
    return MetricDetailResponse(success=True, data=metric)


@app.post(
    f"{settings.API_V1_PREFIX}/repository/mine",
    response_model=RepositoryMiningResponse,
    responses={
        400: {"model": ErrorResponse, "description": "Invalid repository URL or identifier"},
        404: {"model": ErrorResponse, "description": "Repository not found on GitHub"},
        429: {"model": ErrorResponse, "description": "GitHub API rate limit exceeded"},
        500: {"model": ErrorResponse, "description": "Internal server or API error"},
    },
    tags=["Repository Mining (M0.2)"]
)
async def mine_repository_post(payload: RepositoryMiningRequest):
    """
    M0.2: Structured repository data collection pipeline.
    Collects repository metadata, pull requests, issues (excluding PRs),
    commits, and contributors with multi-page pagination and rate-limit tracking.
    """
    logger.info("Received mining request for URL: %s", payload.url)
    try:
        result = await mining_service.mine_repository(payload)
        return result
    except ValueError as ve:
        logger.warning("Validation error for mining '%s': %s", payload.url, str(ve))
        return JSONResponse(
            status_code=status.HTTP_400_BAD_REQUEST,
            content=ErrorResponse(
                success=False,
                error_code="INVALID_REPOSITORY_URL",
                message=str(ve),
                details="Please provide a valid GitHub repository URL (e.g. https://github.com/fastapi/fastapi) or owner/repo."
            ).model_dump()
        )
    except RepositoryNotFoundError as rnfe:
        return JSONResponse(
            status_code=status.HTTP_404_NOT_FOUND,
            content=ErrorResponse(
                success=False,
                error_code="REPOSITORY_NOT_FOUND",
                message=rnfe.message,
                details=rnfe.details
            ).model_dump()
        )
    except RateLimitExceededError as rle:
        return JSONResponse(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            content=ErrorResponse(
                success=False,
                error_code="RATE_LIMIT_EXCEEDED",
                message=rle.message,
                details=rle.details
            ).model_dump()
        )
    except GitHubAPIException as ge:
        logger.error("GitHub API error during mining: %s (status %d)", ge.message, ge.status_code)
        return JSONResponse(
            status_code=ge.status_code,
            content=ErrorResponse(
                success=False,
                error_code=f"GITHUB_API_ERROR_{ge.status_code}",
                message=ge.message,
                details=ge.details
            ).model_dump()
        )
    except Exception as e:
        logger.exception("Unexpected server error mining '%s': %s", payload.url, str(e))
        return JSONResponse(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            content=ErrorResponse(
                success=False,
                error_code="INTERNAL_SERVER_ERROR",
                message="An unexpected error occurred during repository mining.",
                details=str(e)
            ).model_dump()
        )


@app.get(
    f"{settings.API_V1_PREFIX}/repository/mine",
    response_model=RepositoryMiningResponse,
    tags=["Repository Mining (M0.2)"]
)
async def mine_repository_get(
    url: str = Query(..., description="GitHub repository URL or owner/repo"),
    max_pages: int = Query(3, ge=1, le=50, description="Max pagination pages per category"),
    per_page: int = Query(100, ge=1, le=100, description="Items per page"),
    since: Optional[str] = Query(None, description="ISO-8601 timestamp for incremental sync"),
    use_cache: bool = Query(True, description="Whether to utilize and update API cache"),
):
    """
    GET endpoint for repository mining pipeline to allow easy browser or cURL testing.
    """
    req = RepositoryMiningRequest(
        url=url,
        max_pages_per_category=max_pages,
        per_page=per_page,
        since=since,
        use_cache=use_cache,
    )
    return await mine_repository_post(req)


@app.post(
    f"{settings.API_V1_PREFIX}/repository/mine/graphql",
    response_model=GraphQLMiningResponse,
    responses={
        400: {"model": ErrorResponse, "description": "Invalid repository input"},
        404: {"model": ErrorResponse, "description": "Repository not found"},
        429: {"model": ErrorResponse, "description": "GraphQL rate limit exceeded"},
        500: {"model": ErrorResponse, "description": "GraphQL server error"},
    },
    tags=["Repository Mining (M0.2 GraphQL)"]
)
async def mine_repository_graphql_post(payload: GraphQLMiningRequest):
    """
    M0.2: GitHub GraphQL API repository mining pipeline.
    Collects repository metadata, pull requests (with reviews), issues, commits,
    and mentionable contributors in a single batched query with cursor pagination.
    """
    try:
        return await graphql_service.mine_repository(payload)
    except ValueError as ve:
        return JSONResponse(
            status_code=status.HTTP_400_BAD_REQUEST,
            content=ErrorResponse(
                success=False,
                error_code="INVALID_REPOSITORY_URL",
                message=str(ve),
            ).model_dump()
        )
    except RuntimeError as re:
        err_msg = str(re)
        if "rate limit" in err_msg.lower():
            return JSONResponse(
                status_code=status.HTTP_429_TOO_MANY_REQUESTS,
                content=ErrorResponse(
                    success=False,
                    error_code="GRAPHQL_RATE_LIMIT_EXCEEDED",
                    message=err_msg,
                ).model_dump()
            )
        return JSONResponse(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            content=ErrorResponse(
                success=False,
                error_code="GRAPHQL_QUERY_ERROR",
                message=err_msg,
            ).model_dump()
        )
    except Exception as e:
        logger.exception("Unexpected error in GraphQL mining: %s", str(e))
        return JSONResponse(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            content=ErrorResponse(
                success=False,
                error_code="INTERNAL_SERVER_ERROR",
                message=str(e),
            ).model_dump()
        )


@app.get(
    f"{settings.API_V1_PREFIX}/repository/mine/graphql",
    response_model=GraphQLMiningResponse,
    tags=["Repository Mining (M0.2 GraphQL)"]
)
async def mine_repository_graphql_get(
    url: str = Query(..., description="GitHub repository URL or owner/repo"),
    max_prs: int = Query(100, ge=1, le=500, description="Max pull requests to collect"),
    max_issues: int = Query(100, ge=1, le=500, description="Max issues to collect"),
    max_commits: int = Query(100, ge=1, le=500, description="Max commits to collect"),
    since: Optional[str] = Query(None, description="ISO-8601 timestamp for incremental sync"),
    use_cache: bool = Query(True, description="Whether to utilize and update API cache"),
):
    """GET endpoint for GraphQL repository mining pipeline."""
    req = GraphQLMiningRequest(
        url=url,
        max_prs=max_prs,
        max_issues=max_issues,
        max_commits=max_commits,
        since=since,
        use_cache=use_cache,
    )
    return await mine_repository_graphql_post(req)


@app.post(
    f"{settings.API_V1_PREFIX}/archive/ingest",
    response_model=GHArchiveIngestionResponse,
    responses={
        400: {"model": ErrorResponse, "description": "Invalid archive ingestion request"},
        500: {"model": ErrorResponse, "description": "Archive processing error"},
    },
    tags=["GH Archive Historical Events (M0.2)"]
)
async def ingest_gh_archive_events(payload: GHArchiveIngestionRequest):
    """
    M0.2: Ingests and normalizes historical GitHub event streams from GH Archive / BigQuery.
    Processes PushEvent, PullRequestEvent, IssuesEvent, IssueCommentEvent, PullRequestReviewEvent, and WatchEvent.
    """
    try:
        return await archive_service.ingest_events(payload)
    except Exception as e:
        logger.exception("Error ingesting GH Archive events: %s", str(e))
        return JSONResponse(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            content=ErrorResponse(
                success=False,
                error_code="ARCHIVE_INGESTION_ERROR",
                message=str(e),
            ).model_dump()
        )


@app.post(
    f"{settings.API_V1_PREFIX}/archive/bigquery/collect",
    response_model=BigQueryHistoricalResponse,
    responses={
        400: {"model": ErrorResponse, "description": "Invalid BigQuery historical request"},
        500: {"model": ErrorResponse, "description": "BigQuery collection error"},
    },
    tags=["GH Archive Historical Events (M2.2)"]
)
async def collect_bigquery_historical_events(payload: BigQueryHistoricalRequest):
    """
    M2.2: Collects cost-guarded historical GH Archive events via Google BigQuery
    (or replays matching reproducible snapshots) with monthly aggregation and optional time-t reconstruction.
    """
    try:
        return bigquery_archive_service.collect_historical_events(payload)
    except ValueError as ve:
        return JSONResponse(
            status_code=status.HTTP_400_BAD_REQUEST,
            content=ErrorResponse(
                success=False,
                error_code="INVALID_BIGQUERY_REQUEST",
                message=str(ve),
            ).model_dump()
        )
    except Exception as e:
        logger.exception("BigQuery historical collection error: %s", str(e))
        return JSONResponse(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            content=ErrorResponse(
                success=False,
                error_code="BIGQUERY_COLLECTION_ERROR",
                message=str(e),
            ).model_dump()
        )


@app.post(
    f"{settings.API_V1_PREFIX}/archive/bigquery/estimate",
    response_model=BigQueryHistoricalResponse,
    responses={
        400: {"model": ErrorResponse, "description": "Invalid BigQuery estimation request"},
    },
    tags=["GH Archive Historical Events (M2.2)"]
)
async def estimate_bigquery_historical_cost(payload: BigQueryHistoricalRequest):
    """M2.2: Runs a BigQuery dry-run cost and byte-scan estimation without reading table rows."""
    try:
        dry_req = payload.model_copy(update={"dry_run_only": True, "use_stored_snapshot": False})
        return bigquery_archive_service.collect_historical_events(dry_req)
    except ValueError as ve:
        return JSONResponse(
            status_code=status.HTTP_400_BAD_REQUEST,
            content=ErrorResponse(
                success=False,
                error_code="INVALID_BIGQUERY_REQUEST",
                message=str(ve),
            ).model_dump()
        )


@app.get(
    f"{settings.API_V1_PREFIX}/archive/snapshots",
    tags=["GH Archive Historical Events (M2.2)"]
)
async def list_historical_snapshots():
    """M2.2: Lists saved reproducible historical GH Archive event snapshots."""
    snapshots = bigquery_archive_service.list_snapshots()
    return {"success": True, "count": len(snapshots), "snapshots": snapshots}


@app.post(
    f"{settings.API_V1_PREFIX}/archive/reconstruct",
    response_model=HistoricalReconstructionResult,
    responses={
        400: {"model": ErrorResponse, "description": "Invalid reconstruction request"},
        404: {"model": ErrorResponse, "description": "Snapshot not found"},
    },
    tags=["GH Archive Historical Events (M2.2)"]
)
async def reconstruct_historical_activity(payload: HistoricalReconstructRequest):
    """
    M2.2: Reconstructs repository activity, monthly counts, and M0.3-compatible mining state
    strictly up to historical cutoff timestamp `t` (`as_of`) from raw JSONL or saved snapshot.
    """
    try:
        owner, repo = parse_github_repo(payload.repository_name)
        canonical_repo = f"{owner}/{repo}".lower()

        if payload.snapshot_filename:
            saved = bigquery_archive_service.load_snapshot(payload.snapshot_filename)
            if saved is None:
                return JSONResponse(
                    status_code=status.HTTP_404_NOT_FOUND,
                    content=ErrorResponse(
                        success=False,
                        error_code="SNAPSHOT_NOT_FOUND",
                        message=f"Historical snapshot '{payload.snapshot_filename}' was not found.",
                    ).model_dump()
                )
            events = [HistoricalEventRecord(**ev) for ev in saved.get("events", [])]
        elif payload.raw_events_jsonl:
            ingest_res = await archive_service.ingest_events(
                GHArchiveIngestionRequest(
                    repository_name=canonical_repo,
                    start_date=payload.start_date,
                    end_date=payload.end_date,
                    raw_events_jsonl=payload.raw_events_jsonl,
                )
            )
            events = ingest_res.events
        else:
            return JSONResponse(
                status_code=status.HTTP_400_BAD_REQUEST,
                content=ErrorResponse(
                    success=False,
                    error_code="MISSING_EVENT_SOURCE",
                    message="Provide either 'raw_events_jsonl' or 'snapshot_filename'.",
                ).model_dump()
            )

        return archive_service.reconstruct_activity_at(
            repository_name=canonical_repo,
            events=events,
            as_of=payload.as_of,
        )
    except ValueError as ve:
        return JSONResponse(
            status_code=status.HTTP_400_BAD_REQUEST,
            content=ErrorResponse(
                success=False,
                error_code="INVALID_RECONSTRUCTION_REQUEST",
                message=str(ve),
            ).model_dump()
        )


# =============================================================================
# M2.3: External Data Enrichment (OpenSSF Scorecard, deps.dev v3, ecosyste.ms)
# =============================================================================

@app.post(
    f"{settings.API_V1_PREFIX}/enrichment/collect",
    response_model=ExternalEnrichmentResponse,
    responses={
        400: {"model": ErrorResponse, "description": "Invalid repository identifier"},
        500: {"model": ErrorResponse, "description": "External enrichment failure"},
    },
    tags=["External Data Enrichment (M2.3)"]
)
async def collect_external_enrichment_post(payload: ExternalEnrichmentRequest):
    """
    M2.3: Enriches a GitHub repository via OpenSSF Scorecard, deps.dev v3, and ecosyste.ms.
    Keeps missing/unavailable/not-applicable fields distinct and preserves M0.3 RHI unchanged.
    """
    try:
        return await enrichment_service.enrich_repository(payload)
    except ValueError as ve:
        return JSONResponse(
            status_code=status.HTTP_400_BAD_REQUEST,
            content=ErrorResponse(
                success=False,
                error_code="INVALID_URL",
                message=str(ve),
            ).model_dump()
        )
    except Exception as e:
        logger.exception("External enrichment error: %s", str(e))
        return JSONResponse(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            content=ErrorResponse(
                success=False,
                error_code="EXTERNAL_ENRICHMENT_ERROR",
                message=str(e),
            ).model_dump()
        )


@app.get(
    f"{settings.API_V1_PREFIX}/enrichment/collect",
    response_model=ExternalEnrichmentResponse,
    tags=["External Data Enrichment (M2.3)"]
)
async def collect_external_enrichment_get(
    url: str = Query(..., description="GitHub repository URL or owner/repo"),
    use_cache: bool = Query(True, description="Whether to use cached external enrichment responses"),
    save_snapshot: bool = Query(False, description="Persist normalized enrichment snapshot locally"),
):
    """GET convenience endpoint for M2.3 external repository enrichment."""
    req = ExternalEnrichmentRequest(url=url, use_cache=use_cache, save_snapshot=save_snapshot)
    return await collect_external_enrichment_post(req)


# =============================================================================
# M2.4: Time-Based Snapshot Storage & Longitudinal Replay Endpoints
# =============================================================================

@app.post(
    f"{settings.API_V1_PREFIX}/snapshots",
    response_model=CreateSnapshotResponse,
    responses={
        400: {"model": ErrorResponse, "description": "Invalid repository URL or timestamp"},
        409: {"model": ErrorResponse, "description": "Duplicate snapshot for (repository, timestamp)"},
        500: {"model": ErrorResponse, "description": "Snapshot persistence error"},
    },
    tags=["Time-Based Snapshot Storage (M2.4)"]
)
async def create_repository_snapshot(payload: CreateSnapshotRequest):
    """M2.4: Create and persist a time-based repository snapshot with HMAC contributor pseudonymisation."""
    try:
        return await snapshot_service.create_snapshot(payload)
    except DuplicateSnapshotError as dse:
        return JSONResponse(
            status_code=status.HTTP_409_CONFLICT,
            content=ErrorResponse(
                success=False,
                error_code="DUPLICATE_SNAPSHOT",
                message=str(dse),
            ).model_dump()
        )
    except ValueError as ve:
        return JSONResponse(
            status_code=status.HTTP_400_BAD_REQUEST,
            content=ErrorResponse(
                success=False,
                error_code="INVALID_SNAPSHOT_REQUEST",
                message=str(ve),
            ).model_dump()
        )
    except Exception as e:
        logger.exception("Error creating snapshot: %s", str(e))
        return JSONResponse(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            content=ErrorResponse(
                success=False,
                error_code="SNAPSHOT_ERROR",
                message=str(e),
            ).model_dump()
        )


@app.get(
    f"{settings.API_V1_PREFIX}/snapshots",
    response_model=SnapshotListResponse,
    tags=["Time-Based Snapshot Storage (M2.4)"]
)
async def list_repository_snapshots(
    url: str = Query(..., description="GitHub repository URL or owner/repo")
):
    """M2.4: List persisted snapshots for a repository in chronological UTC order."""
    try:
        return snapshot_service.list_snapshots(url)
    except ValueError as ve:
        return JSONResponse(
            status_code=status.HTTP_400_BAD_REQUEST,
            content=ErrorResponse(
                success=False,
                error_code="INVALID_URL",
                message=str(ve),
            ).model_dump()
        )


@app.get(
    f"{settings.API_V1_PREFIX}/snapshots/item",
    response_model=RepositorySnapshot,
    responses={404: {"model": ErrorResponse, "description": "Snapshot not found"}},
    tags=["Time-Based Snapshot Storage (M2.4)"]
)
async def get_repository_snapshot_by_timestamp(
    url: str = Query(..., description="GitHub repository URL or owner/repo"),
    timestamp: str = Query(..., description="ISO-8601 snapshot timestamp"),
):
    """M2.4: Retrieve a saved snapshot by `(repository, UTC timestamp)`."""
    try:
        snap = snapshot_service.get_snapshot_by_timestamp(url, timestamp)
        if snap is None:
            return JSONResponse(
                status_code=status.HTTP_404_NOT_FOUND,
                content=ErrorResponse(
                    success=False,
                    error_code="SNAPSHOT_NOT_FOUND",
                    message=f"No snapshot stored for '{url}' at timestamp '{timestamp}'.",
                ).model_dump()
            )
        return snap
    except ValueError as ve:
        return JSONResponse(
            status_code=status.HTTP_400_BAD_REQUEST,
            content=ErrorResponse(
                success=False,
                error_code="INVALID_SNAPSHOT_QUERY",
                message=str(ve),
            ).model_dump()
        )


@app.get(
    f"{settings.API_V1_PREFIX}/snapshots/compare",
    response_model=SnapshotComparisonResult,
    responses={404: {"model": ErrorResponse, "description": "Snapshot not found"}},
    tags=["Time-Based Snapshot Storage (M2.4)"]
)
async def compare_repository_snapshots(
    url: str = Query(..., description="GitHub repository URL or owner/repo"),
    timestamp_a: str = Query(..., description="First ISO-8601 snapshot timestamp"),
    timestamp_b: str = Query(..., description="Second ISO-8601 snapshot timestamp"),
):
    """M2.4: Compare two saved snapshots of a repository across metrics, contributors, and coverage."""
    try:
        return snapshot_service.compare_snapshots(url, timestamp_a, timestamp_b)
    except FileNotFoundError as fnf:
        return JSONResponse(
            status_code=status.HTTP_404_NOT_FOUND,
            content=ErrorResponse(
                success=False,
                error_code="SNAPSHOT_NOT_FOUND",
                message=str(fnf),
            ).model_dump()
        )
    except ValueError as ve:
        return JSONResponse(
            status_code=status.HTTP_400_BAD_REQUEST,
            content=ErrorResponse(
                success=False,
                error_code="INVALID_COMPARISON_QUERY",
                message=str(ve),
            ).model_dump()
        )


@app.get(
    f"{settings.API_V1_PREFIX}/snapshots/replay",
    response_model=SnapshotReplayResponse,
    responses={404: {"model": ErrorResponse, "description": "Snapshot not found"}},
    tags=["Time-Based Snapshot Storage (M2.4)"]
)
async def replay_repository_snapshot(
    url: str = Query(..., description="GitHub repository URL or owner/repo"),
    timestamp: str = Query(..., description="ISO-8601 snapshot timestamp"),
    evaluate_indicators: bool = Query(True, description="Evaluate read-only M0.3 indicators from saved data"),
):
    """M2.4: Replay a saved snapshot offline without re-collecting GitHub API data."""
    try:
        return snapshot_service.replay_snapshot(url, timestamp, evaluate_indicators=evaluate_indicators)
    except FileNotFoundError as fnf:
        return JSONResponse(
            status_code=status.HTTP_404_NOT_FOUND,
            content=ErrorResponse(
                success=False,
                error_code="SNAPSHOT_NOT_FOUND",
                message=str(fnf),
            ).model_dump()
        )
    except ValueError as ve:
        return JSONResponse(
            status_code=status.HTTP_400_BAD_REQUEST,
            content=ErrorResponse(
                success=False,
                error_code="INVALID_REPLAY_QUERY",
                message=str(ve),
            ).model_dump()
        )


# =============================================================================
# M2.5: Data Quality Checks, Rename Identity & Fork Detection Endpoints
# =============================================================================

@app.get(
    f"{settings.API_V1_PREFIX}/snapshots/quality",
    response_model=QualityCheckResponse,
    responses={404: {"model": ErrorResponse, "description": "Snapshot not found"}},
    tags=["Data Quality Checks (M2.5)"]
)
async def get_snapshot_data_quality(
    url: str = Query(..., description="GitHub repository URL or owner/repo (current or prior name)"),
    timestamp: str = Query(..., description="ISO-8601 snapshot timestamp"),
):
    """M2.5: Retrieve or compute read-only M2.5 data-quality report for a persisted snapshot."""
    try:
        report = snapshot_service.get_snapshot_quality(url, timestamp)
        return QualityCheckResponse(
            success=True,
            message="Snapshot data quality report retrieved successfully.",
            report=report,
        )
    except FileNotFoundError as fnf:
        return JSONResponse(
            status_code=status.HTTP_404_NOT_FOUND,
            content=ErrorResponse(
                success=False,
                error_code="SNAPSHOT_NOT_FOUND",
                message=str(fnf),
            ).model_dump()
        )
    except ValueError as ve:
        return JSONResponse(
            status_code=status.HTTP_400_BAD_REQUEST,
            content=ErrorResponse(
                success=False,
                error_code="INVALID_QUALITY_QUERY",
                message=str(ve),
            ).model_dump()
        )


@app.get(
    f"{settings.API_V1_PREFIX}/snapshots/identity",
    tags=["Data Quality Checks (M2.5)"]
)
async def get_repository_identity_aliases(
    url: str = Query(..., description="GitHub repository URL or owner/repo"),
):
    """M2.5: Inspect tracked GitHub numeric repository_id and historical rename/move aliases."""
    try:
        info = snapshot_service.get_repository_identity_info(url)
        return {"success": True, "data": info}
    except ValueError as ve:
        return JSONResponse(
            status_code=status.HTTP_400_BAD_REQUEST,
            content=ErrorResponse(
                success=False,
                error_code="INVALID_URL",
                message=str(ve),
            ).model_dump()
        )


@app.post(
    f"{settings.API_V1_PREFIX}/quality/evaluate",
    response_model=QualityCheckResponse,
    responses={400: {"model": ErrorResponse, "description": "Invalid repository input"}},
    tags=["Data Quality Checks (M2.5)"]
)
async def evaluate_data_quality_post(payload: EvaluateQualityRequest):
    """M2.5: Evaluate rule-based data-quality checks directly on provided mining payloads."""
    try:
        owner, repo = parse_github_repo(payload.url)
        requested_repo = f"{owner}/{repo}".lower()
        md = payload.mining_data
        repo_meta = md.repository if md is not None else None
        canonical = (
            repo_meta.full_name.strip().lower()
            if (repo_meta and repo_meta.full_name)
            else requested_repo
        )

        # Build availability using snapshot_service without writing to disk
        from .schemas.snapshot import HistoricalActivitySnapshotSummary
        from .schemas.enrichment import DataAvailabilityStatus
        hist_summary = HistoricalActivitySnapshotSummary(status=DataAvailabilityStatus.UNAVAILABLE)
        avail = snapshot_service._build_availability(repo_meta, md, hist_summary, None)

        aliases = [payload.previous_full_name] if payload.previous_full_name else []
        report = quality_service.evaluate_snapshot_quality(
            repository_full_name=canonical,
            requested_name=requested_repo,
            repo_meta=repo_meta,
            pull_requests_count=len(md.pull_requests) if md is not None else None,
            issues_count=len(md.issues) if md is not None else None,
            commits_count=len(md.commits) if md is not None else None,
            contributors_count=len(md.contributors) if md is not None else None,
            data_availability=avail,
            historical_activity=hist_summary,
            external_enrichment=None,
            category_stats=payload.category_stats,
            known_aliases=aliases,
            previous_repository_id=payload.previous_repository_id,
            collection_source=payload.collection_source,
            snapshot_timestamp=payload.snapshot_timestamp,
        )
        return QualityCheckResponse(
            success=True,
            message="Data quality evaluation completed.",
            report=report,
        )
    except ValueError as ve:
        return JSONResponse(
            status_code=status.HTTP_400_BAD_REQUEST,
            content=ErrorResponse(
                success=False,
                error_code="INVALID_QUALITY_REQUEST",
                message=str(ve),
            ).model_dump()
        )


# =============================================================================
# M2.6: Software Heritage Archival Verification & Survivorship Bias Analysis
# =============================================================================

@app.post(
    f"{settings.API_V1_PREFIX}/archive/software-heritage/check",
    response_model=SWHCheckResponse,
    responses={400: {"model": ErrorResponse, "description": "Invalid repository URL"}},
    tags=["Software Heritage & Survivorship Bias (M2.6)"]
)
async def check_software_heritage_post(payload: SWHCheckRequest):
    """
    M2.6: Check Software Heritage archival origin/visits and optionally GitHub availability,
    persisting append-only archival evidence inside M2.4 snapshot storage.
    """
    try:
        return await software_heritage_service.check_repository(payload)
    except ValueError as ve:
        return JSONResponse(
            status_code=status.HTTP_400_BAD_REQUEST,
            content=ErrorResponse(
                success=False,
                error_code="INVALID_SWH_REQUEST",
                message=str(ve),
            ).model_dump()
        )
    except Exception as e:
        logger.exception("Software Heritage check error: %s", str(e))
        return JSONResponse(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            content=ErrorResponse(
                success=False,
                error_code="SWH_CHECK_ERROR",
                message=str(e),
            ).model_dump()
        )


@app.get(
    f"{settings.API_V1_PREFIX}/archive/software-heritage/check",
    response_model=SWHCheckResponse,
    tags=["Software Heritage & Survivorship Bias (M2.6)"]
)
async def check_software_heritage_get(
    url: str = Query(..., description="GitHub repository URL or owner/repo"),
    verify_github: bool = Query(True, description="Also check GitHub REST availability"),
    use_cache: bool = Query(True, description="Use cached SWH origin lookup when valid"),
    save_history: bool = Query(True, description="Append check record without overwriting prior history"),
):
    """GET convenience endpoint for M2.6 Software Heritage archival verification."""
    req = SWHCheckRequest(
        url=url,
        verify_github=verify_github,
        use_cache=use_cache,
        save_history=save_history,
    )
    return await check_software_heritage_post(req)


@app.get(
    f"{settings.API_V1_PREFIX}/archive/software-heritage/history",
    response_model=SWHArchiveHistoryResponse,
    responses={400: {"model": ErrorResponse, "description": "Invalid repository identifier"}},
    tags=["Software Heritage & Survivorship Bias (M2.6)"]
)
async def get_software_heritage_history(
    url: str = Query(..., description="GitHub repository URL or owner/repo"),
):
    """M2.6: Retrieve stored append-only Software Heritage archival history for a repository."""
    try:
        return software_heritage_service.get_archive_history(url)
    except ValueError as ve:
        return JSONResponse(
            status_code=status.HTTP_400_BAD_REQUEST,
            content=ErrorResponse(
                success=False,
                error_code="INVALID_URL",
                message=str(ve),
            ).model_dump()
        )


@app.post(
    f"{settings.API_V1_PREFIX}/analysis/survivorship-bias",
    response_model=SurvivorshipBiasReport,
    responses={400: {"model": ErrorResponse, "description": "Invalid cohort request"}},
    tags=["Software Heritage & Survivorship Bias (M2.6)"]
)
async def analyze_cohort_survivorship_bias(payload: SurvivorshipBiasRequest):
    """
    M2.6: Quantify survivorship bias exposure across a repository cohort by separating accessible,
    renamed, genuinely unavailable (404), and unverified repositories plus Software Heritage archive coverage.
    """
    try:
        return await software_heritage_service.analyze_survivorship_bias(payload)
    except ValueError as ve:
        return JSONResponse(
            status_code=status.HTTP_400_BAD_REQUEST,
            content=ErrorResponse(
                success=False,
                error_code="INVALID_SURVIVORSHIP_REQUEST",
                message=str(ve),
            ).model_dump()
        )
    except Exception as e:
        logger.exception("Survivorship bias analysis error: %s", str(e))
        return JSONResponse(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            content=ErrorResponse(
                success=False,
                error_code="SURVIVORSHIP_ANALYSIS_ERROR",
                message=str(e),
            ).model_dump()
        )


@app.post(
    f"{settings.API_V1_PREFIX}/pipeline/m2/collect",
    response_model=M2PipelineResponse,
    responses={
        400: {"model": ErrorResponse, "description": "Invalid repository URL or timestamp"},
        409: {"model": ErrorResponse, "description": "Duplicate snapshot when reuse_existing_snapshot_on_duplicate=false"},
        500: {"model": ErrorResponse, "description": "Pipeline execution error"},
    },
    tags=["Unified M2 Pipeline (M2.1–M2.6)"]
)
async def collect_m2_pipeline_post(payload: M2PipelineCollectRequest):
    """
    Unified M2.1–M2.6 pipeline:
    GitHub URL -> M2.1 REST/GraphQL Mining -> M2.2 Historical Archive -> M2.3 External Enrichment
    -> M2.6 Software Heritage Verification -> M2.4 Snapshot Storage -> M2.5 Quality Report.
    """
    try:
        return await pipeline_service.collect_repository_pipeline(payload)
    except DuplicateSnapshotError as dse:
        return JSONResponse(
            status_code=status.HTTP_409_CONFLICT,
            content=ErrorResponse(
                success=False,
                error_code="DUPLICATE_SNAPSHOT",
                message=str(dse),
            ).model_dump()
        )
    except ValueError as ve:
        return JSONResponse(
            status_code=status.HTTP_400_BAD_REQUEST,
            content=ErrorResponse(
                success=False,
                error_code="INVALID_PIPELINE_REQUEST",
                message=str(ve),
            ).model_dump()
        )
    except Exception as e:
        logger.exception("Unified M2 pipeline error: %s", str(e))
        return JSONResponse(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            content=ErrorResponse(
                success=False,
                error_code="M2_PIPELINE_ERROR",
                message=str(e),
            ).model_dump()
        )



# =============================================================================
# M0.3: Composite Indicators & Repository Health Index Endpoints
# =============================================================================

@app.post(
    f"{settings.API_V1_PREFIX}/indicators/calculate",
    response_model=CalculateIndicatorsResponse,
    responses={
        400: {"model": ErrorResponse, "description": "Invalid payload or repository URL"},
        404: {"model": ErrorResponse, "description": "Repository not found"},
        500: {"model": ErrorResponse, "description": "Calculation error"},
    },
    tags=["Composite Indicators (M0.3)"]
)
async def calculate_indicators_post(payload: CalculateIndicatorsRequest):
    """
    M0.3: Calculates M0.1 registered metrics, normalizes values, evaluates dimensions,
    and computes the Repository Health Index (RHI) using M0.2 mined data or by mining a URL.
    """
    try:
        mined_data = payload.mining_data
        if not mined_data and payload.url:
            mining_res = await mining_service.mine_repository(RepositoryMiningRequest(url=payload.url))
            mined_data = mining_res.data

        if not mined_data:
            return JSONResponse(
                status_code=status.HTTP_400_BAD_REQUEST,
                content=ErrorResponse(
                    success=False,
                    error_code="MISSING_DATA",
                    message="Either 'mining_data' or a valid repository 'url' must be provided.",
                    details="Provide M0.2 mined repository data or a repository URL to collect and calculate."
                ).model_dump()
            )

        result = indicator_service.calculate_indicators(mined_data)
        return CalculateIndicatorsResponse(
            success=True,
            message="Indicators and Repository Health Index calculated successfully.",
            data=result
        )
    except ValueError as ve:
        return JSONResponse(
            status_code=status.HTTP_400_BAD_REQUEST,
            content=ErrorResponse(
                success=False,
                error_code="INVALID_REPOSITORY_INPUT",
                message=str(ve),
            ).model_dump()
        )
    except Exception as e:
        logger.exception("Error calculating indicators: %s", str(e))
        return JSONResponse(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            content=ErrorResponse(
                success=False,
                error_code="CALCULATION_ERROR",
                message=f"Failed to calculate indicators: {str(e)}",
            ).model_dump()
        )


@app.get(
    f"{settings.API_V1_PREFIX}/indicators",
    response_model=CalculateIndicatorsResponse,
    tags=["Composite Indicators (M0.3)"]
)
async def calculate_indicators_get(url: str = Query(..., description="Repository URL or owner/repo")):
    """GET convenience endpoint to mine a repository and calculate its health indicators."""
    req = CalculateIndicatorsRequest(url=url)
    return await calculate_indicators_post(req)


# =============================================================================
# M0.4: Survival Analysis Endpoints
# =============================================================================

@app.post(
    f"{settings.API_V1_PREFIX}/survival/estimate",
    response_model=SurvivalAnalysisReport,
    tags=["Survival Analysis (M0.4)"]
)
async def estimate_survival_cohort(payload: SurvivalEstimateRequest):
    """
    M0.4: Fits non-parametric Kaplan-Meier survival curves and optional Cox Proportional
    Hazards regression on a cohort of repository survival observations.
    """
    km_res = survival_service.fit_kaplan_meier(payload.observations)
    cox_res = None
    if payload.include_cox:
        cox_res = survival_service.fit_cox_ph(payload.observations)

    censored_rate = round(km_res.censored_count / km_res.sample_size, 4) if km_res.sample_size > 0 else 0.0

    return SurvivalAnalysisReport(
        dataset_type="cross_sectional_cohort",
        sample_size=km_res.sample_size,
        event_count=km_res.event_count,
        censored_count=km_res.censored_count,
        censoring_rate=censored_rate,
        kaplan_meier=km_res,
        cox_regression=cox_res,
        data_limitations=[
            "Survival estimation requires cross-sectional cohort observations with verified failure/censoring timestamps.",
            "Results valid only under proportional hazards and uninformative censoring assumptions."
        ],
        future_data_requirements=[
            "Longitudinal repository event logs from GH Archive / BigQuery for larger cohorts."
        ]
    )


@app.get(
    f"{settings.API_V1_PREFIX}/survival/benchmark",
    response_model=SurvivalAnalysisReport,
    tags=["Survival Analysis (M0.4)"]
)
async def get_survival_benchmark():
    """
    M0.4: Retrieves Kaplan-Meier survival curve and Cox regression results on the
    standard calibrated synthetic open-source repository benchmark cohort (N=150).
    """
    return survival_service.run_benchmark_analysis()


@app.get(
    f"{settings.API_V1_PREFIX}/survival/repository",
    response_model=SingleRepoSurvivalAssessment,
    tags=["Survival Analysis (M0.4)"]
)
async def assess_single_repository_survival(url: str = Query(..., description="Repository URL or owner/repo")):
    """
    M0.4: Assesses survival status, elapsed lifespan, and right-censoring diagnostics
    for an individual live repository snapshot, explaining snapshot data limitations.
    """
    try:
        repo_info, _ = await github_service.fetch_repository(url)
        return survival_service.assess_single_repository(repo_info.model_dump())
    except ValueError as ve:
        return JSONResponse(
            status_code=status.HTTP_400_BAD_REQUEST,
            content=ErrorResponse(
                success=False,
                error_code="INVALID_REPOSITORY_URL",
                message=str(ve),
            ).model_dump()
        )
    except RepositoryNotFoundError as rnfe:
        return JSONResponse(
            status_code=status.HTTP_404_NOT_FOUND,
            content=ErrorResponse(
                success=False,
                error_code="REPOSITORY_NOT_FOUND",
                message=rnfe.message,
            ).model_dump()
        )


# =============================================================================
# M0.5: Evidence-Grounded LLM Report Generation Endpoints
# =============================================================================

@app.post(
    f"{settings.API_V1_PREFIX}/report/generate",
    response_model=GenerateReportResponse,
    responses={
        400: {"model": ErrorResponse, "description": "Invalid repository input"},
        404: {"model": ErrorResponse, "description": "Repository not found"},
        500: {"model": ErrorResponse, "description": "Report generation error"},
    },
    tags=["LLM Report Generation (M0.5)"]
)
async def generate_report_post(payload: GenerateReportRequest):
    """
    M0.5: Generates a comprehensive, evidence-grounded repository intelligence report
    synthesized from M0.3 composite indicators and M0.4 survival analysis.
    Uses Gemini API if configured, with deterministic empirical fallback.
    """
    try:
        indicators = payload.indicators
        survival = payload.survival

        # If indicators not directly passed, compute from URL
        if not indicators:
            if not payload.url:
                return JSONResponse(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    content=ErrorResponse(
                        success=False,
                        error_code="MISSING_INPUT",
                        message="Either pre-calculated 'indicators' or a repository 'url' must be provided."
                    ).model_dump()
                )
            
            # Mine and compute indicators
            mining_res = await mining_service.mine_repository(RepositoryMiningRequest(url=payload.url))
            indicators = indicator_service.calculate_indicators(mining_res.data)
            survival = survival_service.assess_single_repository(mining_res.data.repository)

        if not survival:
            survival = survival_service.assess_single_repository({"full_name": indicators.repository_name})

        report = await report_service.generate_report(
            indicators=indicators,
            survival=survival,
            model_name=payload.model_name
        )

        return GenerateReportResponse(
            success=True,
            message="Repository health report generated successfully.",
            data=report
        )
    except ValueError as ve:
        return JSONResponse(
            status_code=status.HTTP_400_BAD_REQUEST,
            content=ErrorResponse(
                success=False,
                error_code="INVALID_INPUT",
                message=str(ve),
            ).model_dump()
        )
    except Exception as e:
        logger.exception("Error generating health report: %s", str(e))
        return JSONResponse(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            content=ErrorResponse(
                success=False,
                error_code="REPORT_GENERATION_ERROR",
                message=f"Failed to generate report: {str(e)}",
            ).model_dump()
        )


@app.get(
    f"{settings.API_V1_PREFIX}/report",
    response_model=GenerateReportResponse,
    tags=["LLM Report Generation (M0.5)"]
)
async def generate_report_get(url: str = Query(..., description="Repository URL or owner/repo")):
    """GET convenience endpoint to generate full health report for a repository URL."""
    req = GenerateReportRequest(url=url)
    return await generate_report_post(req)


# ---------------------------------------------------------
# M2.1: Collector Diagnostics & Cache Management
# ---------------------------------------------------------

@app.get(
    f"{settings.API_V1_PREFIX}/collector/cache",
    tags=["Collector Management (M2.1)"]
)
async def get_collector_cache_stats():
    """M2.1: Returns telemetry stats and health metrics for the collector in-memory cache."""
    from .services.cache_service import cache_service
    return {"success": True, "data": cache_service.get_stats()}


@app.delete(
    f"{settings.API_V1_PREFIX}/collector/cache",
    tags=["Collector Management (M2.1)"]
)
async def clear_collector_cache():
    """M2.1: Flushes all cached repository entries and resets cache hit/miss counters."""
    from .services.cache_service import cache_service
    cache_service.clear()
    return {"success": True, "message": "Collector cache cleared successfully."}


@app.get(
    f"{settings.API_V1_PREFIX}/collector/budget",
    tags=["Collector Management (M2.1)"]
)
async def calculate_api_budget(
    repositories: int = Query(1, ge=1, description="Number of repositories"),
    endpoints: int = Query(5, ge=1, description="Number of endpoints per repository"),
    pages: int = Query(3, ge=1, description="Average pages requested per endpoint"),
):
    """
    M2.1: Computes theoretical API budget using formula: Requests = Repositories × Endpoints × Pages.
    """
    from .services.budget_service import budget_service
    calculated = budget_service.estimate_request_budget(repositories, endpoints, pages)
    return {
        "success": True,
        "formula": "Requests = Repositories × Endpoints × Pages",
        "inputs": {
            "repositories": repositories,
            "endpoints": endpoints,
            "pages": pages,
        },
        "calculated_requests": calculated,
    }




