"""
GitHub Repository Mining Service
Module: M0.2 – GitHub Repository Mining (REST API Collection Pipeline)

Extends basic repository metadata collection into a full repository mining pipeline.
Collects 5 core categories via official GitHub REST API:
1. Repository Metadata
2. Pull Requests (open, closed, and merged)
3. Issues (excluding pull requests)
4. Commits
5. Contributors

Implements multi-page pagination with Link header following, deduplication,
rate-limit monitoring, bounded retries, and fault-tolerant partial collection.
"""

import logging
import datetime
from typing import Dict, Any, List, Optional, Tuple, Set
import httpx

from ..config import settings
from ..schemas.mining import (
    PullRequestRecord,
    IssueRecord,
    CommitRecord,
    ContributorRecord,
    CategoryCollectionStats,
    RateLimitInfo,
    CollectionMetadata,
    RepositoryMiningData,
    RepositoryMiningRequest,
    RepositoryMiningResponse,
    MetricFieldCoverage,
    APIBudgetDiagnostics,
    IncrementalSyncDiagnostics,
)
from ..utils.validators import parse_github_repo
from .github_service import (
    github_service,
    GitHubAPIException,
    RepositoryNotFoundError,
    RateLimitExceededError,
    extract_rate_limit_meta,
)
from .metric_registry import metric_registry_service
from .cache_service import cache_service
from .budget_service import budget_service, APIBudgetTracker

logger = logging.getLogger("rip-mining")

ALL_CATEGORIES = ["metadata", "pull_requests", "issues", "commits", "contributors"]

# Endpoints this REST miner actually calls. Query-string variants are treated as the same path.
COLLECTED_API_PATHS = {
    "/repos/{owner}/{repo}",
    "/repos/{owner}/{repo}/pulls",
    "/repos/{owner}/{repo}/issues",
    "/repos/{owner}/{repo}/commits",
    "/repos/{owner}/{repo}/contributors",
}

# Maps GitHub payload field names (as listed in M0.1) to collected record attributes.
COLLECTED_PAYLOAD_FIELDS = {
    "state",
    "merged_at",
    "closed_at",
    "created_at",
    "number",
    "open_issues_count",
    "stargazers_count",
    "forks_count",
    "license",
    "id",
    "title",
    "updated_at",
    "sha",
    "login",
    "contributions",
}


def _normalize_endpoint(endpoint: str) -> str:
    path = endpoint.split("?")[0].strip()
    if not path.startswith("/"):
        path = "/" + path
    return path


def build_metric_coverage() -> List[MetricFieldCoverage]:
    """
    Compare M0.1 required_payload_fields / required_api_endpoints against this REST collector.
    Does not compute metric values.
    """
    coverage: List[MetricFieldCoverage] = []
    for metric in metric_registry_service.get_all_metrics():
        missing_endpoints = [
            ep for ep in metric.required_api_endpoints
            if _normalize_endpoint(ep) not in COLLECTED_API_PATHS
        ]
        missing_fields = [
            field for field in metric.required_payload_fields
            if field not in COLLECTED_PAYLOAD_FIELDS
        ]
        notes = None
        if missing_endpoints or missing_fields:
            notes = "Required GitHub REST fields or endpoints are not collected in M0.2."
        elif metric.metric_id in {"A4", "A7", "A8", "A8R", "C2"}:
            notes = (
                "Raw fields are collected, but completeness depends on pagination caps. "
                "Do not treat a truncated sample as a complete repository history."
            )
        coverage.append(
            MetricFieldCoverage(
                metric_id=metric.metric_id,
                metric_name=metric.metric_name,
                raw_data_available=not missing_endpoints and not missing_fields,
                missing_payload_fields=missing_fields,
                missing_api_endpoints=missing_endpoints,
                notes=notes,
            )
        )
    return coverage


def _rate_info_from_meta(meta: Dict[str, Any]) -> RateLimitInfo:
    return RateLimitInfo(
        remaining=meta.get("remaining"),
        limit=meta.get("limit"),
        reset_timestamp=meta.get("reset_timestamp"),
        reset_time_utc=(
            f"{meta['reset']} UTC" if meta.get("reset") else None
        ),
        used=meta.get("used"),
        retry_after_seconds=meta.get("retry_after"),
        authenticated=bool(meta.get("authenticated", bool(settings.GITHUB_TOKEN))),
    )


def _parse_iso_datetime(dt_str: Optional[str]) -> Optional[datetime.datetime]:
    """Parses ISO-8601 string to timezone-aware UTC datetime."""
    if not dt_str:
        return None
    try:
        clean = dt_str.replace("Z", "+00:00")
        dt = datetime.datetime.fromisoformat(clean)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=datetime.timezone.utc)
        return dt
    except Exception:
        return None


def _process_pr(
    item: Dict[str, Any],
    since_dt: Optional[datetime.datetime] = None,
) -> Tuple[Optional[PullRequestRecord], Any]:
    pr_id = item.get("id")
    if pr_id is None:
        return None, None

    # Filter out records older than since_dt for incremental sync
    if since_dt is not None:
        updated_str = item.get("updated_at") or item.get("created_at")
        updated_dt = _parse_iso_datetime(updated_str)
        if updated_dt and updated_dt < since_dt:
            return None, None

    user = item.get("user") or {}
    record = PullRequestRecord(
        id=pr_id,
        number=item.get("number", 0),
        title=item.get("title", ""),
        state=item.get("state", "open"),
        is_merged=item.get("merged_at") is not None,
        created_at=item.get("created_at", ""),
        updated_at=item.get("updated_at"),
        closed_at=item.get("closed_at"),
        merged_at=item.get("merged_at"),
        author_login=user.get("login") if isinstance(user, dict) else None,
        draft=bool(item.get("draft", False)),
        html_url=item.get("html_url"),
        comments_count=item.get("comments"),
    )
    return record, pr_id


def _process_issue(
    item: Dict[str, Any],
    since_dt: Optional[datetime.datetime] = None,
) -> Tuple[Optional[IssueRecord], Any]:
    # GitHub /issues returns pull requests as well; exclude those.
    if "pull_request" in item:
        return None, None
    issue_id = item.get("id")
    if issue_id is None:
        return None, None

    if since_dt is not None:
        updated_str = item.get("updated_at") or item.get("created_at")
        updated_dt = _parse_iso_datetime(updated_str)
        if updated_dt and updated_dt < since_dt:
            return None, None

    user = item.get("user") or {}
    label_names = [
        lbl.get("name") for lbl in item.get("labels", [])
        if isinstance(lbl, dict) and "name" in lbl
    ]
    record = IssueRecord(
        id=issue_id,
        number=item.get("number", 0),
        title=item.get("title", ""),
        state=item.get("state", "open"),
        created_at=item.get("created_at", ""),
        updated_at=item.get("updated_at"),
        closed_at=item.get("closed_at"),
        author_login=user.get("login") if isinstance(user, dict) else None,
        comments_count=item.get("comments", 0) or 0,
        labels=label_names,
        html_url=item.get("html_url"),
    )
    return record, issue_id


def _process_commit(
    item: Dict[str, Any],
    since_dt: Optional[datetime.datetime] = None,
) -> Tuple[Optional[CommitRecord], Any]:
    sha = item.get("sha")
    if not sha:
        return None, None
    commit_obj = item.get("commit", {}) or {}
    author_obj = commit_obj.get("author", {}) or {}
    committer_obj = commit_obj.get("committer", {}) or {}
    github_author = item.get("author") or {}

    if since_dt is not None:
        c_date_str = committer_obj.get("date") or author_obj.get("date")
        c_date = _parse_iso_datetime(c_date_str)
        if c_date and c_date < since_dt:
            return None, None

    raw_msg = commit_obj.get("message", "") or ""
    first_line = raw_msg.split("\n")[0]
    record = CommitRecord(
        sha=sha,
        message=first_line,
        author_name=author_obj.get("name"),
        author_email=author_obj.get("email"),
        author_date=author_obj.get("date"),
        author_login=github_author.get("login") if isinstance(github_author, dict) else None,
        committer_date=committer_obj.get("date"),
        html_url=item.get("html_url"),
    )
    return record, sha


def _process_contributor(
    item: Dict[str, Any],
    since_dt: Optional[datetime.datetime] = None,
) -> Tuple[Optional[ContributorRecord], Any]:
    c_id = item.get("id")
    login = item.get("login")
    if c_id is None or not login:
        return None, None
    record = ContributorRecord(
        id=c_id,
        login=login,
        avatar_url=item.get("avatar_url"),
        contributions_count=item.get("contributions", 0) or 0,
        html_url=item.get("html_url"),
        user_type=item.get("type", "User") or "User",
    )
    return record, c_id


class RepositoryMiningService:
    """Service orchestrating multi-category repository mining with pagination and rate-limit safety."""

    def __init__(self):
        self.base_url = settings.GITHUB_API_BASE_URL.rstrip("/")
        self.timeout = settings.REQUEST_TIMEOUT_SECONDS

    def _dedupe(self, raw_items: List[Any], process_fn, **kwargs) -> List[Any]:
        unique: List[Any] = []
        seen: Set[Any] = set()
        for raw_item in raw_items:
            if not isinstance(raw_item, dict):
                continue
            processed, key = process_fn(raw_item, **kwargs)
            if processed is None or key is None:
                continue
            if key in seen:
                continue
            seen.add(key)
            unique.append(processed)
        return unique

    def merge_mining_data(
        self,
        existing: Optional[RepositoryMiningData],
        incoming: RepositoryMiningData,
        since_timestamp: Optional[str] = None,
    ) -> Tuple[RepositoryMiningData, IncrementalSyncDiagnostics]:
        """
        Merges incoming records into existing records without duplicates.
        Updates changed items (e.g. issues/PRs), appends new items, and retains existing unchanged data.
        """
        if existing is None:
            total = (
                (1 if incoming.repository else 0)
                + len(incoming.pull_requests)
                + len(incoming.issues)
                + len(incoming.commits)
                + len(incoming.contributors)
            )
            diag = IncrementalSyncDiagnostics(
                is_incremental=bool(since_timestamp),
                since_timestamp=since_timestamp,
                last_synced_at=None,
                records_added=total,
                records_updated=0,
                records_retained=0,
                total_records=total,
            )
            return incoming, diag

        # 1. Repository Metadata: incoming fresh snapshot overrides existing
        merged_repo = incoming.repository or existing.repository

        # 2. Pull Requests (keyed by PR number)
        pr_map: Dict[int, PullRequestRecord] = {pr.number: pr for pr in existing.pull_requests}
        initial_pr_count = len(pr_map)
        updated_prs = 0
        added_prs = 0
        for pr in incoming.pull_requests:
            if pr.number in pr_map:
                pr_map[pr.number] = pr
                updated_prs += 1
            else:
                pr_map[pr.number] = pr
                added_prs += 1
        retained_prs = initial_pr_count - updated_prs
        merged_prs = sorted(pr_map.values(), key=lambda p: p.created_at, reverse=True)

        # 3. Issues (keyed by issue number)
        issue_map: Dict[int, IssueRecord] = {i.number: i for i in existing.issues}
        initial_issue_count = len(issue_map)
        updated_issues = 0
        added_issues = 0
        for issue in incoming.issues:
            if issue.number in issue_map:
                issue_map[issue.number] = issue
                updated_issues += 1
            else:
                issue_map[issue.number] = issue
                added_issues += 1
        retained_issues = initial_issue_count - updated_issues
        merged_issues = sorted(issue_map.values(), key=lambda i: i.created_at, reverse=True)

        # 4. Commits (keyed by commit SHA)
        commit_map: Dict[str, CommitRecord] = {c.sha: c for c in existing.commits}
        added_commits = 0
        for c in incoming.commits:
            if c.sha not in commit_map:
                commit_map[c.sha] = c
                added_commits += 1
        retained_commits = len(existing.commits)
        merged_commits = list(commit_map.values())

        # 5. Contributors (keyed by login)
        contrib_map: Dict[str, ContributorRecord] = {c.login: c for c in existing.contributors}
        initial_contrib_count = len(contrib_map)
        updated_contribs = 0
        added_contribs = 0
        for c in incoming.contributors:
            if c.login in contrib_map:
                contrib_map[c.login] = c
                updated_contribs += 1
            else:
                contrib_map[c.login] = c
                added_contribs += 1
        retained_contribs = initial_contrib_count - updated_contribs
        merged_contribs = sorted(contrib_map.values(), key=lambda c: c.contributions_count, reverse=True)

        records_added = added_prs + added_issues + added_commits + added_contribs
        records_updated = updated_prs + updated_issues + updated_contribs
        records_retained = retained_prs + retained_issues + retained_commits + retained_contribs

        total_records = (
            (1 if merged_repo else 0)
            + len(merged_prs)
            + len(merged_issues)
            + len(merged_commits)
            + len(merged_contribs)
        )

        merged_data = RepositoryMiningData(
            repository=merged_repo,
            pull_requests=merged_prs,
            issues=merged_issues,
            commits=merged_commits,
            contributors=merged_contribs,
        )

        diag = IncrementalSyncDiagnostics(
            is_incremental=True,
            since_timestamp=since_timestamp,
            last_synced_at=existing.repository.fetched_at if existing.repository else None,
            records_added=records_added,
            records_updated=records_updated,
            records_retained=records_retained,
            total_records=total_records,
        )

        return merged_data, diag

    async def _collect_category(
        self,
        *,
        client: httpx.AsyncClient,
        owner: str,
        repo: str,
        cat_name: str,
        endpoint_url: str,
        params: Dict[str, Any],
        process_fn,
        request: RepositoryMiningRequest,
        rate_info: RateLimitInfo,
        budget_tracker: APIBudgetTracker,
        warnings: List[str],
        errors: List[str],
        process_kwargs: Optional[Dict[str, Any]] = None,
    ) -> Tuple[List[Any], CategoryCollectionStats, RateLimitInfo]:
        if rate_info.remaining is not None and rate_info.remaining <= 0:
            msg = f"Skipped '{cat_name}' because the GitHub rate limit is exhausted."
            warnings.append(msg)
            return [], CategoryCollectionStats(
                records_count=0,
                pages_fetched=0,
                has_more=True,
                status="skipped",
                error_message=msg,
            ), rate_info

        raw_items, diag = await github_service.fetch_paginated(
            endpoint_url,
            client=client,
            params=params,
            per_page=request.per_page,
            max_pages=request.max_pages_per_category,
            owner=owner,
            repo=repo,
            use_cache=request.use_cache,
        )
        if diag.get("rate_limit"):
            rate_info = _rate_info_from_meta(diag["rate_limit"])
        for warning in diag.get("warnings") or []:
            warnings.append(f"{cat_name}: {warning}")
        if diag.get("error_message"):
            errors.append(f"{cat_name}: {diag['error_message']}")

        is_from_cache = bool(diag.get("from_cache", False))
        budget_tracker.record_endpoint_call(
            endpoint_name=cat_name,
            pages=diag.get("pages_fetched", 1),
            from_cache=is_from_cache,
        )

        records = self._dedupe(raw_items, process_fn, **(process_kwargs or {}))
        return records, CategoryCollectionStats(
            records_count=len(records),
            pages_fetched=diag.get("pages_fetched", 0),
            has_more=bool(diag.get("has_more")),
            status=diag.get("status", "success"),
            error_message=diag.get("error_message"),
        ), rate_info

    async def mine_repository(
        self,
        request: RepositoryMiningRequest,
        client: Optional[httpx.AsyncClient] = None,
    ) -> RepositoryMiningResponse:
        owner, repo = parse_github_repo(request.url)
        full_name = f"{owner}/{repo}"
        collection_start = datetime.datetime.now(datetime.timezone.utc).isoformat()

        requested = request.categories or list(ALL_CATEGORIES)
        unknown = [c for c in requested if c not in ALL_CATEGORIES]
        categories_to_run = [c for c in requested if c in ALL_CATEGORIES]

        rate_info = RateLimitInfo(authenticated=bool(settings.GITHUB_TOKEN))
        categories_stats: Dict[str, CategoryCollectionStats] = {}
        errors: List[str] = []
        warnings: List[str] = []
        if unknown:
            warnings.append(f"Ignored unknown categories: {unknown}")

        # Initialize budget tracker for this repository run
        budget_tracker = budget_service.create_tracker(repositories_count=1)

        repo_metadata = None
        mined_prs: List[PullRequestRecord] = []
        mined_issues: List[IssueRecord] = []
        mined_commits: List[CommitRecord] = []
        mined_contributors: List[ContributorRecord] = []

        async def _run_mining(http_client: httpx.AsyncClient):
            nonlocal rate_info, repo_metadata, mined_prs, mined_issues, mined_commits, mined_contributors

            if "metadata" in categories_to_run:
                meta_key = cache_service.generate_key("rest", full_name, "metadata")
                cached_meta = cache_service.get(meta_key) if request.use_cache else None

                if cached_meta is not None:
                    raw_meta, rate_meta = cached_meta
                    repo_metadata = github_service._transform_to_repository_info(raw_meta)
                    rate_info = _rate_info_from_meta(rate_meta)
                    categories_stats["metadata"] = CategoryCollectionStats(
                        records_count=1,
                        pages_fetched=1,
                        has_more=False,
                        status="success",
                    )
                    budget_tracker.record_endpoint_call("metadata", pages=1, from_cache=True)
                else:
                    try:
                        meta_url = f"{self.base_url}/repos/{owner}/{repo}"
                        resp = await github_service.github_get(
                            meta_url,
                            client=http_client,
                            owner=owner,
                            repo=repo,
                        )
                        rate_meta = extract_rate_limit_meta(resp.headers)
                        rate_info = _rate_info_from_meta(rate_meta)
                        if resp.status_code != 200:
                            raise GitHubAPIException(
                                message=f"GitHub metadata request returned HTTP {resp.status_code}.",
                                status_code=resp.status_code,
                                details=(resp.text or "")[:200],
                            )
                        raw_meta = resp.json()
                        repo_metadata = github_service._transform_to_repository_info(raw_meta)
                        if request.use_cache and resp.status_code == 200:
                            cache_service.set(meta_key, (raw_meta, rate_meta))
                        categories_stats["metadata"] = CategoryCollectionStats(
                            records_count=1,
                            pages_fetched=1,
                            has_more=False,
                            status="success",
                        )
                        budget_tracker.record_endpoint_call("metadata", pages=1, from_cache=False)
                    except (RepositoryNotFoundError, RateLimitExceededError):
                        raise
                    except GitHubAPIException as ge:
                        logger.error("Metadata collection failed for %s: %s", full_name, ge.message)
                        categories_stats["metadata"] = CategoryCollectionStats(
                            records_count=0,
                            pages_fetched=1,
                            has_more=False,
                            status="error",
                            error_message=ge.message,
                        )
                        errors.append(f"Metadata collection failed: {ge.message}")
                    except Exception as e:
                        logger.error("Metadata collection failed for %s: %s", full_name, str(e))
                        categories_stats["metadata"] = CategoryCollectionStats(
                            records_count=0,
                            pages_fetched=1,
                            has_more=False,
                            status="error",
                            error_message=str(e),
                        )
                        errors.append(f"Metadata collection failed: {str(e)}")

            if rate_info.remaining is not None and rate_info.remaining <= 0:
                warnings.append(
                    "GitHub rate limit exhausted after metadata. Remaining categories were not collected."
                )
                for cat in categories_to_run:
                    if cat != "metadata" and cat not in categories_stats:
                        categories_stats[cat] = CategoryCollectionStats(
                            records_count=0,
                            pages_fetched=0,
                            has_more=True,
                            status="skipped",
                            error_message="Rate limit exhausted",
                        )
                return

            since_dt = _parse_iso_datetime(request.since) if request.since else None

            if "pull_requests" in categories_to_run:
                pr_params: Dict[str, Any] = {"state": "all", "sort": "created", "direction": "desc"}
                if since_dt:
                    pr_params["sort"] = "updated"

                mined_prs, pr_stat, rate_info = await self._collect_category(
                    client=http_client,
                    owner=owner,
                    repo=repo,
                    cat_name="pull_requests",
                    endpoint_url=f"{self.base_url}/repos/{owner}/{repo}/pulls",
                    params=pr_params,
                    process_fn=_process_pr,
                    request=request,
                    rate_info=rate_info,
                    budget_tracker=budget_tracker,
                    warnings=warnings,
                    errors=errors,
                    process_kwargs={"since_dt": since_dt} if since_dt else None,
                )
                categories_stats["pull_requests"] = pr_stat

            if "issues" in categories_to_run:
                issue_params: Dict[str, Any] = {"state": "all", "sort": "created", "direction": "desc"}
                if request.since:
                    issue_params["since"] = request.since
                    issue_params["sort"] = "updated"

                mined_issues, issue_stat, rate_info = await self._collect_category(
                    client=http_client,
                    owner=owner,
                    repo=repo,
                    cat_name="issues",
                    endpoint_url=f"{self.base_url}/repos/{owner}/{repo}/issues",
                    params=issue_params,
                    process_fn=_process_issue,
                    request=request,
                    rate_info=rate_info,
                    budget_tracker=budget_tracker,
                    warnings=warnings,
                    errors=errors,
                    process_kwargs={"since_dt": since_dt} if since_dt else None,
                )
                categories_stats["issues"] = issue_stat

            if "commits" in categories_to_run:
                commit_params: Dict[str, Any] = {}
                if request.since:
                    commit_params["since"] = request.since

                mined_commits, commit_stat, rate_info = await self._collect_category(
                    client=http_client,
                    owner=owner,
                    repo=repo,
                    cat_name="commits",
                    endpoint_url=f"{self.base_url}/repos/{owner}/{repo}/commits",
                    params=commit_params,
                    process_fn=_process_commit,
                    request=request,
                    rate_info=rate_info,
                    budget_tracker=budget_tracker,
                    warnings=warnings,
                    errors=errors,
                    process_kwargs={"since_dt": since_dt} if since_dt else None,
                )
                categories_stats["commits"] = commit_stat

            if "contributors" in categories_to_run:
                mined_contributors, contrib_stat, rate_info = await self._collect_category(
                    client=http_client,
                    owner=owner,
                    repo=repo,
                    cat_name="contributors",
                    endpoint_url=f"{self.base_url}/repos/{owner}/{repo}/contributors",
                    params={"anon": "false"},
                    process_fn=_process_contributor,
                    request=request,
                    rate_info=rate_info,
                    budget_tracker=budget_tracker,
                    warnings=warnings,
                    errors=errors,
                )
                categories_stats["contributors"] = contrib_stat

        if client:
            await _run_mining(client)
        else:
            async with httpx.AsyncClient(timeout=self.timeout) as http_client:
                await _run_mining(http_client)

        incoming_data = RepositoryMiningData(
            repository=repo_metadata,
            pull_requests=mined_prs,
            issues=mined_issues,
            commits=mined_commits,
            contributors=mined_contributors,
        )

        # Handle incremental merge or full baseline
        if request.existing_data is not None or request.since is not None:
            mining_data, sync_diag = self.merge_mining_data(
                existing=request.existing_data,
                incoming=incoming_data,
                since_timestamp=request.since,
            )
        else:
            mining_data = incoming_data
            baseline_total = (
                (1 if repo_metadata else 0)
                + len(mined_prs)
                + len(mined_issues)
                + len(mined_commits)
                + len(mined_contributors)
            )
            sync_diag = IncrementalSyncDiagnostics(
                is_incremental=False,
                since_timestamp=None,
                last_synced_at=None,
                records_added=baseline_total,
                records_updated=0,
                records_retained=0,
                total_records=baseline_total,
            )

        pages_fetched_total = sum(stat.pages_fetched for stat in categories_stats.values())
        has_any_more = any(stat.has_more for stat in categories_stats.values())
        has_any_error = any(stat.status == "error" for stat in categories_stats.values()) or bool(errors)
        has_skipped = any(stat.status == "skipped" for stat in categories_stats.values())
        has_partial_category = any(stat.status == "partial" for stat in categories_stats.values())

        if has_any_error and sync_diag.total_records == 0:
            overall_status = "failed"
            is_complete = False
        elif has_any_more or has_any_error or has_skipped or has_partial_category:
            overall_status = "partial"
            is_complete = False
        else:
            overall_status = "complete"
            is_complete = True

        # Calculate final API budget diagnostics
        budget_tracker.update_rate_limit(
            remaining=rate_info.remaining,
            limit=rate_info.limit,
            reset_str=rate_info.reset_time_utc,
        )
        api_budget = budget_tracker.calculate_budget()

        metadata = CollectionMetadata(
            repository_full_name=full_name,
            collection_timestamp=collection_start,
            status=overall_status,
            is_complete=is_complete,
            categories=categories_stats,
            total_records_collected=sync_diag.total_records,
            pages_fetched_total=pages_fetched_total,
            rate_limit=rate_info,
            api_budget=api_budget,
            incremental_sync=sync_diag,
            cache_hit=(api_budget.cached_requests_avoided > 0),
            cached_requests_avoided=api_budget.cached_requests_avoided,
            errors=errors,
            warnings=warnings,
            metric_coverage=build_metric_coverage(),
        )

        return RepositoryMiningResponse(
            success=overall_status != "failed",
            message=(
                f"Repository mining {overall_status}: collected {len(mining_data.pull_requests)} PRs, "
                f"{len(mining_data.issues)} issues, {len(mining_data.commits)} commits, "
                f"{len(mining_data.contributors)} contributors."
            ),
            metadata=metadata,
            data=mining_data,
        )


mining_service = RepositoryMiningService()
