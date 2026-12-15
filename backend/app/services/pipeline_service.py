"""
Unified M2 Pipeline Service (M2.1 -> M2.2 -> M2.3 -> M2.6 -> M2.4 -> M2.5)

Orchestrates existing M2 services without rebuilding or duplicating them:
1. Repository Identification (parse_github_repo + M2.5 identity index)
2. M2.1 REST or GraphQL Data Collection (preserving 404 vs rate-limit/API error semantics)
3. M2.2 GH Archive / BigQuery Historical Events (inline JSONL, live BigQuery if requested, or stored M2.2 snapshot replay)
4. M2.3 External Data Enrichment (OpenSSF Scorecard, deps.dev v3, ecosyste.ms)
5. M2.6 Software Heritage Archival Verification & Append-Only History + Survivorship Assessment
6. M2.4 Time-Based Snapshot Storage (HMAC-pseudonymized JSON snapshot)
7. M2.5 Rule-Based Data Quality Report linked to the snapshot
"""

import logging
from typing import Any, Dict, List, Optional

import httpx

from ..schemas.archive import (
    BigQueryHistoricalRequest,
    GHArchiveIngestionRequest,
    HistoricalTimelineSummary,
    MonthlyRepoActivityRecord,
)
from ..schemas.enrichment import ExternalEnrichmentBundle, ExternalEnrichmentRequest
from ..schemas.graphql_mining import GraphQLMiningRequest
from ..schemas.mining import (
    APIBudgetDiagnostics,
    CategoryCollectionStats,
    RateLimitInfo,
    RepositoryMiningData,
    RepositoryMiningRequest,
)
from ..schemas.pipeline import (
    M2PipelineCollectRequest,
    M2PipelineResponse,
    PipelineStageStatus,
)
from ..schemas.quality import DataQualityReport
from ..schemas.snapshot import CreateSnapshotRequest, RepositorySnapshot
from ..schemas.software_heritage import (
    CohortRepositoryInput,
    GitHubAvailabilityStatus,
    SWHCheckRequest,
    SWHOriginArchiveRecord,
    SoftwareHeritageStatus,
    SurvivorshipBiasRequest,
)
from ..utils.validators import parse_github_repo
from .archive_service import archive_service
from .bigquery_archive_service import bigquery_archive_service
from .enrichment_service import enrichment_service
from .github_service import (
    GitHubAPIException,
    GitHubConnectionError,
    RateLimitExceededError,
    RepositoryNotFoundError,
)
from .graphql_service import graphql_service
from .mining_service import mining_service
from .quality_service import quality_service
from .snapshot_service import DuplicateSnapshotError, snapshot_service
from .software_heritage_service import software_heritage_service

logger = logging.getLogger("rip-pipeline")


class M2PipelineService:
    """Orchestrates the complete reproducible M2.1 -> M2.6 pipeline."""

    async def collect_repository_pipeline(
        self,
        request: M2PipelineCollectRequest,
        *,
        github_client: Optional[httpx.AsyncClient] = None,
        enrichment_client: Optional[httpx.AsyncClient] = None,
        swh_client: Optional[httpx.AsyncClient] = None,
        bq_client: Optional[Any] = None,
    ) -> M2PipelineResponse:
        # Stage 1: Repository Identification
        owner, repo = parse_github_repo(request.url)
        requested_repo = f"{owner}/{repo}".lower()
        _, ts_utc = snapshot_service._normalize_timestamp_utc(request.snapshot_timestamp)

        id_info = snapshot_service.get_repository_identity_info(requested_repo)
        known_repo_id = id_info.get("repository_id") or request.previous_repository_id
        stages: List[PipelineStageStatus] = [
            PipelineStageStatus(
                stage="M2.0_identification",
                status="completed",
                detail=f"Normalized '{requested_repo}' (known_id={known_repo_id})",
            )
        ]
        warnings: List[str] = []

        # Stage 2: M2.1 REST / GraphQL Collection (resilient to 404 or transient GitHub errors)
        mode = (request.collector_mode or "rest").strip().lower()
        mining_data: Optional[RepositoryMiningData] = None
        api_budget: Optional[APIBudgetDiagnostics] = None
        rate_info: Optional[RateLimitInfo] = None
        cat_stats: Dict[str, CategoryCollectionStats] = {}
        gh_status = GitHubAvailabilityStatus.NOT_CHECKED
        gh_canon: Optional[str] = None
        gh_err_msg: Optional[str] = None
        m21_notes: List[str] = []

        try:
            if mode == "graphql":
                gql_res = await graphql_service.mine_repository(
                    GraphQLMiningRequest(
                        url=requested_repo,
                        since=request.since,
                        existing_data=request.existing_data,
                        use_cache=request.use_cache,
                    ),
                    client=github_client,
                )
                api_budget = gql_res.metadata.api_budget
                rate_info = RateLimitInfo(
                    remaining=gql_res.metadata.rate_limit.remaining,
                    limit=gql_res.metadata.rate_limit.limit,
                    reset_time_utc=gql_res.metadata.rate_limit.reset_at,
                    authenticated=True,
                )
                cat_stats = dict(gql_res.metadata.categories or {})
                warnings.extend(gql_res.metadata.warnings or [])
                if gql_res.success and gql_res.data.repository is not None:
                    mining_data = gql_res.data
                    gh_canon = mining_data.repository.full_name.strip().lower()
                    known_repo_id = mining_data.repository.repository_id or known_repo_id
                    gh_status = (
                        GitHubAvailabilityStatus.RENAMED_OR_TRANSFERRED
                        if gh_canon != requested_repo
                        else GitHubAvailabilityStatus.ACCESSIBLE
                    )
                    stages.append(
                        PipelineStageStatus(
                            stage="M2.1_github_graphql",
                            status="partial" if gql_res.metadata.status == "partial" else "completed",
                            detail=f"Collected GraphQL data (pages={gql_res.metadata.pages_fetched}, cost={gql_res.metadata.rate_limit.cost})",
                        )
                    )
                else:
                    err_txt = "; ".join(gql_res.metadata.errors or []) or gql_res.message
                    if "not found" in err_txt.lower() or "could not resolve to a repository" in err_txt.lower():
                        gh_status = GitHubAvailabilityStatus.DELETED_OR_UNAVAILABLE
                        stages.append(
                            PipelineStageStatus(stage="M2.1_github_graphql", status="unavailable", detail=err_txt)
                        )
                    else:
                        gh_status = GitHubAvailabilityStatus.VERIFICATION_FAILED_UNKNOWN
                        stages.append(
                            PipelineStageStatus(stage="M2.1_github_graphql", status="error", detail=err_txt)
                        )
                    gh_err_msg = err_txt
                    warnings.append(err_txt)
            else:
                mode = "rest"
                rest_res = await mining_service.mine_repository(
                    RepositoryMiningRequest(
                        url=requested_repo,
                        max_pages_per_category=request.max_pages_per_category,
                        per_page=request.per_page,
                        since=request.since,
                        existing_data=request.existing_data,
                        use_cache=request.use_cache,
                    ),
                    client=github_client,
                )
                mining_data = rest_res.data
                api_budget = rest_res.metadata.api_budget
                rate_info = rest_res.metadata.rate_limit
                cat_stats = dict(rest_res.metadata.categories or {})
                warnings.extend(rest_res.metadata.errors or [])
                warnings.extend(rest_res.metadata.warnings or [])
                m21_notes.append(f"REST mining status: {rest_res.metadata.status}")

                if rest_res.data.repository is not None:
                    gh_canon = rest_res.data.repository.full_name.strip().lower()
                    known_repo_id = rest_res.data.repository.repository_id or known_repo_id
                    gh_status = (
                        GitHubAvailabilityStatus.RENAMED_OR_TRANSFERRED
                        if gh_canon != requested_repo
                        else GitHubAvailabilityStatus.ACCESSIBLE
                    )
                else:
                    gh_status = GitHubAvailabilityStatus.VERIFICATION_FAILED_UNKNOWN

                stages.append(
                    PipelineStageStatus(
                        stage="M2.1_github_rest",
                        status="partial" if not rest_res.metadata.is_complete else "completed",
                        detail=f"Collected {rest_res.metadata.total_records_collected} records across {rest_res.metadata.pages_fetched_total} pages",
                    )
                )
        except RepositoryNotFoundError as rnfe:
            gh_status = GitHubAvailabilityStatus.DELETED_OR_UNAVAILABLE
            gh_err_msg = rnfe.message
            warnings.append(rnfe.message)
            stages.append(PipelineStageStatus(stage=f"M2.1_github_{mode}", status="unavailable", detail=rnfe.message))
        except (RateLimitExceededError, GitHubConnectionError, GitHubAPIException) as ge:
            gh_status = GitHubAvailabilityStatus.VERIFICATION_FAILED_UNKNOWN
            gh_err_msg = ge.message
            warnings.append(ge.message)
            stages.append(PipelineStageStatus(stage=f"M2.1_github_{mode}", status="error", detail=ge.message))
        except Exception as exc:
            gh_status = GitHubAvailabilityStatus.VERIFICATION_FAILED_UNKNOWN
            gh_err_msg = str(exc)
            warnings.append(gh_err_msg)
            stages.append(PipelineStageStatus(stage=f"M2.1_github_{mode}", status="error", detail=gh_err_msg))

        canonical_repo = gh_canon or requested_repo

        # Stage 3: M2.2 Historical GH Archive Collection
        hist_timeline: Optional[HistoricalTimelineSummary] = None
        hist_monthly: List[MonthlyRepoActivityRecord] = []
        if request.raw_events_jsonl:
            ingest_res = await archive_service.ingest_events(
                GHArchiveIngestionRequest(
                    repository_name=canonical_repo,
                    start_date=request.history_start_date,
                    end_date=request.history_end_date or ts_utc,
                    raw_events_jsonl=request.raw_events_jsonl,
                )
            )
            if request.history_as_of:
                recon = archive_service.reconstruct_activity_at(
                    canonical_repo, ingest_res.events, request.history_as_of
                )
                hist_timeline = recon.timeline_summary
                hist_monthly = recon.monthly_activity
            else:
                hist_timeline = ingest_res.timeline_summary
                hist_monthly = ingest_res.monthly_activity
            stages.append(
                PipelineStageStatus(
                    stage="M2.2_historical_archive",
                    status="completed",
                    detail=f"Ingested {ingest_res.unique_records_retained} historical GH Archive events",
                )
            )
        elif request.include_bigquery_history and request.history_start_date and request.history_end_date:
            bq_res = bigquery_archive_service.collect_historical_events(
                BigQueryHistoricalRequest(
                    repository_name=canonical_repo,
                    start_date=request.history_start_date,
                    end_date=request.history_end_date,
                    as_of=request.history_as_of,
                ),
                bq_client=bq_client,
            )
            if bq_res.success:
                hist_timeline = bq_res.reconstructed_snapshot.timeline_summary if bq_res.reconstructed_snapshot else bq_res.timeline_summary
                hist_monthly = bq_res.reconstructed_snapshot.monthly_activity if bq_res.reconstructed_snapshot else bq_res.monthly_activity
                stages.append(
                    PipelineStageStatus(
                        stage="M2.2_historical_archive",
                        status="completed",
                        detail=f"Collected historical events via {bq_res.source}",
                    )
                )
            else:
                warnings.extend(bq_res.errors)
                stages.append(
                    PipelineStageStatus(
                        stage="M2.2_historical_archive",
                        status="unavailable",
                        detail=bq_res.message,
                    )
                )
        else:
            # Auto-reuse stored M2.2 snapshot if previously saved for this repo
            matched_m22 = [
                s for s in bigquery_archive_service.list_snapshots()
                if (s.get("repository_name") or "").strip().lower() in {canonical_repo, requested_repo}
            ]
            if matched_m22:
                loaded_m22 = bigquery_archive_service.load_snapshot(matched_m22[-1]["filename"])
                if loaded_m22:
                    if loaded_m22.get("timeline_summary"):
                        hist_timeline = HistoricalTimelineSummary(**loaded_m22["timeline_summary"])
                    hist_monthly = [MonthlyRepoActivityRecord(**m) for m in loaded_m22.get("monthly_activity", [])]
            stages.append(
                PipelineStageStatus(
                    stage="M2.2_historical_archive",
                    status="completed" if hist_timeline else "skipped",
                    detail="Reused stored GH Archive snapshot" if hist_timeline else "No inline JSONL or BigQuery date window supplied",
                )
            )

        # Stage 4: M2.3 External Data Enrichment
        enrichment: Optional[ExternalEnrichmentBundle] = None
        if request.include_external_enrichment:
            enrich_resp = await enrichment_service.enrich_repository(
                ExternalEnrichmentRequest(
                    url=canonical_repo,
                    package_hints=request.package_hints,
                    use_cache=request.use_cache,
                    save_snapshot=False,
                ),
                client=enrichment_client,
            )
            enrichment = enrich_resp.data
            stages.append(
                PipelineStageStatus(
                    stage="M2.3_external_enrichment",
                    status="completed" if enrichment.sources_succeeded else ("error" if enrichment.sources_errored else "unavailable"),
                    detail=f"Succeeded={enrichment.sources_succeeded}, Unavailable={enrichment.sources_unavailable}, N/A={enrichment.sources_not_applicable}",
                )
            )
        else:
            stages.append(PipelineStageStatus(stage="M2.3_external_enrichment", status="skipped"))

        # Stage 5: M2.6 Software Heritage Archival Verification (reusing Stage 2 GitHub observation!)
        swh_record: Optional[SWHOriginArchiveRecord] = None
        if request.include_software_heritage:
            swh_resp = await software_heritage_service.check_repository(
                SWHCheckRequest(
                    url=requested_repo,
                    verify_github=False,
                    github_repository_id=known_repo_id,
                    use_cache=request.use_cache,
                    save_history=request.save_snapshot,
                ),
                swh_client=swh_client,
                observed_github=(gh_status, known_repo_id, gh_canon, gh_err_msg),
            )
            swh_record = swh_resp.record
            warnings.extend(swh_record.warnings)
            stages.append(
                PipelineStageStatus(
                    stage="M2.6_software_heritage",
                    status="completed" if swh_record.swh_status != SoftwareHeritageStatus.UNVERIFIED_ERROR else "error",
                    detail=f"GitHub={swh_record.github_availability.value}, SWH={swh_record.swh_status.value}",
                )
            )
        else:
            stages.append(PipelineStageStatus(stage="M2.6_software_heritage", status="skipped"))

        # Stage 6 & 7: M2.4 Time-Based Snapshot Storage & M2.5 Data Quality Checks
        stored_path: Optional[str] = None
        duplicate_reused = False
        snapshot_obj: RepositorySnapshot

        if request.save_snapshot:
            try:
                snap_res = await snapshot_service.create_snapshot(
                    CreateSnapshotRequest(
                        url=requested_repo,
                        snapshot_timestamp=ts_utc,
                        collector_mode=mode,
                        mining_data=mining_data,
                        historical_timeline=hist_timeline,
                        historical_monthly_activity=hist_monthly,
                        external_enrichment=enrichment,
                        category_stats=cat_stats,
                        previous_full_name=request.previous_full_name,
                        previous_repository_id=request.previous_repository_id,
                        use_cache=request.use_cache,
                        notes=m21_notes,
                    )
                )
                snapshot_obj = snap_res.snapshot
                stored_path = snap_res.stored_path
                stages.append(
                    PipelineStageStatus(
                        stage="M2.4_snapshot_storage",
                        status="completed",
                        detail=f"Saved snapshot {snapshot_obj.snapshot_id}",
                    )
                )
            except DuplicateSnapshotError as dse:
                if not request.reuse_existing_snapshot_on_duplicate:
                    raise
                existing_snap = snapshot_service.get_snapshot_by_timestamp(canonical_repo, ts_utc)
                if existing_snap is None:
                    raise dse
                snapshot_obj = existing_snap
                duplicate_reused = True
                warnings.append(str(dse))
                stages.append(
                    PipelineStageStatus(
                        stage="M2.4_snapshot_storage",
                        status="completed",
                        detail=f"Prevented duplicate write; reused snapshot {existing_snap.snapshot_id}",
                    )
                )
        else:
            # In-memory non-persisted snapshot build for preview runs
            repo_meta = mining_data.repository if mining_data is not None else None
            sanitized_prs, sanitized_issues, sanitized_commits, hashed_contribs = (
                snapshot_service._pseudonymize_mining_payload(canonical_repo, mining_data)
            )
            from ..schemas.snapshot import HistoricalActivitySnapshotSummary, ContributorPseudonymizationInfo
            from ..schemas.enrichment import DataAvailabilityStatus
            hist_summary = HistoricalActivitySnapshotSummary(
                status=DataAvailabilityStatus.AVAILABLE if hist_timeline else DataAvailabilityStatus.UNAVAILABLE,
                timeline_summary=hist_timeline,
                monthly_activity=snapshot_service._pseudonymize_monthly_activity(canonical_repo, hist_monthly),
                events_count=hist_timeline.total_events if hist_timeline else None,
            )
            avail = snapshot_service._build_availability(repo_meta, mining_data, hist_summary, enrichment)
            archival_info = software_heritage_service.build_archival_quality_info(swh_record) if swh_record else None
            q_rep = quality_service.evaluate_snapshot_quality(
                repository_full_name=canonical_repo,
                requested_name=requested_repo,
                repo_meta=repo_meta,
                pull_requests_count=len(sanitized_prs) if mining_data is not None else None,
                issues_count=len(sanitized_issues) if mining_data is not None else None,
                commits_count=len(sanitized_commits) if mining_data is not None else None,
                contributors_count=len(hashed_contribs) if mining_data is not None else None,
                data_availability=avail,
                historical_activity=hist_summary,
                external_enrichment=enrichment,
                category_stats=cat_stats,
                known_aliases=[request.previous_full_name] if request.previous_full_name else [],
                previous_repository_id=request.previous_repository_id,
                collection_source=mode,
                snapshot_timestamp=ts_utc,
                extra_notes=m21_notes,
                archival_status=archival_info,
            )
            _, sec_ok = snapshot_service._resolve_hmac_key()
            snapshot_obj = RepositorySnapshot(
                snapshot_id=snapshot_service.build_snapshot_id(canonical_repo, snapshot_service._normalize_timestamp_utc(ts_utc)[0]),
                repository_full_name=canonical_repo,
                snapshot_timestamp=ts_utc,
                created_at=ts_utc,
                collection_source=mode,
                collection_status="complete" if len(avail.available_domains) == len(avail.domain_statuses) else ("partial" if avail.available_domains else "empty"),
                repository_metadata=repo_meta,
                pull_requests_summary=snapshot_service._compute_pr_summary(mining_data.pull_requests if mining_data else None),
                issues_summary=snapshot_service._compute_issue_summary(mining_data.issues if mining_data else None),
                commits_count=len(sanitized_commits) if mining_data is not None else None,
                pull_requests=sanitized_prs,
                issues=sanitized_issues,
                commits=sanitized_commits,
                contributors=hashed_contribs,
                pseudonymization=ContributorPseudonymizationInfo(secret_configured=sec_ok),
                historical_activity=hist_summary,
                external_enrichment=enrichment,
                data_availability=avail,
                quality_report=q_rep.model_dump(),
                notes=m21_notes,
            )
            stages.append(PipelineStageStatus(stage="M2.4_snapshot_storage", status="skipped", detail="save_snapshot=False"))

        quality_report = (
            snapshot_service.get_snapshot_quality(snapshot_obj.repository_full_name, snapshot_obj.snapshot_timestamp)
            if request.save_snapshot
            else DataQualityReport(**snapshot_obj.quality_report)
        )
        stages.append(
            PipelineStageStatus(
                stage="M2.5_data_quality",
                status="completed",
                detail=f"Overall quality: {quality_report.overall_status.value}",
            )
        )

        # Stage 8: Single-Repository Survivorship Context (M2.6)
        surv_rep = await software_heritage_service.analyze_survivorship_bias(
            SurvivorshipBiasRequest(
                cohort_name=f"single:{canonical_repo}",
                repositories=[
                    CohortRepositoryInput(
                        url=canonical_repo,
                        github_repository_id=known_repo_id,
                        github_availability=gh_status,
                        swh_status=swh_record.swh_status if swh_record else SoftwareHeritageStatus.NOT_CHECKED,
                        has_local_snapshot_evidence=stored_path is not None or duplicate_reused,
                        has_gharchive_evidence=hist_timeline is not None,
                    )
                ],
            )
        )
        single_surv_assessment = surv_rep.repositories[0] if surv_rep.repositories else None

        return M2PipelineResponse(
            success=True,
            message="Unified M2 repository intelligence pipeline completed.",
            requested_identifier=requested_repo,
            canonical_full_name=canonical_repo,
            github_repository_id=known_repo_id,
            snapshot_timestamp=snapshot_obj.snapshot_timestamp,
            stages_executed=stages,
            api_budget=api_budget,
            rate_limit=rate_info,
            category_stats=cat_stats,
            mining_data=mining_data,
            historical_timeline=hist_timeline,
            historical_monthly_activity=hist_monthly,
            external_enrichment=enrichment,
            software_heritage=swh_record,
            snapshot=snapshot_obj,
            stored_snapshot_path=stored_path,
            duplicate_snapshot_reused=duplicate_reused,
            quality_report=quality_report,
            survivorship_assessment=single_surv_assessment,
            warnings=list(dict.fromkeys(warnings)),
        )


pipeline_service = M2PipelineService()
