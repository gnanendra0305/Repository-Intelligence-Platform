"""
Software Heritage Integration and Survivorship Bias Analysis Service
Module: M2.6 – Software Heritage Integration and Survivorship Bias Analysis

Integrates:
1. Public Software Heritage API v1 (origin lookup, archival visits, snapshot IDs)
2. Granular GitHub availability verification distinguishing accessible, renamed/moved,
   deleted/unavailable (HTTP 404), and API/auth/network failures (unverified/unknown)
3. Append-only historical archive persistence inside M2.4 snapshot storage
4. Transparent cohort-level survivorship bias analysis & M2.5 quality report extension
"""

import asyncio
import datetime
import json
import logging
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import quote

import httpx

from ..config import settings
from ..schemas.software_heritage import (
    ArchivalCrossClassification,
    CohortRepositoryAssessment,
    GitHubAvailabilityStatus,
    RepositoryArchivalQualityInfo,
    SWHArchiveHistoryResponse,
    SWHCheckRequest,
    SWHCheckResponse,
    SWHOriginArchiveRecord,
    SWHVisitRecord,
    SoftwareHeritageStatus,
    SurvivorshipBiasReport,
    SurvivorshipBiasRequest,
)
from ..utils.validators import parse_github_repo
from .archive_service import format_utc_iso, parse_iso_datetime
from .bigquery_archive_service import bigquery_archive_service
from .cache_service import cache_service
from .github_service import (
    GitHubAPIException,
    GitHubConnectionError,
    RateLimitExceededError,
    RepositoryNotFoundError,
    github_service,
)
from .snapshot_service import snapshot_service

logger = logging.getLogger("rip-swh")

MAX_SWH_RETRIES = 2
MAX_SWH_RETRY_WAIT_SECONDS = 5.0


def _utc_now_iso() -> str:
    return format_utc_iso(datetime.datetime.now(datetime.timezone.utc))


def _safe_int(val: Any) -> Optional[int]:
    if val is None or isinstance(val, bool):
        return None
    try:
        return int(val)
    except (TypeError, ValueError):
        return None


def _safe_headers(response: httpx.Response) -> Dict[str, Any]:
    raw = getattr(response, "headers", None)
    if isinstance(raw, (dict, httpx.Headers)):
        return raw
    return {}


class SoftwareHeritageService:
    """Service coordinating Software Heritage archival checks and survivorship bias analysis."""

    def __init__(self):
        self.timeout = settings.REQUEST_TIMEOUT_SECONDS

    def _swh_headers(self) -> Dict[str, str]:
        headers = {
            "Accept": "application/json",
            "User-Agent": "Repository-Intelligence-Platform/1.0",
        }
        token = (settings.SWH_API_TOKEN or "").strip()
        if token:
            headers["Authorization"] = f"Bearer {token}"
        return headers

    async def _swh_get_json(
        self,
        client: httpx.AsyncClient,
        url: str,
        *,
        params: Optional[Dict[str, Any]] = None,
    ) -> Tuple[Optional[Any], int, Optional[str]]:
        """Rate-limit-aware HTTP GET helper for Software Heritage APIs."""
        headers = self._swh_headers()
        attempts = 0
        while attempts < MAX_SWH_RETRIES:
            attempts += 1
            try:
                response = await client.get(url, params=params, headers=headers, follow_redirects=True)
            except httpx.ConnectTimeout:
                return None, 0, "Software Heritage API request timed out."
            except httpx.RequestError as exc:
                return None, 0, f"Software Heritage API network error: {str(exc)}"

            code = response.status_code
            if code == 404:
                return None, 404, None

            if code in (429, 503):
                hdrs = _safe_headers(response)
                retry_raw = hdrs.get("retry-after") or hdrs.get("Retry-After")
                retry_after = _safe_int(retry_raw)
                wait_s = float(retry_after) if retry_after is not None else 1.0
                if attempts < MAX_SWH_RETRIES and 0 <= wait_s <= MAX_SWH_RETRY_WAIT_SECONDS:
                    await asyncio.sleep(wait_s)
                    continue
                note = f" Retry-After: {retry_after}s." if retry_after is not None else ""
                return None, code, f"Software Heritage API rate limit or temporary unavailability (HTTP {code}).{note}"

            if code != 200:
                return None, code, f"Software Heritage API returned HTTP {code}."

            try:
                return response.json(), 200, None
            except Exception as exc:
                return None, 200, f"Software Heritage API returned invalid JSON: {str(exc)}"

        return None, 0, "Software Heritage API exceeded maximum retry attempts."

    async def verify_github_availability(
        self,
        owner: str,
        repo: str,
        *,
        github_client: Optional[httpx.AsyncClient] = None,
    ) -> Tuple[GitHubAvailabilityStatus, Optional[int], Optional[str], Optional[str]]:
        """
        Verify GitHub repository accessibility while distinguishing genuine 404 deletion/unavailability
        from renames/transfers and transient auth/rate-limit/network failures.
        Returns `(availability_status, github_repository_id, canonical_full_name, error_note)`.
        """
        requested_canon = f"{owner}/{repo}".lower()
        api_url = f"{github_service.base_url}/repos/{owner}/{repo}"

        should_close = False
        if github_client is None:
            github_client = httpx.AsyncClient(timeout=github_service.timeout)
            should_close = True

        try:
            resp = await github_service.github_get(
                api_url, client=github_client, owner=owner, repo=repo
            )
            if resp.status_code == 401:
                return (
                    GitHubAvailabilityStatus.VERIFICATION_FAILED_UNKNOWN,
                    None,
                    None,
                    "GitHub authentication failed (HTTP 401); cannot classify repository as deleted.",
                )
            if resp.status_code != 200:
                return (
                    GitHubAvailabilityStatus.VERIFICATION_FAILED_UNKNOWN,
                    None,
                    None,
                    f"GitHub returned unexpected status HTTP {resp.status_code}; availability unverified.",
                )

            payload = resp.json()
            repo_info = github_service._transform_to_repository_info(payload)
            canon_name = (repo_info.full_name or requested_canon).strip().lower()
            repo_id = repo_info.repository_id
            if canon_name != requested_canon:
                return (
                    GitHubAvailabilityStatus.RENAMED_OR_TRANSFERRED,
                    repo_id,
                    canon_name,
                    f"GitHub redirected '{requested_canon}' to canonical name '{canon_name}'.",
                )
            return GitHubAvailabilityStatus.ACCESSIBLE, repo_id, canon_name, None

        except RepositoryNotFoundError:
            return (
                GitHubAvailabilityStatus.DELETED_OR_UNAVAILABLE,
                None,
                None,
                "GitHub returned HTTP 404 Not Found (repository deleted, made private, or nonexistent).",
            )
        except RateLimitExceededError as rle:
            return (
                GitHubAvailabilityStatus.VERIFICATION_FAILED_UNKNOWN,
                None,
                None,
                f"GitHub rate limit prevented verification ({rle.message}); status remains unknown.",
            )
        except (GitHubConnectionError, GitHubAPIException) as ge:
            return (
                GitHubAvailabilityStatus.VERIFICATION_FAILED_UNKNOWN,
                None,
                None,
                f"GitHub verification failed ({ge.message}); status remains unknown.",
            )
        except Exception as exc:
            return (
                GitHubAvailabilityStatus.VERIFICATION_FAILED_UNKNOWN,
                None,
                None,
                f"Unexpected error during GitHub check ({str(exc)}); status remains unknown.",
            )
        finally:
            if should_close:
                await github_client.aclose()

    def classify_archival_state(
        self,
        gh_status: GitHubAvailabilityStatus,
        swh_status: SoftwareHeritageStatus,
    ) -> ArchivalCrossClassification:
        """Cross-classify GitHub accessibility against Software Heritage archival evidence."""
        if gh_status == GitHubAvailabilityStatus.ACCESSIBLE:
            if swh_status == SoftwareHeritageStatus.AVAILABLE:
                return ArchivalCrossClassification.ACCESSIBLE_AND_ARCHIVED
            if swh_status == SoftwareHeritageStatus.UNAVAILABLE:
                return ArchivalCrossClassification.ACCESSIBLE_WITHOUT_ARCHIVE
            return ArchivalCrossClassification.UNVERIFIED_UNKNOWN

        if gh_status == GitHubAvailabilityStatus.RENAMED_OR_TRANSFERRED:
            if swh_status == SoftwareHeritageStatus.AVAILABLE:
                return ArchivalCrossClassification.RENAMED_AND_ARCHIVED
            if swh_status == SoftwareHeritageStatus.UNAVAILABLE:
                return ArchivalCrossClassification.RENAMED_WITHOUT_ARCHIVE
            return ArchivalCrossClassification.UNVERIFIED_UNKNOWN

        if gh_status == GitHubAvailabilityStatus.DELETED_OR_UNAVAILABLE:
            if swh_status == SoftwareHeritageStatus.AVAILABLE:
                return ArchivalCrossClassification.UNAVAILABLE_WITH_ARCHIVE_EVIDENCE
            if swh_status == SoftwareHeritageStatus.UNAVAILABLE:
                return ArchivalCrossClassification.UNAVAILABLE_WITHOUT_ARCHIVE_EVIDENCE
            return ArchivalCrossClassification.UNVERIFIED_UNKNOWN

        if swh_status == SoftwareHeritageStatus.AVAILABLE:
            # SWH archive confirmed even when GitHub check was skipped or failed
            return ArchivalCrossClassification.UNVERIFIED_UNKNOWN
        return ArchivalCrossClassification.UNVERIFIED_UNKNOWN

    def _history_file_path(self, canonical_repo: str) -> Path:
        repo_dir = snapshot_service._get_repo_dir(canonical_repo)
        target = (repo_dir / "swh_archive_history.json").resolve()
        if target.parent != repo_dir:
            raise ValueError("Invalid Software Heritage history path.")
        return target

    def append_archive_history(self, record: SWHOriginArchiveRecord) -> str:
        """
        Persist Software Heritage verification record in append-only mode inside M2.4 snapshot storage,
        preserving all prior archive records without overwriting.
        """
        path = self._history_file_path(record.repository_full_name)
        existing_records: List[Dict[str, Any]] = []
        if path.is_file():
            try:
                with open(path, "r", encoding="utf-8") as fh:
                    raw = json.load(fh)
                if isinstance(raw, dict) and isinstance(raw.get("records"), list):
                    existing_records = raw["records"]
            except Exception as exc:
                logger.warning("Failed reading existing SWH history for %s: %s", record.repository_full_name, str(exc))

        # Keep existing records intact and avoid duplicating identical (checked_at, swh_status, latest_snapshot_id)
        new_dump = record.model_dump()
        already_present = any(
            r.get("checked_at") == new_dump["checked_at"]
            and r.get("swh_status") == new_dump["swh_status"]
            and r.get("latest_snapshot_id") == new_dump["latest_snapshot_id"]
            for r in existing_records
        )
        if not already_present:
            existing_records.append(new_dump)

        payload = {
            "schema_version": "m2.6.history.v1",
            "repository_full_name": record.repository_full_name,
            "original_repository_url": record.original_repository_url,
            "github_repository_id": record.github_repository_id,
            "updated_at": _utc_now_iso(),
            "records": existing_records,
        }
        with open(path, "w", encoding="utf-8") as fh:
            json.dump(payload, fh, indent=2, sort_keys=True)
        return str(path)

    def get_archive_history(self, repository_name: str) -> SWHArchiveHistoryResponse:
        """Retrieve append-only Software Heritage archival verification history for a repository."""
        owner, repo = parse_github_repo(repository_name)
        canon = f"{owner}/{repo}".lower()

        _, candidate_names = snapshot_service._resolve_identity_aliases(canon)
        records: List[SWHOriginArchiveRecord] = []
        found_path: Optional[str] = None

        for name_cand in candidate_names:
            path = self._history_file_path(name_cand)
            if not path.is_file():
                continue
            found_path = str(path)
            try:
                with open(path, "r", encoding="utf-8") as fh:
                    raw = json.load(fh)
                for item in raw.get("records", []):
                    records.append(SWHOriginArchiveRecord(**item))
            except Exception as exc:
                logger.warning("Skipping unreadable SWH history %s: %s", path.name, str(exc))

        records.sort(key=lambda r: r.checked_at)
        latest = records[-1] if records else None
        return SWHArchiveHistoryResponse(
            success=True,
            repository_full_name=canon,
            count=len(records),
            stored_history_path=found_path,
            latest_record=latest,
            records=records,
        )

    async def check_repository(
        self,
        request: SWHCheckRequest,
        *,
        swh_client: Optional[httpx.AsyncClient] = None,
        github_client: Optional[httpx.AsyncClient] = None,
        observed_github: Optional[
            Tuple[GitHubAvailabilityStatus, Optional[int], Optional[str], Optional[str]]
        ] = None,
    ) -> SWHCheckResponse:
        """
        Check Software Heritage archival presence & visits for a GitHub repository
        using its original GitHub URL, optionally verify GitHub accessibility, and append to M2.4 history.
        """
        owner, repo = parse_github_repo(request.url)
        canonical_repo = f"{owner}/{repo}".lower()
        original_url = f"https://github.com/{owner}/{repo}"
        now_iso = _utc_now_iso()

        # Resolve known GitHub numeric ID from request or M2.5 identity index
        known_id, known_aliases = snapshot_service._resolve_identity_aliases(
            canonical_repo, repository_id=request.github_repository_id
        )
        gh_status = GitHubAvailabilityStatus.NOT_CHECKED
        gh_canon: Optional[str] = None
        gh_err: Optional[str] = None
        warnings: List[str] = []

        if observed_github is not None:
            gh_status, live_id, gh_canon, gh_err = observed_github
            if live_id is not None:
                known_id = live_id
            if gh_err:
                warnings.append(gh_err)
        elif request.verify_github:
            gh_status, live_id, gh_canon, gh_err = await self.verify_github_availability(
                owner, repo, github_client=github_client
            )
            if live_id is not None:
                known_id = live_id
            if gh_err:
                warnings.append(gh_err)
            if gh_status == GitHubAvailabilityStatus.ACCESSIBLE and len([a for a in known_aliases if a != canonical_repo]) > 0:
                warnings.append(f"Historical rename/alias tracked for numeric ID {known_id}: {known_aliases}")

        # Query Software Heritage origin + visits (with cache reuse)
        origin_encoded = quote(original_url, safe=":/")
        origin_api_url = f"{settings.SWH_API_BASE_URL}/origin/{origin_encoded}/get/"
        visits_api_url = f"{settings.SWH_API_BASE_URL}/origin/{origin_encoded}/visits/"

        cache_key = cache_service.generate_key(
            "swh", canonical_repo, "origin_visits", {"max_visits": request.max_visits}
        )
        cached_swh = cache_service.get(cache_key) if request.use_cache else None

        swh_status: SoftwareHeritageStatus
        api_verif_status = "verified"
        swh_err: Optional[str] = None
        origin_visits_url: Optional[str] = None
        visits: List[SWHVisitRecord] = []
        snapshot_ids: List[str] = []
        latest_visit_at: Optional[str] = None
        first_visit_at: Optional[str] = None
        latest_snapshot_id: Optional[str] = None
        total_visits: Optional[int] = None
        cache_hit = False

        if isinstance(cached_swh, dict):
            cache_hit = True
            swh_status = SoftwareHeritageStatus(cached_swh["swh_status"])
            api_verif_status = cached_swh.get("api_verification_status", "verified")
            origin_visits_url = cached_swh.get("origin_visits_url")
            visits = [SWHVisitRecord(**v) for v in cached_swh.get("visits", [])]
            snapshot_ids = list(cached_swh.get("snapshot_ids", []))
            latest_visit_at = cached_swh.get("latest_visit_at")
            first_visit_at = cached_swh.get("first_visit_at")
            latest_snapshot_id = cached_swh.get("latest_snapshot_id")
            total_visits = cached_swh.get("total_visits_observed")
            swh_err = cached_swh.get("error_message")
        else:
            should_close = False
            if swh_client is None:
                swh_client = httpx.AsyncClient(timeout=self.timeout)
                should_close = True

            try:
                origin_payload, origin_code, origin_err = await self._swh_get_json(
                    swh_client, origin_api_url
                )
                if origin_code == 404:
                    swh_status = SoftwareHeritageStatus.UNAVAILABLE
                    swh_err = "Origin URL is not archived in Software Heritage."
                elif origin_err is not None or not isinstance(origin_payload, dict):
                    swh_status = SoftwareHeritageStatus.UNVERIFIED_ERROR
                    api_verif_status = "unverified_api_error"
                    swh_err = origin_err or "Software Heritage origin endpoint returned invalid payload."
                else:
                    swh_status = SoftwareHeritageStatus.AVAILABLE
                    origin_visits_url = origin_payload.get("origin_visits_url") or visits_api_url
                    visits_payload, visits_code, visits_err = await self._swh_get_json(
                        swh_client,
                        visits_api_url,
                        params={"per_page": request.max_visits},
                    )
                    if visits_code == 200 and isinstance(visits_payload, list):
                        parsed_visits: List[Tuple[datetime.datetime, SWHVisitRecord]] = []
                        fallback_dt = datetime.datetime.min.replace(tzinfo=datetime.timezone.utc)
                        for raw_v in visits_payload:
                            if not isinstance(raw_v, dict):
                                continue
                            raw_date = raw_v.get("date")
                            dt = parse_iso_datetime(raw_date)
                            utc_date = format_utc_iso(dt) if dt else None
                            snap_id = raw_v.get("snapshot")
                            if snap_id and str(snap_id) not in snapshot_ids:
                                snapshot_ids.append(str(snap_id))
                            rec = SWHVisitRecord(
                                visit_id=_safe_int(raw_v.get("visit")),
                                visit_date=utc_date,
                                status=str(raw_v.get("status") or "unknown"),
                                snapshot_id=str(snap_id) if snap_id else None,
                                origin_url=raw_v.get("origin") or original_url,
                                visit_type=raw_v.get("type"),
                            )
                            parsed_visits.append((dt or fallback_dt, rec))

                        parsed_visits.sort(key=lambda pair: (pair[0], pair[1].visit_id or 0))
                        visits = [pair[1] for pair in parsed_visits]
                        total_visits = len(visits)
                        dated = [v.visit_date for v in visits if v.visit_date]
                        if dated:
                            first_visit_at = dated[0]
                            latest_visit_at = dated[-1]
                        snapped = [v.snapshot_id for v in visits if v.snapshot_id]
                        if snapped:
                            latest_snapshot_id = snapped[-1]
                    elif visits_code == 404:
                        total_visits = 0
                    else:
                        api_verif_status = "partial"
                        warnings.append(
                            visits_err or "Software Heritage origin exists, but visit history could not be retrieved."
                        )

                if request.use_cache and swh_status in (SoftwareHeritageStatus.AVAILABLE, SoftwareHeritageStatus.UNAVAILABLE):
                    cache_service.set(
                        cache_key,
                        {
                            "swh_status": swh_status.value,
                            "api_verification_status": api_verif_status,
                            "origin_visits_url": origin_visits_url,
                            "visits": [v.model_dump() for v in visits],
                            "snapshot_ids": snapshot_ids,
                            "latest_visit_at": latest_visit_at,
                            "first_visit_at": first_visit_at,
                            "latest_snapshot_id": latest_snapshot_id,
                            "total_visits_observed": total_visits,
                            "error_message": swh_err,
                        },
                        ttl_seconds=settings.SWH_CACHE_TTL_SECONDS,
                    )
            finally:
                if should_close:
                    await swh_client.aclose()

        cross_class = self.classify_archival_state(gh_status, swh_status)
        if cross_class == ArchivalCrossClassification.UNAVAILABLE_WITH_ARCHIVE_EVIDENCE:
            warnings.append(
                "Repository is inaccessible on GitHub (404), but archival evidence exists in Software Heritage."
            )

        record = SWHOriginArchiveRecord(
            repository_full_name=canonical_repo,
            original_repository_url=original_url,
            github_repository_id=known_id,
            github_availability=gh_status,
            github_canonical_full_name=gh_canon,
            github_check_error=gh_err,
            swh_status=swh_status,
            archival_classification=cross_class,
            origin_url=original_url,
            origin_visits_url=origin_visits_url,
            latest_visit_at=latest_visit_at,
            first_visit_at=first_visit_at,
            latest_snapshot_id=latest_snapshot_id,
            total_visits_observed=total_visits,
            snapshot_ids=snapshot_ids,
            visits=visits,
            checked_at=now_iso,
            cache_hit=cache_hit,
            api_verification_status=api_verif_status,
            error_message=swh_err,
            warnings=warnings,
        )

        stored_path: Optional[str] = None
        if request.save_history:
            stored_path = self.append_archive_history(record)

        return SWHCheckResponse(
            success=swh_status != SoftwareHeritageStatus.UNVERIFIED_ERROR or gh_status != GitHubAvailabilityStatus.VERIFICATION_FAILED_UNKNOWN,
            message=(
                "Software Heritage archival check completed."
                if swh_status != SoftwareHeritageStatus.UNVERIFIED_ERROR
                else f"Software Heritage archival check could not be completed cleanly: {swh_err}"
            ),
            stored_history_path=stored_path,
            record=record,
        )

    def build_archival_quality_info(self, record: SWHOriginArchiveRecord) -> RepositoryArchivalQualityInfo:
        """Convert an `SWHOriginArchiveRecord` into the M2.5 `RepositoryArchivalQualityInfo` summary."""
        return RepositoryArchivalQualityInfo(
            github_availability=record.github_availability,
            swh_archive_availability=record.swh_status,
            archival_classification=record.archival_classification,
            last_swh_check_at=record.checked_at,
            archive_metadata_available=record.swh_status == SoftwareHeritageStatus.AVAILABLE and bool(record.latest_snapshot_id or record.total_visits_observed is not None),
            latest_snapshot_id=record.latest_snapshot_id,
            total_visits_observed=record.total_visits_observed,
            api_verification_status=record.api_verification_status,
            warnings=list(record.warnings),
        )

    async def analyze_survivorship_bias(
        self,
        request: SurvivorshipBiasRequest,
        *,
        swh_client: Optional[httpx.AsyncClient] = None,
        github_client: Optional[httpx.AsyncClient] = None,
    ) -> SurvivorshipBiasReport:
        """
        Evaluate cohort-level survivorship bias by separating accessible repositories from
        confirmed unavailable/deleted repositories and unverified/unknown repositories,
        while quantifying Software Heritage and historical archive evidence.
        """
        gh_archive_repos = {
            (s.get("repository_name") or "").strip().lower()
            for s in bigquery_archive_service.list_snapshots()
            if s.get("repository_name")
        }

        assessments: List[CohortRepositoryAssessment] = []
        seen_repos = set()

        for entry in request.repositories:
            owner, repo = parse_github_repo(entry.url)
            canonical_repo = f"{owner}/{repo}".lower()
            if canonical_repo in seen_repos:
                continue
            seen_repos.add(canonical_repo)
            original_url = f"https://github.com/{owner}/{repo}"

            notes: List[str] = []
            repo_id = entry.github_repository_id
            if repo_id is None:
                repo_id, _ = snapshot_service._resolve_identity_aliases(canonical_repo)

            # Check existing M2.4 snapshot + M2.2 GH Archive + stored M2.6 SWH history
            local_snaps = snapshot_service.list_snapshots(canonical_repo)
            has_local_snap = (
                entry.has_local_snapshot_evidence
                if entry.has_local_snapshot_evidence is not None
                else local_snaps.count > 0
            )
            has_gharchive = (
                entry.has_gharchive_evidence
                if entry.has_gharchive_evidence is not None
                else (canonical_repo in gh_archive_repos)
            )

            stored_swh = self.get_archive_history(canonical_repo).latest_record

            gh_status = entry.github_availability
            swh_status = entry.swh_status

            if gh_status is None:
                if request.check_github_live:
                    gh_status, live_id, _, gh_note = await self.verify_github_availability(
                        owner, repo, github_client=github_client
                    )
                    if live_id is not None:
                        repo_id = live_id
                    if gh_note:
                        notes.append(gh_note)
                else:
                    gh_status = GitHubAvailabilityStatus.NOT_CHECKED

            if swh_status is None:
                if request.check_swh_live:
                    swh_resp = await self.check_repository(
                        SWHCheckRequest(
                            url=canonical_repo,
                            verify_github=False,
                            github_repository_id=repo_id,
                            use_cache=request.use_cache,
                            save_history=request.save_swh_history,
                        ),
                        swh_client=swh_client,
                    )
                    swh_status = swh_resp.record.swh_status
                    notes.extend(swh_resp.record.warnings)
                    if swh_resp.record.error_message:
                        notes.append(swh_resp.record.error_message)
                elif stored_swh is not None:
                    swh_status = stored_swh.swh_status
                    notes.append(f"Reused stored SWH check from {stored_swh.checked_at}.")
                else:
                    swh_status = SoftwareHeritageStatus.NOT_CHECKED

            cross = self.classify_archival_state(gh_status, swh_status)
            has_any_archive = (
                swh_status == SoftwareHeritageStatus.AVAILABLE
                or has_local_snap
                or has_gharchive
            )

            assessments.append(
                CohortRepositoryAssessment(
                    repository_full_name=canonical_repo,
                    original_repository_url=original_url,
                    github_repository_id=repo_id,
                    github_availability=gh_status,
                    swh_status=swh_status,
                    has_local_snapshot_evidence=has_local_snap,
                    has_gharchive_evidence=has_gharchive,
                    has_any_archive_evidence=has_any_archive,
                    archival_classification=cross,
                    notes=notes,
                )
            )

        total = len(assessments)
        accessible_cnt = sum(1 for a in assessments if a.github_availability == GitHubAvailabilityStatus.ACCESSIBLE)
        renamed_cnt = sum(1 for a in assessments if a.github_availability == GitHubAvailabilityStatus.RENAMED_OR_TRANSFERRED)
        unavailable_cnt = sum(1 for a in assessments if a.github_availability == GitHubAvailabilityStatus.DELETED_OR_UNAVAILABLE)
        unverified_gh_cnt = sum(
            1 for a in assessments
            if a.github_availability in (GitHubAvailabilityStatus.VERIFICATION_FAILED_UNKNOWN, GitHubAvailabilityStatus.NOT_CHECKED)
        )
        verified_gh_cnt = total - unverified_gh_cnt

        swh_avail_total = sum(1 for a in assessments if a.swh_status == SoftwareHeritageStatus.AVAILABLE)
        swh_avail_acc = sum(
            1 for a in assessments
            if a.swh_status == SoftwareHeritageStatus.AVAILABLE
            and a.github_availability in (GitHubAvailabilityStatus.ACCESSIBLE, GitHubAvailabilityStatus.RENAMED_OR_TRANSFERRED)
        )
        swh_avail_unavail = sum(
            1 for a in assessments
            if a.swh_status == SoftwareHeritageStatus.AVAILABLE
            and a.github_availability == GitHubAvailabilityStatus.DELETED_OR_UNAVAILABLE
        )
        swh_unavail_cnt = sum(1 for a in assessments if a.swh_status == SoftwareHeritageStatus.UNAVAILABLE)
        swh_unverified_cnt = sum(
            1 for a in assessments
            if a.swh_status in (SoftwareHeritageStatus.UNVERIFIED_ERROR, SoftwareHeritageStatus.NOT_CHECKED)
        )
        swh_checked_cnt = swh_avail_total + swh_unavail_cnt

        unavail_with_evidence = sum(
            1 for a in assessments
            if a.github_availability == GitHubAvailabilityStatus.DELETED_OR_UNAVAILABLE and a.has_any_archive_evidence
        )
        unavail_without_evidence = unavailable_cnt - unavail_with_evidence

        def _pct(num: int, denom: int) -> Optional[float]:
            if denom <= 0:
                return None
            return round((num / denom) * 100.0, 2)

        acc_pct = _pct(accessible_cnt + renamed_cnt, verified_gh_cnt)
        unavail_verified_pct = _pct(unavailable_cnt, verified_gh_cnt)
        unavail_total_pct = _pct(unavailable_cnt, total)
        swh_checked_pct = _pct(swh_avail_total, swh_checked_cnt)
        swh_unavail_pct = _pct(swh_avail_unavail, unavailable_cnt)

        if verified_gh_cnt == 0:
            risk_level = "insufficient_verification"
        elif (unavail_verified_pct or 0.0) >= 20.0:
            risk_level = "high"
        elif (unavail_verified_pct or 0.0) >= 5.0:
            risk_level = "moderate"
        else:
            risk_level = "low"

        methodology_notes = [
            "Repositories returning API errors, rate limits, auth errors, or not_checked remain in 'unverified_or_unknown' and are excluded from the verified denominator.",
            "Percentages are computed only when the relevant denominator is greater than zero; otherwise None is preserved.",
            "Renamed/transferred repositories remain counted as accessible historical identities rather than deleted.",
        ]
        limitations = [
            "Software Heritage archival coverage is incomplete: absence from Software Heritage does not prove a repository never existed, nor does presence supply exact deletion timestamps on GitHub.",
            "GitHub HTTP 404 may reflect deletion, private visibility transition, or owner account removal; deletion dates are never invented.",
        ]

        return SurvivorshipBiasReport(
            cohort_name=request.cohort_name,
            analyzed_at=_utc_now_iso(),
            total_repositories=total,
            verified_github_repositories_count=verified_gh_cnt,
            accessible_repositories_count=accessible_cnt,
            renamed_or_transferred_count=renamed_cnt,
            unavailable_or_deleted_count=unavailable_cnt,
            unverified_or_unknown_github_count=unverified_gh_cnt,
            swh_archived_total_count=swh_avail_total,
            swh_archived_accessible_count=swh_avail_acc,
            swh_archived_unavailable_count=swh_avail_unavail,
            swh_unavailable_count=swh_unavail_cnt,
            swh_unverified_or_not_checked_count=swh_unverified_cnt,
            unavailable_with_any_archive_evidence_count=unavail_with_evidence,
            unavailable_without_archive_evidence_count=unavail_without_evidence,
            accessible_percentage=acc_pct,
            unavailable_percentage_of_verified_github=unavail_verified_pct,
            unavailable_percentage_of_total=unavail_total_pct,
            swh_coverage_percentage_of_checked=swh_checked_pct,
            swh_coverage_percentage_among_unavailable=swh_unavail_pct,
            survivorship_loss_percentage_without_archives=unavail_verified_pct,
            bias_risk_level=risk_level,
            methodology_notes=methodology_notes,
            limitations=limitations,
            repositories=assessments,
        )


software_heritage_service = SoftwareHeritageService()
