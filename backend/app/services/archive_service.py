"""
GH Archive Historical Event Ingestion Service
Module: M0.2 – GH Archive & Longitudinal Event Processing

Ingests and normalizes historical GitHub event streams from:
1. GH Archive hourly gzip JSON dumps (https://data.gharchive.org/{date}-{hour}.json.gz)
2. BigQuery public dataset exports (JSON lines format)

Processes:
- PushEvent
- PullRequestEvent
- IssuesEvent
- IssueCommentEvent
- PullRequestReviewEvent
- WatchEvent

Normalizes events, deduplicates by ID, filters by repo and date range,
and generates longitudinal timeline summaries to support M0.3 indicators
and M0.4 survival analysis without survivorship bias.
"""

import gzip
import io
import json
import logging
import datetime
from typing import Dict, Any, List, Optional, Tuple, Set
import httpx

from ..schemas.archive import (
    HistoricalEventType,
    HistoricalEventRecord,
    HistoricalTimelineSummary,
    MonthlyRepoActivityRecord,
    HistoricalReconstructionResult,
    GHArchiveIngestionRequest,
    GHArchiveIngestionResponse,
)
from ..schemas.mining import (
    RepositoryMiningData,
    PullRequestRecord,
    IssueRecord,
    CommitRecord,
    ContributorRecord,
)
from ..schemas.repository import RepositoryInfo

logger = logging.getLogger("rip-archive")

SUPPORTED_EVENT_TYPES: Set[str] = {e.value for e in HistoricalEventType}


def parse_iso_datetime(dt_str: Optional[Any], end_of_day_if_date_only: bool = False) -> Optional[datetime.datetime]:
    """Parse an ISO-8601 string or datetime into timezone-aware UTC datetime."""
    if dt_str is None:
        return None
    if isinstance(dt_str, datetime.datetime):
        dt = dt_str
        return dt.replace(tzinfo=datetime.timezone.utc) if dt.tzinfo is None else dt.astimezone(datetime.timezone.utc)
    if not isinstance(dt_str, str):
        return None
    raw = dt_str.strip()
    if not raw:
        return None
    try:
        is_date_only = len(raw) == 10 and raw[4] == "-" and raw[7] == "-"
        clean = raw.replace("Z", "+00:00")
        dt = datetime.datetime.fromisoformat(clean)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=datetime.timezone.utc)
        else:
            dt = dt.astimezone(datetime.timezone.utc)
        if end_of_day_if_date_only and is_date_only:
            dt = dt.replace(hour=23, minute=59, second=59, microsecond=999999)
        return dt
    except Exception:
        return None


def format_utc_iso(dt: datetime.datetime) -> str:
    """Serialize a UTC datetime consistently using Z suffix."""
    utc_dt = dt.astimezone(datetime.timezone.utc)
    if utc_dt.microsecond:
        return utc_dt.strftime("%Y-%m-%dT%H:%M:%S.%fZ")
    return utc_dt.strftime("%Y-%m-%dT%H:%M:%SZ")


def _safe_int(value: Any, default: Optional[int] = None) -> Optional[int]:
    if value is None or isinstance(value, bool):
        return default
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _safe_bool(value: Any) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        return value.strip().lower() in ("true", "1", "yes")
    return bool(value)


class GHArchiveService:
    """Service to ingest, filter, and normalize historical event streams."""

    def __init__(self):
        self.timeout = 30.0

    async def ingest_events(
        self,
        request: GHArchiveIngestionRequest,
        client: Optional[httpx.AsyncClient] = None,
    ) -> GHArchiveIngestionResponse:
        """
        Ingests events from provided JSON lines or fetches from GH Archive URLs.
        Filters by repository and date range, deduplicates by ID, and produces timeline metrics.
        """
        target_repo = request.repository_name.strip().lower()
        start_dt = parse_iso_datetime(request.start_date)
        end_dt = parse_iso_datetime(request.end_date, end_of_day_if_date_only=True)

        raw_records: List[Dict[str, Any]] = []
        warnings: List[str] = []

        # 1. Parse directly supplied JSONL (e.g. from BigQuery export or local file)
        if request.raw_events_jsonl:
            lines = request.raw_events_jsonl.splitlines()
            for line_idx, line in enumerate(lines):
                line = line.strip()
                if not line:
                    continue
                try:
                    obj = json.loads(line)
                    if isinstance(obj, dict):
                        raw_records.append(obj)
                    elif len(warnings) < 5:
                        warnings.append(f"Line {line_idx+1} ignored: JSON value is not an object.")
                except Exception as e:
                    if len(warnings) < 5:
                        warnings.append(f"Line {line_idx+1} malformed JSON: {str(e)[:100]}")

        # 2. Fetch from hourly GH Archive URLs if specified
        if request.hourly_archive_urls:
            should_close = False
            if client is None:
                client = httpx.AsyncClient(timeout=self.timeout)
                should_close = True
            try:
                for url in request.hourly_archive_urls:
                    try:
                        fetched = await self._fetch_and_decompress(url, client)
                        raw_records.extend(fetched)
                    except Exception as fe:
                        warnings.append(f"Failed to fetch archive URL '{url}': {str(fe)}")
            finally:
                if should_close:
                    await client.aclose()

        # 3. Filter, normalize to UTC, and deduplicate
        normalized_events, duplicates_dropped, invalid_dropped, norm_warnings = self.normalize_raw_events(
            raw_records=raw_records,
            target_repository=target_repo,
            start_dt=start_dt,
            end_dt=end_dt,
        )
        warnings.extend(norm_warnings)

        # 4. Generate longitudinal timeline summary & monthly aggregation
        timeline_summary = self._generate_timeline_summary(request.repository_name, normalized_events)
        monthly_activity = self.aggregate_monthly_activity(request.repository_name, normalized_events)

        return GHArchiveIngestionResponse(
            success=True,
            message="GH Archive historical events ingested and normalized successfully.",
            repository_name=request.repository_name,
            records_ingested=len(raw_records),
            unique_records_retained=len(normalized_events),
            duplicate_records_dropped=duplicates_dropped,
            invalid_records_dropped=invalid_dropped,
            timeline_summary=timeline_summary,
            monthly_activity=monthly_activity,
            events=normalized_events,
            warnings=warnings,
        )

    def normalize_raw_events(
        self,
        raw_records: List[Dict[str, Any]],
        target_repository: Optional[str] = None,
        start_dt: Optional[datetime.datetime] = None,
        end_dt: Optional[datetime.datetime] = None,
        allowed_event_types: Optional[Set[str]] = None,
    ) -> Tuple[List[HistoricalEventRecord], int, int, List[str]]:
        """
        Normalize raw GH Archive or BigQuery row dictionaries into deduplicated,
        UTC-sorted `HistoricalEventRecord` objects.
        Returns `(events, duplicates_dropped, invalid_dropped, warnings)`.
        """
        target_repo = (target_repository or "").strip().lower()
        allowed_types = allowed_event_types or SUPPORTED_EVENT_TYPES
        seen_ids: Set[str] = set()
        normalized_with_dt: List[Tuple[datetime.datetime, HistoricalEventRecord]] = []
        duplicates_dropped = 0
        invalid_dropped = 0
        warnings: List[str] = []

        for raw in raw_records:
            if not isinstance(raw, dict):
                invalid_dropped += 1
                continue

            repo_obj = raw.get("repo") or {}
            repository_obj = raw.get("repository") or {}
            repo_val = (
                raw.get("repo_name")
                or (repo_obj.get("name") if isinstance(repo_obj, dict) else None)
                or (repository_obj.get("full_name") if isinstance(repository_obj, dict) else None)
                or (repository_obj.get("name") if isinstance(repository_obj, dict) else None)
                or ""
            )
            repo_val = str(repo_val).strip().lower()
            if not repo_val:
                invalid_dropped += 1
                continue

            if target_repo and repo_val != target_repo:
                continue

            ev_type_str = raw.get("type")
            if not isinstance(ev_type_str, str) or ev_type_str not in allowed_types:
                if ev_type_str is None or ev_type_str == "":
                    invalid_dropped += 1
                continue

            created_dt = parse_iso_datetime(raw.get("created_at"))
            if not created_dt:
                invalid_dropped += 1
                continue

            if start_dt and created_dt < start_dt:
                continue
            if end_dt and created_dt > end_dt:
                continue

            created_utc = format_utc_iso(created_dt)
            raw_id = raw.get("id")
            if raw_id is not None and str(raw_id).strip() != "":
                ev_id = str(raw_id).strip()
            else:
                actor_hint = raw.get("actor_login") or (
                    (raw.get("actor") or {}).get("login") if isinstance(raw.get("actor"), dict) else "unknown"
                )
                ev_id = f"{repo_val}_{created_utc}_{ev_type_str}_{actor_hint}"

            if ev_id in seen_ids:
                duplicates_dropped += 1
                continue
            seen_ids.add(ev_id)

            normalized_record = self._normalize_event(raw, ev_type_str, repo_val, created_utc, ev_id=ev_id)
            normalized_with_dt.append((created_dt, normalized_record))

        normalized_with_dt.sort(key=lambda pair: (pair[0], pair[1].id))
        normalized_events = [pair[1] for pair in normalized_with_dt]

        if invalid_dropped > 0:
            warnings.append(
                f"Dropped {invalid_dropped} record(s) with invalid/missing timestamp, repository, or type."
            )

        return normalized_events, duplicates_dropped, invalid_dropped, warnings

    async def _fetch_and_decompress(self, url: str, client: httpx.AsyncClient) -> List[Dict[str, Any]]:
        """Fetches and gunzips hourly archive stream."""
        resp = await client.get(url)
        if resp.status_code == 404:
            raise RuntimeError("GH Archive hourly dump not found (HTTP 404).")
        if resp.status_code != 200:
            raise RuntimeError(f"GH Archive download returned HTTP {resp.status_code}.")

        content = resp.content
        # Check if gzipped
        if url.endswith(".gz") or content[:2] == b"\x1f\x8b":
            with gzip.GzipFile(fileobj=io.BytesIO(content)) as gz:
                decompressed = gz.read().decode("utf-8", errors="replace")
        else:
            decompressed = content.decode("utf-8", errors="replace")

        records: List[Dict[str, Any]] = []
        for line in decompressed.splitlines():
            line = line.strip()
            if line:
                try:
                    records.append(json.loads(line))
                except Exception:
                    pass
        return records

    def _normalize_event(
        self,
        raw: Dict[str, Any],
        ev_type_str: str,
        repo_name: str,
        created_at: str,
        ev_id: Optional[str] = None,
    ) -> HistoricalEventRecord:
        actor_dict = raw.get("actor") if isinstance(raw.get("actor"), dict) else {}
        actor_attr = raw.get("actor_attributes") if isinstance(raw.get("actor_attributes"), dict) else {}
        actor = (
            raw.get("actor_login")
            or actor_dict.get("login")
            or actor_attr.get("login")
            or "unknown"
        )

        raw_payload = raw.get("payload")
        if isinstance(raw_payload, str):
            try:
                parsed_payload = json.loads(raw_payload)
                payload = parsed_payload if isinstance(parsed_payload, dict) else {}
            except Exception:
                payload = {}
        elif isinstance(raw_payload, dict):
            payload = raw_payload
        else:
            payload = {}

        action = payload.get("action") or raw.get("payload_action")

        summary: Dict[str, Any] = {}
        if ev_type_str == "PushEvent":
            commits_list = payload.get("commits")
            fallback_len = len(commits_list) if isinstance(commits_list, list) else 0
            commits_count = _safe_int(
                payload.get("size") if payload.get("size") is not None else raw.get("push_size"),
                default=fallback_len,
            )
            summary["commits_count"] = commits_count if commits_count is not None else 0
            summary["head"] = payload.get("head") or raw.get("push_head")
        elif ev_type_str == "PullRequestEvent":
            pr = payload.get("pull_request") if isinstance(payload.get("pull_request"), dict) else {}
            summary["number"] = _safe_int(
                pr.get("number") or payload.get("number") or raw.get("pr_number") or raw.get("top_number")
            )
            merged_val = pr.get("merged") if "merged" in pr else raw.get("pr_merged")
            summary["merged"] = _safe_bool(merged_val)
            summary["state"] = pr.get("state") or raw.get("pr_state")
        elif ev_type_str == "IssuesEvent":
            issue = payload.get("issue") if isinstance(payload.get("issue"), dict) else {}
            summary["number"] = _safe_int(
                issue.get("number") or payload.get("number") or raw.get("issue_number") or raw.get("top_number")
            )
            summary["state"] = issue.get("state") or raw.get("issue_state")
        elif ev_type_str == "PullRequestReviewEvent":
            review = payload.get("review") if isinstance(payload.get("review"), dict) else {}
            summary["review_state"] = review.get("state")
        elif ev_type_str == "IssueCommentEvent":
            comment = payload.get("comment") if isinstance(payload.get("comment"), dict) else {}
            summary["comment_id"] = comment.get("id")

        return HistoricalEventRecord(
            id=ev_id or str(raw.get("id")),
            type=HistoricalEventType(ev_type_str),
            repository_name=repo_name,
            actor_login=str(actor),
            created_at=created_at,
            action=action,
            payload_summary=summary,
        )

    def _generate_timeline_summary(
        self, repo_name: str, events: List[HistoricalEventRecord]
    ) -> HistoricalTimelineSummary:
        if not events:
            return HistoricalTimelineSummary(
                repository_name=repo_name,
                first_event_at=None,
                last_event_at=None,
                total_events=0,
                event_type_counts={e.value: 0 for e in HistoricalEventType},
                unique_actors_count=0,
                monthly_activity_distribution={},
                is_dormant_last_12m=True,
            )

        type_counts: Dict[str, int] = {e.value: 0 for e in HistoricalEventType}
        monthly_dist: Dict[str, int] = {}
        actors: Set[str] = set()

        for ev in events:
            type_counts[ev.type.value] = type_counts.get(ev.type.value, 0) + 1
            actors.add(ev.actor_login)
            dt = parse_iso_datetime(ev.created_at)
            if dt:
                month_key = dt.strftime("%Y-%m")
                monthly_dist[month_key] = monthly_dist.get(month_key, 0) + 1

        first_at = events[0].created_at
        last_at = events[-1].created_at

        # Check dormancy in last 12 months of timeline
        last_dt = parse_iso_datetime(last_at)
        cutoff_dt = last_dt - datetime.timedelta(days=365) if last_dt else None

        active_maintenance_in_last_year = False
        if cutoff_dt:
            for ev in events:
                dt = parse_iso_datetime(ev.created_at)
                if dt and dt >= cutoff_dt:
                    if ev.type in (HistoricalEventType.PUSH, HistoricalEventType.PULL_REQUEST):
                        active_maintenance_in_last_year = True
                        break

        return HistoricalTimelineSummary(
            repository_name=repo_name,
            first_event_at=first_at,
            last_event_at=last_at,
            total_events=len(events),
            event_type_counts=type_counts,
            unique_actors_count=len(actors),
            monthly_activity_distribution=monthly_dist,
            is_dormant_last_12m=not active_maintenance_in_last_year,
        )

    def aggregate_monthly_activity(
        self, repository_name: str, events: List[HistoricalEventRecord]
    ) -> List[MonthlyRepoActivityRecord]:
        """Aggregate normalized historical events into sorted per-repository YYYY-MM buckets."""
        buckets: Dict[str, Dict[str, Any]] = {}

        for ev in events:
            dt = parse_iso_datetime(ev.created_at)
            if not dt:
                continue
            month_key = dt.strftime("%Y-%m")
            bucket = buckets.setdefault(
                month_key,
                {
                    "repository_name": repository_name,
                    "month": month_key,
                    "total_events": 0,
                    "push_events": 0,
                    "pull_request_events": 0,
                    "issues_events": 0,
                    "issue_comment_events": 0,
                    "pull_request_review_events": 0,
                    "watch_events": 0,
                    "commits_count": 0,
                    "prs_opened": 0,
                    "prs_merged": 0,
                    "issues_opened": 0,
                    "issues_closed": 0,
                    "actors": set(),
                },
            )
            bucket["total_events"] += 1
            if ev.actor_login and ev.actor_login != "unknown":
                bucket["actors"].add(ev.actor_login)

            if ev.type == HistoricalEventType.PUSH:
                bucket["push_events"] += 1
                bucket["commits_count"] += int(ev.payload_summary.get("commits_count") or 0)
            elif ev.type == HistoricalEventType.PULL_REQUEST:
                bucket["pull_request_events"] += 1
                if (ev.action or "").lower() == "opened":
                    bucket["prs_opened"] += 1
                if bool(ev.payload_summary.get("merged", False)):
                    bucket["prs_merged"] += 1
            elif ev.type == HistoricalEventType.ISSUES:
                bucket["issues_events"] += 1
                act = (ev.action or "").lower()
                if act == "opened":
                    bucket["issues_opened"] += 1
                elif act == "closed" or (ev.payload_summary.get("state") or "").lower() == "closed":
                    bucket["issues_closed"] += 1
            elif ev.type == HistoricalEventType.ISSUE_COMMENT:
                bucket["issue_comment_events"] += 1
            elif ev.type == HistoricalEventType.PULL_REQUEST_REVIEW:
                bucket["pull_request_review_events"] += 1
            elif ev.type == HistoricalEventType.WATCH:
                bucket["watch_events"] += 1

        records: List[MonthlyRepoActivityRecord] = []
        for month_key in sorted(buckets.keys()):
            b = buckets[month_key]
            actors_list = sorted(b["actors"])
            records.append(
                MonthlyRepoActivityRecord(
                    repository_name=b["repository_name"],
                    month=b["month"],
                    total_events=b["total_events"],
                    push_events=b["push_events"],
                    pull_request_events=b["pull_request_events"],
                    issues_events=b["issues_events"],
                    issue_comment_events=b["issue_comment_events"],
                    pull_request_review_events=b["pull_request_review_events"],
                    watch_events=b["watch_events"],
                    commits_count=b["commits_count"],
                    prs_opened=b["prs_opened"],
                    prs_merged=b["prs_merged"],
                    issues_opened=b["issues_opened"],
                    issues_closed=b["issues_closed"],
                    unique_actors_count=len(actors_list),
                    actors=actors_list,
                )
            )
        return records

    def reconstruct_activity_at(
        self,
        repository_name: str,
        events: List[HistoricalEventRecord],
        as_of: str,
    ) -> HistoricalReconstructionResult:
        """
        Reconstruct repository activity, monthly timeline, and M0.3-compatible PR/Issue/Commit
        state strictly up to historical cutoff time `t` (`as_of`), preventing survivorship leakage.
        """
        cutoff_dt = parse_iso_datetime(as_of, end_of_day_if_date_only=True)
        if not cutoff_dt:
            raise ValueError(f"Invalid historical cutoff timestamp '{as_of}'. Use YYYY-MM-DD or ISO-8601.")

        filtered_with_dt: List[Tuple[datetime.datetime, HistoricalEventRecord]] = []
        for ev in events:
            ev_dt = parse_iso_datetime(ev.created_at)
            if ev_dt and ev_dt <= cutoff_dt:
                filtered_with_dt.append((ev_dt, ev))

        filtered_with_dt.sort(key=lambda pair: (pair[0], pair[1].id))
        filtered_events = [pair[1] for pair in filtered_with_dt]

        pr_map: Dict[int, PullRequestRecord] = {}
        issue_map: Dict[int, IssueRecord] = {}
        commit_map: Dict[str, CommitRecord] = {}
        actors_seen: Dict[str, int] = {}

        for ev in filtered_events:
            actors_seen[ev.actor_login] = actors_seen.get(ev.actor_login, 0) + 1

            if ev.type == HistoricalEventType.PULL_REQUEST:
                pr_num = _safe_int(ev.payload_summary.get("number"))
                if pr_num is None:
                    pr_num = len(pr_map) + 1
                is_merged = bool(ev.payload_summary.get("merged", False))
                raw_state = (
                    ev.payload_summary.get("state")
                    or ("closed" if (is_merged or ev.action == "closed") else "open")
                ).lower()

                existing_pr = pr_map.get(pr_num)
                if existing_pr is None:
                    pr_map[pr_num] = PullRequestRecord(
                        id=pr_num,
                        number=pr_num,
                        title=f"Historical PR #{pr_num} from GH Archive",
                        state=raw_state,
                        is_merged=is_merged,
                        created_at=ev.created_at,
                        closed_at=ev.created_at if (raw_state == "closed" or is_merged) else None,
                        merged_at=ev.created_at if is_merged else None,
                        author_login=ev.actor_login,
                    )
                else:
                    existing_pr.state = raw_state
                    if is_merged:
                        existing_pr.is_merged = True
                        existing_pr.merged_at = ev.created_at
                    if raw_state == "closed" or is_merged:
                        existing_pr.closed_at = ev.created_at
                    elif raw_state == "open":
                        existing_pr.closed_at = None

            elif ev.type == HistoricalEventType.ISSUES:
                iss_num = _safe_int(ev.payload_summary.get("number"))
                if iss_num is None:
                    iss_num = len(issue_map) + 1
                raw_state = (
                    ev.payload_summary.get("state")
                    or ("closed" if ev.action == "closed" else "open")
                ).lower()

                existing_issue = issue_map.get(iss_num)
                if existing_issue is None:
                    issue_map[iss_num] = IssueRecord(
                        id=iss_num,
                        number=iss_num,
                        title=f"Historical Issue #{iss_num} from GH Archive",
                        state=raw_state,
                        created_at=ev.created_at,
                        closed_at=ev.created_at if raw_state == "closed" else None,
                        author_login=ev.actor_login,
                    )
                else:
                    existing_issue.state = raw_state
                    existing_issue.closed_at = ev.created_at if raw_state == "closed" else None

            elif ev.type == HistoricalEventType.PUSH:
                head_sha = ev.payload_summary.get("head") or f"push_{ev.id}"
                if head_sha not in commit_map:
                    commit_map[head_sha] = CommitRecord(
                        sha=str(head_sha),
                        message=f"Historical push ({ev.payload_summary.get('commits_count', 0)} commit(s))",
                        author_login=ev.actor_login,
                        author_date=ev.created_at,
                    )

        timeline_summary = self._generate_timeline_summary(repository_name, filtered_events)
        monthly_activity = self.aggregate_monthly_activity(repository_name, filtered_events)
        contributors = [
            ContributorRecord(id=idx + 1, login=login, contributions_count=count)
            for idx, (login, count) in enumerate(sorted(actors_seen.items()))
        ]

        cutoff_iso = format_utc_iso(cutoff_dt)
        owner = repository_name.split("/")[0] if "/" in repository_name else "unknown"
        repo_short = repository_name.split("/")[-1] if "/" in repository_name else repository_name
        issues_list = list(issue_map.values())
        repo_info = RepositoryInfo(
            name=repo_short,
            full_name=repository_name,
            stars=timeline_summary.event_type_counts.get(HistoricalEventType.WATCH.value, 0),
            forks=0,
            open_issues_count=len([i for i in issues_list if i.state == "open"]),
            default_branch="main",
            is_archived=False,
            created_at=timeline_summary.first_event_at or cutoff_iso,
            last_updated_at=timeline_summary.last_event_at or cutoff_iso,
            owner=owner,
            html_url=f"https://github.com/{repository_name}",
            license_name=None,
            fetched_at=cutoff_iso,
        )

        mining_data = RepositoryMiningData(
            repository=repo_info,
            pull_requests=list(pr_map.values()),
            issues=issues_list,
            commits=list(commit_map.values()),
            contributors=contributors,
        )

        return HistoricalReconstructionResult(
            repository_name=repository_name,
            as_of=cutoff_iso,
            events_included_count=len(filtered_events),
            timeline_summary=timeline_summary,
            monthly_activity=monthly_activity,
            mining_data=mining_data,
        )

    def to_mining_data(self, response: GHArchiveIngestionResponse) -> RepositoryMiningData:
        """
        Converts historical GH Archive events into a structured RepositoryMiningData container
        for direct compatibility with M0.3 indicators and M0.4 survival analysis.
        """
        prs: List[PullRequestRecord] = []
        issues: List[IssueRecord] = []
        commits: List[CommitRecord] = []
        actors_seen: Dict[str, int] = {}

        now_iso = datetime.datetime.now(datetime.timezone.utc).isoformat()
        repo_name = response.repository_name
        owner = repo_name.split("/")[0] if "/" in repo_name else "unknown"

        for ev in response.events:
            actors_seen[ev.actor_login] = actors_seen.get(ev.actor_login, 0) + 1

            if ev.type == HistoricalEventType.PULL_REQUEST:
                pr_num = ev.payload_summary.get("number", len(prs) + 1)
                is_merged = bool(ev.payload_summary.get("merged", False))
                state = ev.payload_summary.get("state", "closed" if is_merged else "open")
                prs.append(
                    PullRequestRecord(
                        id=pr_num,
                        number=pr_num,
                        title=f"Historical PR #{pr_num} from GH Archive",
                        state=state.lower(),
                        is_merged=is_merged,
                        created_at=ev.created_at,
                        closed_at=ev.created_at if state.lower() == "closed" or is_merged else None,
                        merged_at=ev.created_at if is_merged else None,
                        author_login=ev.actor_login,
                    )
                )
            elif ev.type == HistoricalEventType.ISSUES:
                iss_num = ev.payload_summary.get("number", len(issues) + 1)
                state = ev.payload_summary.get("state", "closed")
                issues.append(
                    IssueRecord(
                        id=iss_num,
                        number=iss_num,
                        title=f"Historical Issue #{iss_num} from GH Archive",
                        state=state.lower(),
                        created_at=ev.created_at,
                        closed_at=ev.created_at if state.lower() == "closed" else None,
                        author_login=ev.actor_login,
                    )
                )
            elif ev.type == HistoricalEventType.PUSH:
                head_sha = ev.payload_summary.get("head") or f"commit_{len(commits)}"
                commits.append(
                    CommitRecord(
                        sha=head_sha,
                        message="Historical commit from GH Archive",
                        author_login=ev.actor_login,
                        author_date=ev.created_at,
                    )
                )

        contributors: List[ContributorRecord] = [
            ContributorRecord(
                id=idx + 1,
                login=login,
                contributions_count=count,
            )
            for idx, (login, count) in enumerate(actors_seen.items())
        ]

        summary = response.timeline_summary
        repo_info = RepositoryInfo(
            name=repo_name.split("/")[-1] if "/" in repo_name else repo_name,
            full_name=repo_name,
            stars=summary.event_type_counts.get(HistoricalEventType.WATCH.value, 0),
            forks=summary.event_type_counts.get("ForkEvent", 0),
            open_issues_count=len([i for i in issues if i.state == "open"]),
            default_branch="main",
            is_archived=False,
            created_at=summary.first_event_at or now_iso,
            last_updated_at=summary.last_event_at or now_iso,
            owner=owner,
            html_url=f"https://github.com/{repo_name}",
            license_name="MIT",
            fetched_at=now_iso,
        )

        return RepositoryMiningData(
            repository=repo_info,
            pull_requests=prs,
            issues=issues,
            commits=commits,
            contributors=contributors,
        )



archive_service = GHArchiveService()

