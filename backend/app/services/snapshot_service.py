"""
Time-Based Snapshot Storage Service
Module: M2.4 – Time-Based Snapshot Storage

Reuses M2.1 REST/GraphQL collectors, M2.2 GH Archive normalization/monthly aggregation,
and M2.3 external enrichment models to persist reproducible longitudinal snapshots
keyed uniquely by `(repository_full_name, snapshot_timestamp)` in UTC.

Implements:
- Deterministic JSON filesystem storage under `SNAPSHOT_STORAGE_DIR`
- Privacy-conscious keyed HMAC-SHA256 contributor pseudonymisation (zero raw PII stored)
- Strict missing/unavailable preservation (`None` instead of 0)
- Duplicate snapshot prevention (`DuplicateSnapshotError`)
- Listing, timestamp retrieval, snapshot comparison, and offline replay
"""

import datetime
import hashlib
import hmac
import json
import logging
import secrets
import statistics
from pathlib import Path
from typing import Any, Dict, List, Optional, Set, Tuple

from ..config import settings
from ..schemas.archive import (
    GHArchiveIngestionRequest,
    HistoricalTimelineSummary,
    MonthlyRepoActivityRecord,
)
from ..schemas.enrichment import (
    DataAvailabilityStatus,
    ExternalEnrichmentBundle,
    ExternalEnrichmentRequest,
)
from ..schemas.graphql_mining import GraphQLMiningRequest
from ..schemas.mining import (
    CategoryCollectionStats,
    CommitRecord,
    ContributorRecord,
    IssueRecord,
    PullRequestRecord,
    RepositoryMiningData,
    RepositoryMiningRequest,
)
from ..schemas.quality import DataQualityReport
from ..schemas.repository import RepositoryInfo
from ..schemas.software_heritage import (
    ArchivalCrossClassification,
    GitHubAvailabilityStatus,
    RepositoryArchivalQualityInfo,
    SoftwareHeritageStatus,
)
from ..schemas.snapshot import (
    ContributorPseudonymizationInfo,
    CreateSnapshotRequest,
    CreateSnapshotResponse,
    HashedContributorRecord,
    HistoricalActivitySnapshotSummary,
    IssueMetricsSummary,
    PullRequestMetricsSummary,
    RepositorySnapshot,
    SnapshotComparisonResult,
    SnapshotDataAvailability,
    SnapshotIndexItem,
    SnapshotListResponse,
    SnapshotReplayResponse,
)
from ..utils.validators import parse_github_repo
from .archive_service import archive_service, format_utc_iso, parse_iso_datetime
from .enrichment_service import enrichment_service
from .graphql_service import graphql_service
from .indicator_service import indicator_service
from .mining_service import mining_service
from .quality_service import quality_service

logger = logging.getLogger("rip-snapshots")


class DuplicateSnapshotError(Exception):
    """Raised when attempting to store a duplicate snapshot for `(repository, snapshot_timestamp)`."""

    def __init__(self, repository: str, timestamp: str):
        self.repository = repository
        self.timestamp = timestamp
        super().__init__(
            f"Snapshot already exists for repository '{repository}' at UTC timestamp '{timestamp}'."
        )


def _safe_repo_slug(canonical_repo: str) -> str:
    slug = canonical_repo.strip().lower().replace("/", "__")
    return "".join(c if (c.isalnum() or c in ("-", "_", ".")) else "_" for c in slug)


class SnapshotStorageService:
    """Service for creating, storing, querying, comparing, and replaying time-based snapshots."""

    def __init__(self, storage_dir: Optional[str] = None):
        self.storage_dir = storage_dir or settings.SNAPSHOT_STORAGE_DIR
        self._ephemeral_secret: Optional[bytes] = None

    def _get_storage_root(self) -> Path:
        root = Path(self.storage_dir).resolve()
        root.mkdir(parents=True, exist_ok=True)
        return root

    def _get_repo_dir(self, canonical_repo: str) -> Path:
        root = self._get_storage_root()
        repo_dir = (root / _safe_repo_slug(canonical_repo)).resolve()
        if repo_dir.parent != root:
            raise ValueError("Invalid repository storage directory.")
        repo_dir.mkdir(parents=True, exist_ok=True)
        return repo_dir

    def _resolve_hmac_key(self) -> Tuple[bytes, bool]:
        """
        Return `(key_bytes, secret_configured)` for contributor HMAC pseudonymisation.
        Never exposes the key value. Falls back to an ephemeral process-scoped random key
        only when `CONTRIBUTOR_HMAC_SECRET` is unset.
        """
        configured = (settings.CONTRIBUTOR_HMAC_SECRET or "").strip()
        if configured:
            return configured.encode("utf-8"), True
        if self._ephemeral_secret is None:
            self._ephemeral_secret = secrets.token_bytes(32)
        return self._ephemeral_secret, False

    def pseudonymize_identifier(
        self,
        raw_identifier: Optional[str],
        *,
        scope_repo: Optional[str] = None,
    ) -> Optional[str]:
        """
        Deterministically pseudonymize a contributor identifier using HMAC-SHA256.
        Returns None for empty/unknown identifiers and never retains raw text in the output.
        """
        if not raw_identifier:
            return None
        normalized = str(raw_identifier).strip().lower()
        if not normalized or normalized == "unknown":
            return None

        key_bytes, _ = self._resolve_hmac_key()
        scope_mode = (settings.CONTRIBUTOR_HMAC_SCOPE or "global").strip().lower()
        scope_prefix = scope_repo.strip().lower() if (scope_mode == "repository" and scope_repo) else "global"
        msg = f"{scope_prefix}:{normalized}".encode("utf-8")
        digest = hmac.new(key_bytes, msg, hashlib.sha256).hexdigest()
        return f"c_{digest[:24]}"

    def _normalize_timestamp_utc(self, raw_ts: Optional[str]) -> Tuple[datetime.datetime, str]:
        if raw_ts is None:
            now_dt = datetime.datetime.now(datetime.timezone.utc).replace(microsecond=0)
            return now_dt, format_utc_iso(now_dt)
        parsed = parse_iso_datetime(raw_ts)
        if not parsed:
            raise ValueError(f"Invalid snapshot_timestamp '{raw_ts}'. Expected ISO-8601 timestamp.")
        return parsed, format_utc_iso(parsed)

    def build_snapshot_id(self, canonical_repo: str, dt: datetime.datetime) -> str:
        utc_dt = dt.astimezone(datetime.timezone.utc)
        ts_part = utc_dt.strftime("%Y%m%dT%H%M%SZ")
        if utc_dt.microsecond:
            ts_part = f"{utc_dt.strftime('%Y%m%dT%H%M%S')}_{utc_dt.microsecond:06d}Z"
        return f"{_safe_repo_slug(canonical_repo)}__{ts_part}"

    def _snapshot_path(self, canonical_repo: str, snapshot_id: str) -> Path:
        repo_dir = self._get_repo_dir(canonical_repo)
        target = (repo_dir / f"{snapshot_id}.json").resolve()
        if target.parent != repo_dir:
            raise ValueError("Invalid snapshot path.")
        return target

    def _compute_pr_summary(
        self, prs: Optional[List[PullRequestRecord]]
    ) -> PullRequestMetricsSummary:
        if prs is None:
            return PullRequestMetricsSummary(status=DataAvailabilityStatus.UNAVAILABLE)

        total = len(prs)
        if total == 0:
            return PullRequestMetricsSummary(
                status=DataAvailabilityStatus.AVAILABLE,
                total_prs=0,
                open_prs=0,
                closed_prs=0,
                merged_prs=0,
                acceptance_rate=None,
                avg_resolution_days=None,
                median_resolution_days=None,
            )

        open_cnt = 0
        merged_cnt = 0
        closed_unmerged_cnt = 0
        durations: List[float] = []

        for pr in prs:
            state_l = (pr.state or "").lower()
            is_merged = bool(pr.is_merged or pr.merged_at is not None)
            if is_merged:
                merged_cnt += 1
            elif state_l == "open":
                open_cnt += 1
            else:
                closed_unmerged_cnt += 1

            end_str = pr.merged_at if is_merged else pr.closed_at
            created_dt = parse_iso_datetime(pr.created_at)
            end_dt = parse_iso_datetime(end_str)
            if created_dt and end_dt and end_dt >= created_dt:
                durations.append((end_dt - created_dt).total_seconds() / 86400.0)

        decided = merged_cnt + closed_unmerged_cnt
        acceptance_rate = round(merged_cnt / decided, 4) if decided > 0 else None
        avg_days = round(sum(durations) / len(durations), 4) if durations else None
        med_days = round(statistics.median(durations), 4) if durations else None

        return PullRequestMetricsSummary(
            status=DataAvailabilityStatus.AVAILABLE,
            total_prs=total,
            open_prs=open_cnt,
            closed_prs=closed_unmerged_cnt + merged_cnt,
            merged_prs=merged_cnt,
            acceptance_rate=acceptance_rate,
            avg_resolution_days=avg_days,
            median_resolution_days=med_days,
        )

    def _compute_issue_summary(
        self, issues: Optional[List[IssueRecord]]
    ) -> IssueMetricsSummary:
        if issues is None:
            return IssueMetricsSummary(status=DataAvailabilityStatus.UNAVAILABLE)

        total = len(issues)
        if total == 0:
            return IssueMetricsSummary(
                status=DataAvailabilityStatus.AVAILABLE,
                total_issues=0,
                open_issues=0,
                closed_issues=0,
                resolution_rate=None,
            )

        open_cnt = sum(1 for i in issues if (i.state or "").lower() == "open")
        closed_cnt = total - open_cnt
        res_rate = round(closed_cnt / total, 4) if total > 0 else None
        return IssueMetricsSummary(
            status=DataAvailabilityStatus.AVAILABLE,
            total_issues=total,
            open_issues=open_cnt,
            closed_issues=closed_cnt,
            resolution_rate=res_rate,
        )

    def _pseudonymize_mining_payload(
        self,
        canonical_repo: str,
        mining_data: Optional[RepositoryMiningData],
    ) -> Tuple[
        List[PullRequestRecord],
        List[IssueRecord],
        List[CommitRecord],
        List[HashedContributorRecord],
    ]:
        """Sanitize PRs, issues, commits, and contributors so no raw personal identifiers remain."""
        if mining_data is None:
            return [], [], [], []

        contrib_agg: Dict[str, Dict[str, Any]] = {}

        def _register_actor(pseudonym: Optional[str], role: str, count_inc: int = 0, user_type: str = "User"):
            if not pseudonym:
                return
            entry = contrib_agg.setdefault(
                pseudonym,
                {"contributions_count": 0, "roles": set(), "user_type": user_type},
            )
            entry["contributions_count"] += count_inc
            entry["roles"].add(role)
            if user_type and entry["user_type"] == "User":
                entry["user_type"] = user_type

        sanitized_prs: List[PullRequestRecord] = []
        for pr in mining_data.pull_requests or []:
            pseudo = self.pseudonymize_identifier(pr.author_login, scope_repo=canonical_repo)
            _register_actor(pseudo, "pr_author", count_inc=0)
            sanitized_prs.append(pr.model_copy(update={"author_login": pseudo}))

        sanitized_issues: List[IssueRecord] = []
        for issue in mining_data.issues or []:
            pseudo = self.pseudonymize_identifier(issue.author_login, scope_repo=canonical_repo)
            _register_actor(pseudo, "issue_author", count_inc=0)
            sanitized_issues.append(issue.model_copy(update={"author_login": pseudo}))

        sanitized_commits: List[CommitRecord] = []
        for commit in mining_data.commits or []:
            raw_id = commit.author_login or commit.author_email or commit.author_name
            pseudo = self.pseudonymize_identifier(raw_id, scope_repo=canonical_repo)
            _register_actor(pseudo, "committer", count_inc=0)
            sanitized_commits.append(
                commit.model_copy(
                    update={
                        "author_login": pseudo,
                        "author_name": None,
                        "author_email": None,
                    }
                )
            )

        for contrib in mining_data.contributors or []:
            pseudo = self.pseudonymize_identifier(contrib.login, scope_repo=canonical_repo)
            _register_actor(
                pseudo,
                "contributor",
                count_inc=int(contrib.contributions_count or 0),
                user_type=contrib.user_type or "User",
            )

        hashed_contributors = [
            HashedContributorRecord(
                contributor_id=cid,
                contributions_count=info["contributions_count"],
                roles=sorted(info["roles"]),
                user_type=info["user_type"],
            )
            for cid, info in sorted(contrib_agg.items(), key=lambda kv: (-kv[1]["contributions_count"], kv[0]))
        ]
        return sanitized_prs, sanitized_issues, sanitized_commits, hashed_contributors

    def _pseudonymize_monthly_activity(
        self,
        canonical_repo: str,
        monthly_records: List[MonthlyRepoActivityRecord],
    ) -> List[MonthlyRepoActivityRecord]:
        sanitized: List[MonthlyRepoActivityRecord] = []
        for rec in monthly_records:
            hashed_actors = sorted(
                {
                    p
                    for actor in (rec.actors or [])
                    if (p := self.pseudonymize_identifier(actor, scope_repo=canonical_repo)) is not None
                }
            )
            sanitized.append(
                rec.model_copy(
                    update={
                        "actors": hashed_actors,
                        "unique_actors_count": len(hashed_actors) if hashed_actors else rec.unique_actors_count,
                    }
                )
            )
        return sanitized

    def _build_availability(
        self,
        repo_meta: Optional[RepositoryInfo],
        mining_data: Optional[RepositoryMiningData],
        hist_summary: HistoricalActivitySnapshotSummary,
        enrichment: Optional[ExternalEnrichmentBundle],
        category_stats: Optional[Dict[str, CategoryCollectionStats]] = None,
    ) -> SnapshotDataAvailability:
        cat_stats = category_stats or {}

        def _domain_status(dom: str, list_val: Optional[Any]) -> DataAvailabilityStatus:
            st = cat_stats.get(dom)
            if st is not None and st.status in ("error", "skipped"):
                return DataAvailabilityStatus.UNAVAILABLE
            if mining_data is not None and list_val is not None:
                return DataAvailabilityStatus.AVAILABLE
            return DataAvailabilityStatus.UNAVAILABLE

        domain_statuses = {
            "repository_metadata": DataAvailabilityStatus.AVAILABLE if repo_meta is not None else DataAvailabilityStatus.UNAVAILABLE,
            "pull_requests": _domain_status("pull_requests", mining_data.pull_requests if mining_data is not None else None),
            "issues": _domain_status("issues", mining_data.issues if mining_data is not None else None),
            "commits": _domain_status("commits", mining_data.commits if mining_data is not None else None),
            "contributors": _domain_status("contributors", mining_data.contributors if mining_data is not None else None),
            "historical_activity": hist_summary.status,
            "external_enrichment": (
                DataAvailabilityStatus.AVAILABLE
                if (enrichment is not None and len(enrichment.sources_succeeded) > 0)
                else (
                    DataAvailabilityStatus.NOT_APPLICABLE
                    if enrichment is not None
                    else DataAvailabilityStatus.UNAVAILABLE
                )
            ),
        }
        available = [k for k, st in domain_statuses.items() if st == DataAvailabilityStatus.AVAILABLE]
        missing = [k for k, st in domain_statuses.items() if st != DataAvailabilityStatus.AVAILABLE]
        coverage = round(len(available) / len(domain_statuses), 4)
        return SnapshotDataAvailability(
            domain_statuses=domain_statuses,
            available_domains=available,
            missing_domains=missing,
            coverage_ratio=coverage,
        )

    # ------------------------------------------------------------------
    # M2.5 Repository Identity & Rename Tracking (`_identity_index.json`)
    # ------------------------------------------------------------------

    def _identity_index_path(self) -> Path:
        root = self._get_storage_root()
        return (root / "_identity_index.json").resolve()

    def _load_identity_index(self) -> Dict[str, Any]:
        path = self._identity_index_path()
        if not path.is_file():
            return {"by_id": {}, "alias_to_id": {}, "manual_aliases": {}}
        try:
            with open(path, "r", encoding="utf-8") as fh:
                data = json.load(fh)
            if isinstance(data, dict):
                data.setdefault("by_id", {})
                data.setdefault("alias_to_id", {})
                data.setdefault("manual_aliases", {})
                return data
        except Exception as exc:
            logger.warning("Failed to read identity index: %s", str(exc))
        return {"by_id": {}, "alias_to_id": {}, "manual_aliases": {}}

    def _save_identity_index(self, index: Dict[str, Any]) -> None:
        path = self._identity_index_path()
        with open(path, "w", encoding="utf-8") as fh:
            json.dump(index, fh, indent=2, sort_keys=True)

    def _resolve_identity_aliases(
        self,
        repository_name: str,
        repository_id: Optional[int] = None,
    ) -> Tuple[Optional[int], List[str]]:
        """
        Return `(known_repo_id, all_known_names_ordered)` for a repository across renames/moves.
        """
        canon = repository_name.strip().lower()
        index = self._load_identity_index()
        by_id = index.get("by_id", {})
        alias_to_id = index.get("alias_to_id", {})
        manual_aliases = index.get("manual_aliases", {})

        resolved_id = repository_id if repository_id is not None else alias_to_id.get(canon)
        names = [canon]

        if resolved_id is not None and str(resolved_id) in by_id:
            entry = by_id[str(resolved_id)]
            for a in entry.get("aliases", []):
                al = str(a).strip().lower()
                if al and al not in names:
                    names.append(al)

        for linked in manual_aliases.get(canon, []):
            ll = str(linked).strip().lower()
            if ll and ll not in names:
                names.append(ll)

        return (int(resolved_id) if resolved_id is not None else None), names

    def _register_repository_identity(
        self,
        *,
        canonical_repo: str,
        requested_repo: Optional[str],
        repository_id: Optional[int],
        previous_full_name: Optional[str],
    ) -> List[str]:
        """Update `_identity_index.json` cleanly and return prior known aliases."""
        index = self._load_identity_index()
        by_id = index.setdefault("by_id", {})
        alias_to_id = index.setdefault("alias_to_id", {})
        manual_aliases = index.setdefault("manual_aliases", {})

        aliases_set = {canonical_repo}
        if requested_repo and requested_repo.strip():
            aliases_set.add(requested_repo.strip().lower())
        if previous_full_name and previous_full_name.strip():
            aliases_set.add(previous_full_name.strip().lower())

        # Absorb aliases previously registered under any matching name
        eff_id = repository_id
        if eff_id is None:
            for a in list(aliases_set):
                if a in alias_to_id:
                    eff_id = int(alias_to_id[a])
                    break

        if eff_id is not None:
            id_key = str(eff_id)
            existing_entry = by_id.get(id_key, {})
            for old_a in existing_entry.get("aliases", []):
                aliases_set.add(str(old_a).strip().lower())
            sorted_aliases = sorted(aliases_set)
            by_id[id_key] = {
                "repository_id": eff_id,
                "canonical_full_name": canonical_repo,
                "aliases": sorted_aliases,
            }
            for a in sorted_aliases:
                alias_to_id[a] = eff_id
        else:
            sorted_aliases = sorted(aliases_set)
            if len(sorted_aliases) > 1:
                for a in sorted_aliases:
                    merged = set(manual_aliases.get(a, [])) | set(sorted_aliases)
                    manual_aliases[a] = sorted(merged)

        self._save_identity_index(index)
        return sorted(a for a in sorted_aliases if a != canonical_repo)

    def get_repository_identity_info(self, repository_name: str) -> Dict[str, Any]:
        """Return stored numeric repository ID and historical aliases for rename/move inspection."""
        owner, repo = parse_github_repo(repository_name)
        canon = f"{owner}/{repo}".lower()
        repo_id, aliases = self._resolve_identity_aliases(canon)
        index = self._load_identity_index()
        canonical_stored = canon
        if repo_id is not None and str(repo_id) in index.get("by_id", {}):
            canonical_stored = index["by_id"][str(repo_id)].get("canonical_full_name", canon)
        return {
            "repository_full_name": canon,
            "canonical_full_name": canonical_stored,
            "repository_id": repo_id,
            "known_aliases": [a for a in aliases if a != canonical_stored],
            "renamed_or_moved": len([a for a in aliases if a != canonical_stored]) > 0,
        }

    async def create_snapshot(
        self,
        request: CreateSnapshotRequest,
    ) -> CreateSnapshotResponse:
        """
        Build and persist a longitudinal snapshot keyed uniquely by `(repository_full_name, snapshot_timestamp)`.
        Reuses existing M2.1 collectors, M2.2 archive ingestion, M2.3 enrichment, and M2.5 quality checks.
        """
        owner, repo = parse_github_repo(request.url)
        requested_repo = f"{owner}/{repo}".lower()

        ts_dt, ts_utc = self._normalize_timestamp_utc(request.snapshot_timestamp)

        notes = list(request.notes)
        mining_data = request.mining_data
        mode = (request.collector_mode or "provided").strip().lower()
        cat_stats: Dict[str, CategoryCollectionStats] = dict(request.category_stats or {})

        if mining_data is None:
            if mode in ("rest", "combined"):
                mining_resp = await mining_service.mine_repository(
                    RepositoryMiningRequest(url=requested_repo, use_cache=request.use_cache)
                )
                mining_data = mining_resp.data
                cat_stats.update(mining_resp.metadata.categories or {})
                notes.append(f"REST mining status: {mining_resp.metadata.status}")
                for w in (mining_resp.metadata.warnings or []):
                    notes.append(w)
            elif mode == "graphql":
                gql_resp = await graphql_service.mine_repository(
                    GraphQLMiningRequest(url=requested_repo, use_cache=request.use_cache)
                )
                mining_data = gql_resp.data
                cat_stats.update(gql_resp.metadata.categories or {})
                notes.append(f"GraphQL mining status: {gql_resp.metadata.status}")
                for w in (gql_resp.metadata.warnings or []):
                    notes.append(w)

        repo_meta = mining_data.repository if mining_data is not None else None
        canonical_repo = (
            repo_meta.full_name.strip().lower()
            if (repo_meta and repo_meta.full_name)
            else requested_repo
        )
        repo_id = repo_meta.repository_id if repo_meta else request.previous_repository_id

        # Check duplicate across canonical repo and any previously aliased repo folder
        _, known_names_before = self._resolve_identity_aliases(canonical_repo, repository_id=repo_id)
        for alias_name in set(known_names_before) | {requested_repo, canonical_repo}:
            alias_snap_id = self.build_snapshot_id(alias_name, ts_dt)
            if self._snapshot_path(alias_name, alias_snap_id).is_file():
                raise DuplicateSnapshotError(canonical_repo, ts_utc)

        snapshot_id = self.build_snapshot_id(canonical_repo, ts_dt)
        target_path = self._snapshot_path(canonical_repo, snapshot_id)

        # Historical activity reuse (M2.2)
        hist_summary = HistoricalActivitySnapshotSummary(status=DataAvailabilityStatus.UNAVAILABLE)
        if request.raw_events_jsonl:
            ingest_res = await archive_service.ingest_events(
                GHArchiveIngestionRequest(
                    repository_name=canonical_repo,
                    end_date=ts_utc,
                    raw_events_jsonl=request.raw_events_jsonl,
                )
            )
            hist_summary = HistoricalActivitySnapshotSummary(
                status=DataAvailabilityStatus.AVAILABLE,
                timeline_summary=ingest_res.timeline_summary,
                monthly_activity=self._pseudonymize_monthly_activity(canonical_repo, ingest_res.monthly_activity),
                events_count=ingest_res.unique_records_retained,
            )
        elif request.historical_timeline is not None:
            hist_summary = HistoricalActivitySnapshotSummary(
                status=DataAvailabilityStatus.AVAILABLE,
                timeline_summary=request.historical_timeline,
                monthly_activity=self._pseudonymize_monthly_activity(canonical_repo, request.historical_monthly_activity),
                events_count=request.historical_timeline.total_events,
            )

        # External enrichment reuse (M2.3)
        enrichment = request.external_enrichment
        if enrichment is None and request.fetch_external_enrichment:
            enrich_resp = await enrichment_service.enrich_repository(
                ExternalEnrichmentRequest(
                    url=canonical_repo,
                    package_hints=request.package_hints,
                    use_cache=request.use_cache,
                    save_snapshot=False,
                )
            )
            enrichment = enrich_resp.data

        # Pseudonymize all contributor identities (STEP 4)
        _, secret_configured = self._resolve_hmac_key()
        scope_mode = (settings.CONTRIBUTOR_HMAC_SCOPE or "global").strip().lower()
        pseudo_warning = None
        if not secret_configured:
            pseudo_warning = (
                "CONTRIBUTOR_HMAC_SECRET is not configured; using an ephemeral process-scoped HMAC key. "
                "Contributor pseudonyms are consistent within the active backend process but will differ after restart."
            )

        sanitized_prs, sanitized_issues, sanitized_commits, hashed_contributors = (
            self._pseudonymize_mining_payload(canonical_repo, mining_data)
        )

        def _effective_count(dom: str, items_len: Optional[int]) -> Optional[int]:
            st = cat_stats.get(dom)
            if st is not None and st.status in ("error", "skipped"):
                return None
            return items_len

        pr_summary = self._compute_pr_summary(
            None if (cat_stats.get("pull_requests") and cat_stats["pull_requests"].status in ("error", "skipped"))
            else (mining_data.pull_requests if mining_data is not None else None)
        )
        issue_summary = self._compute_issue_summary(
            None if (cat_stats.get("issues") and cat_stats["issues"].status in ("error", "skipped"))
            else (mining_data.issues if mining_data is not None else None)
        )
        commits_cnt = _effective_count("commits", len(sanitized_commits) if mining_data is not None else None)

        availability = self._build_availability(repo_meta, mining_data, hist_summary, enrichment, category_stats=cat_stats)
        if len(availability.available_domains) == len(availability.domain_statuses):
            coll_status = "complete"
        elif len(availability.available_domains) > 0:
            coll_status = "partial"
        else:
            coll_status = "empty"

        prior_aliases = self._register_repository_identity(
            canonical_repo=canonical_repo,
            requested_repo=requested_repo,
            repository_id=repo_id,
            previous_full_name=request.previous_full_name,
        )
        stored_archival = self._load_latest_archival_quality_info(canonical_repo)

        quality_report = quality_service.evaluate_snapshot_quality(
            repository_full_name=canonical_repo,
            requested_name=requested_repo,
            repo_meta=repo_meta,
            pull_requests_count=_effective_count("pull_requests", len(sanitized_prs) if mining_data is not None else None),
            issues_count=_effective_count("issues", len(sanitized_issues) if mining_data is not None else None),
            commits_count=commits_cnt,
            contributors_count=_effective_count("contributors", len(hashed_contributors) if mining_data is not None else None),
            data_availability=availability,
            historical_activity=hist_summary,
            external_enrichment=enrichment,
            category_stats=cat_stats,
            known_aliases=prior_aliases,
            previous_repository_id=request.previous_repository_id,
            collection_source=mode,
            snapshot_id=snapshot_id,
            snapshot_timestamp=ts_utc,
            extra_notes=notes,
            archival_status=stored_archival,
        )

        now_utc = format_utc_iso(datetime.datetime.now(datetime.timezone.utc))
        snapshot = RepositorySnapshot(
            snapshot_id=snapshot_id,
            repository_full_name=canonical_repo,
            snapshot_timestamp=ts_utc,
            created_at=now_utc,
            collection_source=mode,
            collection_status=coll_status,
            repository_metadata=repo_meta,
            pull_requests_summary=pr_summary,
            issues_summary=issue_summary,
            commits_count=commits_cnt,
            pull_requests=sanitized_prs,
            issues=sanitized_issues,
            commits=sanitized_commits,
            contributors=hashed_contributors,
            pseudonymization=ContributorPseudonymizationInfo(
                method="hmac-sha256",
                scope=scope_mode,
                secret_configured=secret_configured,
                raw_identifiers_stripped=True,
                warning=pseudo_warning,
            ),
            historical_activity=hist_summary,
            external_enrichment=enrichment,
            data_availability=availability,
            quality_report=quality_report.model_dump(),
            notes=notes,
        )

        with open(target_path, "w", encoding="utf-8") as fh:
            json.dump(snapshot.model_dump(), fh, indent=2, sort_keys=True)

        return CreateSnapshotResponse(
            success=True,
            message="Repository time-based snapshot persisted successfully.",
            stored_path=str(target_path),
            snapshot=snapshot,
        )

    def get_snapshot_by_timestamp(
        self, repository_name: str, timestamp: str
    ) -> Optional[RepositorySnapshot]:
        """Retrieve a persisted snapshot using canonical `(repository, UTC timestamp)` or historical rename alias."""
        owner, repo = parse_github_repo(repository_name)
        canonical_repo = f"{owner}/{repo}".lower()
        dt, _ = self._normalize_timestamp_utc(timestamp)

        _, candidate_names = self._resolve_identity_aliases(canonical_repo)
        for name_candidate in candidate_names:
            snapshot_id = self.build_snapshot_id(name_candidate, dt)
            path = self._snapshot_path(name_candidate, snapshot_id)
            if path.is_file():
                with open(path, "r", encoding="utf-8") as fh:
                    data = json.load(fh)
                return RepositorySnapshot(**data)
        return None

    def _load_latest_archival_quality_info(
        self, repository_name: str
    ) -> Optional[RepositoryArchivalQualityInfo]:
        """Read latest M2.6 SWH archive check record without importing software_heritage_service."""
        _, candidate_names = self._resolve_identity_aliases(repository_name)
        records: List[Dict[str, Any]] = []
        for name_cand in candidate_names:
            hist_path = self._get_repo_dir(name_cand) / "swh_archive_history.json"
            if not hist_path.is_file():
                continue
            try:
                with open(hist_path, "r", encoding="utf-8") as fh:
                    raw = json.load(fh)
                for r in raw.get("records", []):
                    if isinstance(r, dict):
                        records.append(r)
            except Exception:
                continue
        if not records:
            return None
        records.sort(key=lambda r: r.get("checked_at") or "")
        latest = records[-1]
        swh_st = SoftwareHeritageStatus(latest.get("swh_status", "not_checked"))
        return RepositoryArchivalQualityInfo(
            github_availability=GitHubAvailabilityStatus(latest.get("github_availability", "not_checked")),
            swh_archive_availability=swh_st,
            archival_classification=ArchivalCrossClassification(latest.get("archival_classification", "unverified_unknown")),
            last_swh_check_at=latest.get("checked_at"),
            archive_metadata_available=swh_st == SoftwareHeritageStatus.AVAILABLE and bool(
                latest.get("latest_snapshot_id") or latest.get("total_visits_observed") is not None
            ),
            latest_snapshot_id=latest.get("latest_snapshot_id"),
            total_visits_observed=latest.get("total_visits_observed"),
            api_verification_status=latest.get("api_verification_status", "not_checked"),
            warnings=list(latest.get("warnings") or []),
        )

    def get_snapshot_quality(
        self, repository_name: str, timestamp: str
    ) -> DataQualityReport:
        """
        Retrieve the stored M2.5 quality report for a saved snapshot, or evaluate one read-only
        for older snapshots without modifying the historical snapshot artifact on disk.
        """
        snap = self.get_snapshot_by_timestamp(repository_name, timestamp)
        if snap is None:
            raise FileNotFoundError(f"Snapshot not found for '{repository_name}' at '{timestamp}'.")

        stored_archival = self._load_latest_archival_quality_info(snap.repository_full_name)
        if snap.quality_report:
            report = DataQualityReport(**snap.quality_report)
            if report.archival_status is None and stored_archival is not None:
                report.archival_status = stored_archival
                for w in stored_archival.warnings:
                    if w and w not in report.incomplete_collection_warnings:
                        report.incomplete_collection_warnings.append(w)
            return report

        _, candidate_names = self._resolve_identity_aliases(
            snap.repository_full_name,
            repository_id=snap.repository_metadata.repository_id if snap.repository_metadata else None,
        )
        has_mining = snap.collection_status != "empty" or snap.repository_metadata is not None or snap.commits_count is not None
        return quality_service.evaluate_snapshot_quality(
            repository_full_name=snap.repository_full_name,
            repo_meta=snap.repository_metadata,
            pull_requests_count=len(snap.pull_requests) if has_mining else None,
            issues_count=len(snap.issues) if has_mining else None,
            commits_count=snap.commits_count,
            contributors_count=len(snap.contributors) if has_mining else None,
            data_availability=snap.data_availability,
            historical_activity=snap.historical_activity,
            external_enrichment=snap.external_enrichment,
            known_aliases=[a for a in candidate_names if a != snap.repository_full_name],
            collection_source=snap.collection_source,
            snapshot_id=snap.snapshot_id,
            snapshot_timestamp=snap.snapshot_timestamp,
            extra_notes=snap.notes,
            archival_status=stored_archival,
        )

    def list_snapshots(self, repository_name: str) -> SnapshotListResponse:
        """List all persisted snapshots for a repository (including historical rename aliases) sorted ascending."""
        owner, repo = parse_github_repo(repository_name)
        canonical_repo = f"{owner}/{repo}".lower()
        _, candidate_names = self._resolve_identity_aliases(canonical_repo)

        seen_ids: Set[str] = set()
        items: List[SnapshotIndexItem] = []
        for name_candidate in candidate_names:
            repo_dir = self._get_repo_dir(name_candidate)
            for path in sorted(repo_dir.glob("*.json")):
                try:
                    with open(path, "r", encoding="utf-8") as fh:
                        raw = json.load(fh)
                    snap = RepositorySnapshot(**raw)
                    if snap.snapshot_id in seen_ids:
                        continue
                    seen_ids.add(snap.snapshot_id)
                    items.append(
                        SnapshotIndexItem(
                            snapshot_id=snap.snapshot_id,
                            repository_full_name=snap.repository_full_name,
                            snapshot_timestamp=snap.snapshot_timestamp,
                            created_at=snap.created_at,
                            collection_source=snap.collection_source,
                            collection_status=snap.collection_status,
                            coverage_ratio=snap.data_availability.coverage_ratio,
                            contributors_count=len(snap.contributors),
                            stored_path=str(path),
                        )
                    )
                except Exception as exc:
                    logger.warning("Skipping unreadable snapshot file %s: %s", path.name, str(exc))

        items.sort(key=lambda item: item.snapshot_timestamp)
        return SnapshotListResponse(
            success=True,
            repository_full_name=canonical_repo,
            count=len(items),
            snapshots=items,
        )

    def compare_snapshots(
        self,
        repository_name: str,
        timestamp_a: str,
        timestamp_b: str,
    ) -> SnapshotComparisonResult:
        """Compare two persisted snapshots of the same repository chronologically (`earlier -> later`)."""
        snap_a = self.get_snapshot_by_timestamp(repository_name, timestamp_a)
        snap_b = self.get_snapshot_by_timestamp(repository_name, timestamp_b)
        if snap_a is None:
            raise FileNotFoundError(f"Snapshot not found for '{repository_name}' at '{timestamp_a}'.")
        if snap_b is None:
            raise FileNotFoundError(f"Snapshot not found for '{repository_name}' at '{timestamp_b}'.")

        dt_a = parse_iso_datetime(snap_a.snapshot_timestamp)
        dt_b = parse_iso_datetime(snap_b.snapshot_timestamp)
        if dt_a and dt_b and dt_b < dt_a:
            earlier, later = snap_b, snap_a
            dt_e, dt_l = dt_b, dt_a
        else:
            earlier, later = snap_a, snap_b
            dt_e, dt_l = dt_a, dt_b

        elapsed_hours = round((dt_l - dt_e).total_seconds() / 3600.0, 4) if (dt_e and dt_l) else 0.0

        def _delta_opt(v_later: Optional[Any], v_earlier: Optional[Any], digits: Optional[int] = None):
            if v_later is None or v_earlier is None:
                return None
            diff = v_later - v_earlier
            return round(diff, digits) if digits is not None else diff

        m_e = earlier.repository_metadata
        m_l = later.repository_metadata
        stars_delta = _delta_opt(m_l.stars if m_l else None, m_e.stars if m_e else None)
        forks_delta = _delta_opt(m_l.forks if m_l else None, m_e.forks if m_e else None)
        open_issues_delta = _delta_opt(m_l.open_issues_count if m_l else None, m_e.open_issues_count if m_e else None)

        c_ids_e = {c.contributor_id for c in earlier.contributors}
        c_ids_l = {c.contributor_id for c in later.contributors}

        sc_e = earlier.external_enrichment.scorecard.overall_score if (earlier.external_enrichment and earlier.external_enrichment.scorecard) else None
        sc_l = later.external_enrichment.scorecard.overall_score if (later.external_enrichment and later.external_enrichment.scorecard) else None

        avail_e = set(earlier.data_availability.available_domains)
        avail_l = set(later.data_availability.available_domains)

        return SnapshotComparisonResult(
            repository_full_name=earlier.repository_full_name,
            timestamp_earlier=earlier.snapshot_timestamp,
            timestamp_later=later.snapshot_timestamp,
            snapshot_id_earlier=earlier.snapshot_id,
            snapshot_id_later=later.snapshot_id,
            elapsed_hours=elapsed_hours,
            stars_delta=stars_delta,
            forks_delta=forks_delta,
            open_issues_delta=open_issues_delta,
            total_prs_delta=_delta_opt(later.pull_requests_summary.total_prs, earlier.pull_requests_summary.total_prs),
            merged_prs_delta=_delta_opt(later.pull_requests_summary.merged_prs, earlier.pull_requests_summary.merged_prs),
            pr_acceptance_rate_delta=_delta_opt(later.pull_requests_summary.acceptance_rate, earlier.pull_requests_summary.acceptance_rate, 4),
            total_issues_delta=_delta_opt(later.issues_summary.total_issues, earlier.issues_summary.total_issues),
            closed_issues_delta=_delta_opt(later.issues_summary.closed_issues, earlier.issues_summary.closed_issues),
            issue_resolution_rate_delta=_delta_opt(later.issues_summary.resolution_rate, earlier.issues_summary.resolution_rate, 4),
            commits_delta=_delta_opt(later.commits_count, earlier.commits_count),
            contributors_delta=len(c_ids_l) - len(c_ids_e),
            new_contributors_count=len(c_ids_l - c_ids_e),
            retained_contributors_count=len(c_ids_l & c_ids_e),
            departed_contributors_count=len(c_ids_e - c_ids_l),
            scorecard_overall_delta=_delta_opt(sc_l, sc_e, 4),
            coverage_ratio_delta=round(later.data_availability.coverage_ratio - earlier.data_availability.coverage_ratio, 4),
            availability_gained=sorted(avail_l - avail_e),
            availability_lost=sorted(avail_e - avail_l),
        )

    def replay_snapshot(
        self,
        repository_name: str,
        timestamp: str,
        *,
        evaluate_indicators: bool = True,
    ) -> SnapshotReplayResponse:
        """
        Replay a stored snapshot completely offline (no GitHub API calls),
        reconstructing `RepositoryMiningData` and optional read-only M0.3 indicators.
        """
        snap = self.get_snapshot_by_timestamp(repository_name, timestamp)
        if snap is None:
            raise FileNotFoundError(f"Snapshot not found for '{repository_name}' at '{timestamp}'.")

        reconstructed_contributors = [
            ContributorRecord(
                id=idx + 1,
                login=hc.contributor_id,
                contributions_count=hc.contributions_count,
                user_type=hc.user_type,
            )
            for idx, hc in enumerate(snap.contributors)
        ]

        mining_data = RepositoryMiningData(
            repository=snap.repository_metadata,
            pull_requests=snap.pull_requests,
            issues=snap.issues,
            commits=snap.commits,
            contributors=reconstructed_contributors,
        )

        indicator_preview = None
        if evaluate_indicators and snap.repository_metadata is not None:
            indicator_preview = indicator_service.calculate_indicators(mining_data.model_dump())

        return SnapshotReplayResponse(
            success=True,
            message="Snapshot replayed from local storage without network recollection.",
            replayed_from_storage=True,
            snapshot=snap,
            reconstructed_mining_data=mining_data,
            indicator_preview=indicator_preview,
        )


snapshot_service = SnapshotStorageService()
