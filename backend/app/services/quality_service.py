"""
Data Quality Checks Service
Module: M2.5 – Data Quality Checks

Implements rule-based, explainable data-quality checks without arbitrary quality scores:
1. Missing & incomplete data detection (metadata, PRs, issues, commits, contributors, enrichment),
   strictly distinguishing genuine zero counts from missing/None values.
2. Repository rename/move detection anchored by GitHub numeric `repository_id` plus alias tracking.
3. Fork & parent repository detection with activity-isolation warnings.
4. Integration with M2.4 time-based snapshots without altering historical snapshot files.
"""

import datetime
import json
import logging
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from ..schemas.enrichment import DataAvailabilityStatus, ExternalEnrichmentBundle
from ..schemas.mining import CategoryCollectionStats, RepositoryMiningData
from ..schemas.quality import (
    DataQualityReport,
    DataQualityStatus,
    FieldObservationKind,
    ForkDetectionInfo,
    RenameDetectionInfo,
    ZeroVsMissingEntry,
)
from ..schemas.repository import RepositoryInfo
from ..schemas.snapshot import (
    HistoricalActivitySnapshotSummary,
    SnapshotDataAvailability,
)
from ..schemas.software_heritage import RepositoryArchivalQualityInfo
from .archive_service import format_utc_iso

logger = logging.getLogger("rip-quality")


class DataQualityService:
    """Service evaluating explainable M2.5 data-quality checks on mining outputs and snapshots."""

    def detect_fork(self, repo_meta: Optional[RepositoryInfo]) -> Tuple[ForkDetectionInfo, Optional[str]]:
        """Identify whether a repository is a fork, capture parent metadata, and warn against activity mixing."""
        if repo_meta is None:
            return (
                ForkDetectionInfo(
                    is_fork=None,
                    fork_classification="unknown",
                    fork_isolation_warning="Repository metadata unavailable; fork status could not be verified.",
                ),
                "Fork status unknown because repository metadata is missing.",
            )

        if repo_meta.is_fork is True:
            parent_label = repo_meta.parent_full_name or "unknown parent repository"
            warn_msg = (
                f"Repository '{repo_meta.full_name}' is a fork of '{parent_label}'. "
                "Keep fork commits/PRs isolated and avoid combining fork activity with parent repository history."
            )
            return (
                ForkDetectionInfo(
                    is_fork=True,
                    fork_classification="fork",
                    parent_full_name=repo_meta.parent_full_name,
                    parent_id=repo_meta.parent_id,
                    source_full_name=repo_meta.source_full_name,
                    fork_isolation_warning=warn_msg,
                ),
                warn_msg,
            )

        if repo_meta.is_fork is False:
            return (
                ForkDetectionInfo(
                    is_fork=False,
                    fork_classification="original",
                    parent_full_name=None,
                    parent_id=None,
                    source_full_name=None,
                    fork_isolation_warning=None,
                ),
                None,
            )

        return (
            ForkDetectionInfo(
                is_fork=None,
                fork_classification="unknown",
                fork_isolation_warning="GitHub 'fork' flag was not supplied in repository metadata.",
            ),
            None,
        )

    def detect_rename_or_move(
        self,
        *,
        requested_name: Optional[str],
        repo_meta: Optional[RepositoryInfo],
        known_aliases: Optional[List[str]] = None,
        previous_repository_id: Optional[int] = None,
    ) -> Tuple[RenameDetectionInfo, Optional[str]]:
        """
        Detect repository renames or owner transfers using immutable GitHub `repository_id`
        and canonical vs requested `full_name` comparisons.
        """
        canonical = (
            repo_meta.full_name.strip().lower()
            if (repo_meta and repo_meta.full_name)
            else (requested_name or "unknown/repository").strip().lower()
        )
        req_clean = requested_name.strip().lower() if requested_name else None
        repo_id = repo_meta.repository_id if repo_meta else previous_repository_id

        prev_names = sorted(
            {
                a.strip().lower()
                for a in (known_aliases or [])
                if a and a.strip().lower() != canonical
            }
        )

        # Case 1: Requested identifier differs from canonical GitHub full_name (API redirect rename/move)
        if req_clean and req_clean != canonical:
            if req_clean not in prev_names:
                prev_names = sorted(set(prev_names) | {req_clean})

        # Check ID mismatch warning if caller passed a conflicting previous_repository_id
        id_conflict = (
            previous_repository_id is not None
            and repo_meta is not None
            and repo_meta.repository_id is not None
            and previous_repository_id != repo_meta.repository_id
        )

        renamed = len(prev_names) > 0 and not id_conflict
        identity_src = "github_numeric_id" if repo_id is not None else "full_name_only"

        note: Optional[str] = None
        warning: Optional[str] = None
        if id_conflict:
            note = (
                f"Numeric repository_id mismatch: expected {previous_repository_id}, "
                f"observed {repo_meta.repository_id}; target is a different GitHub repository rather than a rename."
            )
            warning = note
        elif renamed:
            note = (
                f"Repository rename/move detected: '{canonical}' shares historical identity with "
                f"{prev_names} (identity_source={identity_src}, repository_id={repo_id})."
            )
            warning = note

        return (
            RenameDetectionInfo(
                renamed_or_moved=renamed,
                repository_id=repo_id,
                canonical_full_name=canonical,
                requested_name=req_clean,
                known_previous_names=prev_names,
                identity_source=identity_src,
                notes=note,
            ),
            warning,
        )

    def check_fork_parent_overlap(self, repos: List[RepositoryInfo]) -> List[str]:
        """
        Detect whether a batch of repositories contains both a fork and its upstream parent,
        returning explicit isolation warnings to prevent double-counting shared git history.
        """
        by_name = {r.full_name.strip().lower(): r for r in repos if r.full_name}
        by_id = {r.repository_id: r for r in repos if r.repository_id is not None}
        warnings: List[str] = []

        for r in repos:
            if r.is_fork is True:
                p_name = (r.parent_full_name or "").strip().lower()
                matched_parent = None
                if r.parent_id is not None and r.parent_id in by_id:
                    matched_parent = by_id[r.parent_id].full_name
                elif p_name and p_name in by_name:
                    matched_parent = by_name[p_name].full_name
                if matched_parent:
                    warnings.append(
                        f"Fork/parent overlap detected: '{r.full_name}' is a fork of '{matched_parent}' in the same cohort; "
                        "exclude or analyze fork separately to avoid combining parent history."
                    )
        return warnings

    def evaluate_snapshot_quality(
        self,
        *,
        repository_full_name: str,
        requested_name: Optional[str] = None,
        repo_meta: Optional[RepositoryInfo],
        pull_requests_count: Optional[int],
        issues_count: Optional[int],
        commits_count: Optional[int],
        contributors_count: Optional[int],
        data_availability: SnapshotDataAvailability,
        historical_activity: Optional[HistoricalActivitySnapshotSummary] = None,
        external_enrichment: Optional[ExternalEnrichmentBundle] = None,
        category_stats: Optional[Dict[str, CategoryCollectionStats]] = None,
        known_aliases: Optional[List[str]] = None,
        previous_repository_id: Optional[int] = None,
        collection_source: str = "provided",
        snapshot_id: Optional[str] = None,
        snapshot_timestamp: Optional[str] = None,
        extra_notes: Optional[List[str]] = None,
        archival_status: Optional[RepositoryArchivalQualityInfo] = None,
    ) -> DataQualityReport:
        """
        Build an explainable M2.5 DataQualityReport from snapshot/mining observations.
        Strictly distinguishes genuine zero values from None/unavailable domains.
        """
        missing_fields: List[str] = []
        warnings: List[str] = []
        zero_vs_missing: List[ZeroVsMissingEntry] = []

        # 1. Inspect metadata
        if repo_meta is None:
            missing_fields.append("repository_metadata")
            zero_vs_missing.append(
                ZeroVsMissingEntry(
                    field_name="repository_metadata",
                    classification=FieldObservationKind.UNAVAILABLE,
                    observed_count=None,
                    explanation="Repository metadata was not collected (None).",
                )
            )
            warnings.append("Missing repository metadata; repository identity, archive, and fork status unverified.")
        else:
            for meta_attr, val in (
                ("repository_metadata.stars", repo_meta.stars),
                ("repository_metadata.forks", repo_meta.forks),
                ("repository_metadata.open_issues_count", repo_meta.open_issues_count),
            ):
                if val == 0:
                    zero_vs_missing.append(
                        ZeroVsMissingEntry(
                            field_name=meta_attr,
                            classification=FieldObservationKind.GENUINE_ZERO,
                            observed_count=0,
                            explanation=f"GitHub metadata explicitly reports 0 for {meta_attr}.",
                        )
                    )
            if repo_meta.is_archived:
                warnings.append("Repository is marked archived on GitHub (read-only historical state).")

        # 2. Inspect core activity domains: None vs partial/truncated vs genuine 0 vs present
        cat_stats = category_stats or {}
        core_domains = [
            ("pull_requests", pull_requests_count),
            ("issues", issues_count),
            ("commits", commits_count),
            ("contributors", contributors_count),
        ]
        core_incomplete = False
        for dom_name, obs_cnt in core_domains:
            st = cat_stats.get(dom_name)
            if st is not None and st.status in ("error", "skipped"):
                core_incomplete = True
                missing_fields.append(dom_name)
                zero_vs_missing.append(
                    ZeroVsMissingEntry(
                        field_name=dom_name,
                        classification=FieldObservationKind.ERROR,
                        observed_count=obs_cnt,
                        explanation=f"{dom_name} collection failed or was skipped ({st.error_message or st.status}).",
                    )
                )
                warnings.append(f"{dom_name} collection {st.status}: {st.error_message or 'incomplete dataset'}.")
            elif obs_cnt is None:
                core_incomplete = True
                missing_fields.append(dom_name)
                zero_vs_missing.append(
                    ZeroVsMissingEntry(
                        field_name=dom_name,
                        classification=FieldObservationKind.UNAVAILABLE,
                        observed_count=None,
                        explanation=f"{dom_name} were not collected or unavailable (preserved as None).",
                    )
                )
                warnings.append(f"Missing {dom_name} collection data (count is None, not coerced to 0).")
            elif st is not None and (st.has_more or st.status == "partial"):
                core_incomplete = True
                zero_vs_missing.append(
                    ZeroVsMissingEntry(
                        field_name=dom_name,
                        classification=FieldObservationKind.INCOMPLETE_PARTIAL,
                        observed_count=obs_cnt,
                        explanation=f"{dom_name} collection is truncated (pages_fetched={st.pages_fetched}, has_more={st.has_more}).",
                    )
                )
                warnings.append(f"Incomplete {dom_name} collection: pagination truncated before end (has_more=True).")
            elif obs_cnt == 0:
                zero_vs_missing.append(
                    ZeroVsMissingEntry(
                        field_name=dom_name,
                        classification=FieldObservationKind.GENUINE_ZERO,
                        observed_count=0,
                        explanation=f"{dom_name} collection succeeded cleanly with genuinely 0 records.",
                    )
                )
                warnings.append(f"Genuine zero activity observed for {dom_name} (0 records); ratio metrics remain N/A.")
            else:
                zero_vs_missing.append(
                    ZeroVsMissingEntry(
                        field_name=dom_name,
                        classification=FieldObservationKind.PRESENT,
                        observed_count=obs_cnt,
                        explanation=f"{obs_cnt} {dom_name} record(s) collected.",
                    )
                )

        # 3. Historical activity inspection
        if historical_activity is None or historical_activity.status != DataAvailabilityStatus.AVAILABLE:
            missing_fields.append("historical_activity")
            zero_vs_missing.append(
                ZeroVsMissingEntry(
                    field_name="historical_activity",
                    classification=FieldObservationKind.UNAVAILABLE,
                    observed_count=None,
                    explanation="GH Archive / BigQuery longitudinal event summary not attached.",
                )
            )
        else:
            zero_vs_missing.append(
                ZeroVsMissingEntry(
                    field_name="historical_activity",
                    classification=(
                        FieldObservationKind.GENUINE_ZERO
                        if (historical_activity.events_count == 0)
                        else FieldObservationKind.PRESENT
                    ),
                    observed_count=historical_activity.events_count,
                    explanation=f"Historical activity attached ({historical_activity.events_count} events).",
                )
            )

        # 4. External enrichment inspection (M2.3)
        enrichment_errored = False
        if external_enrichment is None:
            missing_fields.append("external_enrichment")
            zero_vs_missing.append(
                ZeroVsMissingEntry(
                    field_name="external_enrichment",
                    classification=FieldObservationKind.UNAVAILABLE,
                    observed_count=None,
                    explanation="M2.3 external enrichment (Scorecard, deps.dev, ecosyste.ms) was not collected.",
                )
            )
        else:
            if external_enrichment.sources_errored:
                enrichment_errored = True
                warnings.append(
                    f"External enrichment errors in sources: {', '.join(external_enrichment.sources_errored)}."
                )
            if external_enrichment.scorecard is None or external_enrichment.scorecard.status != DataAvailabilityStatus.AVAILABLE:
                missing_fields.append("external_enrichment.scorecard")
            if external_enrichment.deps_dev is None or external_enrichment.deps_dev.status != DataAvailabilityStatus.AVAILABLE:
                missing_fields.append("external_enrichment.deps_dev")
            if external_enrichment.ecosystems is None or external_enrichment.ecosystems.status != DataAvailabilityStatus.AVAILABLE:
                missing_fields.append("external_enrichment.ecosystems")

            zero_vs_missing.append(
                ZeroVsMissingEntry(
                    field_name="external_enrichment",
                    classification=(
                        FieldObservationKind.ERROR
                        if enrichment_errored and not external_enrichment.sources_succeeded
                        else (
                            FieldObservationKind.PRESENT
                            if external_enrichment.sources_succeeded
                            else FieldObservationKind.NOT_APPLICABLE
                        )
                    ),
                    observed_count=len(external_enrichment.sources_succeeded),
                    explanation=(
                        f"Enrichment sources succeeded: {external_enrichment.sources_succeeded or 'none'}; "
                        f"unavailable: {external_enrichment.sources_unavailable}; "
                        f"not_applicable: {external_enrichment.sources_not_applicable}."
                    ),
                )
            )

        # 5. Fork & Rename checks
        fork_info, fork_warn = self.detect_fork(repo_meta)
        if fork_warn:
            warnings.append(fork_warn)

        rename_info, rename_warn = self.detect_rename_or_move(
            requested_name=requested_name or repository_full_name,
            repo_meta=repo_meta,
            known_aliases=known_aliases,
            previous_repository_id=previous_repository_id,
        )
        if rename_warn:
            warnings.append(rename_warn)

        for note in (extra_notes or []):
            low = note.lower()
            if "partial" in low or "truncat" in low or "error" in low or "rate limit" in low:
                warnings.append(note)
                if "partial" in low or "truncat" in low:
                    core_incomplete = True

        if archival_status is not None:
            for arch_warn in archival_status.warnings:
                if arch_warn and arch_warn not in warnings:
                    warnings.append(arch_warn)

        # 6. Transparent rule-based status classification
        if repo_meta is None or len(data_availability.available_domains) == 0:
            status = DataQualityStatus.INSUFFICIENT
            rule_exp = (
                "INSUFFICIENT: Repository metadata is missing or zero data domains are available."
            )
        elif core_incomplete or enrichment_errored:
            status = DataQualityStatus.INCOMPLETE
            rule_exp = (
                "INCOMPLETE: One or more core collection domains (PRs, issues, commits, contributors) "
                "are missing, truncated (has_more=True), or errored during collection."
            )
        elif warnings or len(missing_fields) > 0:
            status = DataQualityStatus.WARNING
            rule_exp = (
                "WARNING: All core GitHub collection domains are present without truncation, "
                "but optional domains (historical/enrichment), zero-activity caveats, fork isolation, "
                "or repository rename notices apply."
            )
        else:
            status = DataQualityStatus.PASS
            rule_exp = (
                "PASS: Repository metadata, core activity domains, historical activity, and external "
                "enrichment are present without truncation, fork, or rename caveats."
            )

        return DataQualityReport(
            repository_full_name=rename_info.canonical_full_name,
            snapshot_id=snapshot_id,
            snapshot_timestamp=snapshot_timestamp,
            collection_source=collection_source,
            evaluated_at=format_utc_iso(datetime.datetime.now(datetime.timezone.utc)),
            overall_status=status,
            status_rule_explanation=rule_exp,
            missing_fields=missing_fields,
            incomplete_collection_warnings=warnings,
            zero_vs_missing=zero_vs_missing,
            rename_info=rename_info,
            fork_info=fork_info,
            data_availability=data_availability,
            archival_status=archival_status,
        )


quality_service = DataQualityService()
