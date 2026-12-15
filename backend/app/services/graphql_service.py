"""
GitHub GraphQL API Mining Service
Module: M0.2 – Mining Software Repositories: GitHub GraphQL

Implements reusable GraphQL client using GITHUB_TOKEN, collecting:
- Repository metadata
- Pull requests (including review records)
- Issues (genuine issues, separate from PRs)
- Commit activity
- Contributors
With cursor pagination, rate-limit node cost monitoring, and error resilience.
Outputs data directly compatible with existing REST mining schemas.
"""

import asyncio
import logging
import datetime
from typing import Dict, Any, Tuple, Optional, List, Set
import httpx

from ..config import settings
from ..utils.validators import parse_github_repo
from ..schemas.repository import RepositoryInfo
from ..schemas.mining import (
    CategoryCollectionStats,
    PullRequestRecord,
    IssueRecord,
    CommitRecord,
    ContributorRecord,
    RepositoryMiningData,
    APIBudgetDiagnostics,
    IncrementalSyncDiagnostics,
)
from ..schemas.graphql_mining import (
    GraphQLRateLimit,
    GraphQLMiningRequest,
    GraphQLMiningMetadata,
    GraphQLMiningResponse,
)
from .cache_service import cache_service
from .budget_service import budget_service
from .github_service import (
    extract_rate_limit_meta,
    MAX_RETRY_ATTEMPTS,
    MAX_RETRY_WAIT_SECONDS,
)
from .mining_service import mining_service, _parse_iso_datetime

logger = logging.getLogger("rip-graphql")

GRAPHQL_ENDPOINT = "https://api.github.com/graphql"
MAX_GRAPHQL_PAGES = 20


def _safe_response_headers(response: httpx.Response) -> Dict[str, Any]:
    """Safely extract HTTP headers without breaking on unconfigured test mocks."""
    raw_headers = getattr(response, "headers", None)
    if isinstance(raw_headers, (dict, httpx.Headers)):
        return raw_headers
    return {}

REPOSITORY_GRAPHQL_QUERY = """
query ($owner: String!, $name: String!, $prCursor: String, $issueCursor: String, $commitCursor: String) {
  rateLimit {
    cost
    remaining
    limit
    resetAt
  }
  repository(owner: $owner, name: $name) {
    databaseId
    name
    nameWithOwner
    description
    stargazerCount
    forkCount
    isArchived
    isFork
    parent {
      databaseId
      nameWithOwner
    }
    createdAt
    updatedAt
    primaryLanguage {
      name
    }
    licenseInfo {
      spdxId
      name
    }
    defaultBranchRef {
      name
      target {
        ... on Commit {
          history(first: 50, after: $commitCursor) {
            totalCount
            pageInfo {
              hasNextPage
              endCursor
            }
            nodes {
              oid
              messageHeadline
              committedDate
              author {
                name
                email
                user {
                  login
                }
              }
            }
          }
        }
      }
    }
    issues(first: 50, after: $issueCursor, orderBy: {field: CREATED_AT, direction: DESC}) {
      totalCount
      pageInfo {
        hasNextPage
        endCursor
      }
      nodes {
        number
        title
        state
        createdAt
        closedAt
        author {
          login
        }
        comments {
          totalCount
        }
        labels(first: 10) {
          nodes {
            name
          }
        }
      }
    }
    pullRequests(first: 50, after: $prCursor, orderBy: {field: CREATED_AT, direction: DESC}) {
      totalCount
      pageInfo {
        hasNextPage
        endCursor
      }
      nodes {
        number
        title
        state
        merged
        mergedAt
        createdAt
        closedAt
        isDraft
        author {
          login
        }
        comments {
          totalCount
        }
        reviews(first: 10) {
          totalCount
          nodes {
            state
            submittedAt
            author {
              login
            }
          }
        }
      }
    }
    mentionableUsers(first: 50) {
      totalCount
      nodes {
        login
        avatarUrl
      }
    }
  }
}
"""


class GitHubGraphQLService:
    """Service to mine GitHub repositories using GraphQL API v4."""

    def __init__(self):
        self.endpoint = GRAPHQL_ENDPOINT
        self.timeout = settings.REQUEST_TIMEOUT_SECONDS

    @property
    def token(self) -> Optional[str]:
        return settings.GITHUB_TOKEN

    def _get_headers(self) -> Dict[str, str]:
        headers = {
            "Accept": "application/vnd.github.v4+json",
            "User-Agent": "Repository-Intelligence-Platform/1.0",
        }
        token = (settings.GITHUB_TOKEN or "").strip()
        if token:
            headers["Authorization"] = f"Bearer {token}"
        return headers

    async def execute_query(
        self,
        query: str,
        variables: Dict[str, Any],
        client: Optional[httpx.AsyncClient] = None,
    ) -> Dict[str, Any]:
        """Executes a single GraphQL query with rate-limit, Retry-After, and error handling."""
        headers = self._get_headers()
        payload = {"query": query, "variables": variables}

        should_close = False
        if client is None:
            client = httpx.AsyncClient(timeout=self.timeout)
            should_close = True

        try:
            attempts = 0
            while attempts < MAX_RETRY_ATTEMPTS:
                attempts += 1
                try:
                    response = await client.post(self.endpoint, json=payload, headers=headers)
                except httpx.ConnectTimeout:
                    raise RuntimeError("Connection timed out while contacting GitHub GraphQL API.")
                except httpx.ConnectError as e:
                    raise RuntimeError(f"Network error connecting to GitHub GraphQL API: {str(e)}")
                except httpx.RequestError as e:
                    raise RuntimeError(f"HTTP request error calling GitHub GraphQL API: {str(e)}")

                resp_headers = _safe_response_headers(response)
                meta = extract_rate_limit_meta(resp_headers)
                resp_text = response.text if isinstance(getattr(response, "text", None), str) else ""
                is_rate_limit = response.status_code in (403, 429) and (
                    "rate limit" in resp_text.lower()
                    or meta["remaining"] == 0
                    or meta["retry_after"] is not None
                )

                if is_rate_limit:
                    reset_note = f" Resets at {meta['reset']} UTC." if meta.get("reset") else ""
                    retry_after = meta.get("retry_after")
                    if meta["remaining"] == 0:
                        raise RuntimeError(
                            f"GitHub GraphQL rate limit exceeded (HTTP {response.status_code}).{reset_note}"
                        )
                    wait_s = float(retry_after) if retry_after is not None else 1.0
                    if wait_s <= MAX_RETRY_WAIT_SECONDS and attempts < MAX_RETRY_ATTEMPTS:
                        await asyncio.sleep(wait_s)
                        continue
                    retry_note = f" Retry after {retry_after}s." if retry_after is not None else ""
                    raise RuntimeError(
                        f"GitHub GraphQL rate limit exceeded (HTTP {response.status_code}).{retry_note}{reset_note}"
                    )

                if response.status_code == 401:
                    raise RuntimeError(
                        "GitHub GraphQL authentication failed (HTTP 401). Check configured GITHUB_TOKEN."
                    )

                if response.status_code != 200:
                    raise RuntimeError(
                        f"GitHub GraphQL endpoint returned HTTP {response.status_code}: {resp_text[:200]}"
                    )

                data = response.json()
                if "errors" in data and not data.get("data"):
                    errors_list = data.get("errors") or []
                    error_msgs = "; ".join(e.get("message", "Unknown error") for e in errors_list)
                    has_rate_err = any(
                        (e.get("type") == "RATE_LIMITED") or ("rate limit" in (e.get("message") or "").lower())
                        for e in errors_list
                        if isinstance(e, dict)
                    )
                    if has_rate_err:
                        raise RuntimeError(f"GitHub GraphQL rate limit exceeded: {error_msgs}")
                    raise RuntimeError(f"GraphQL Query Failed: {error_msgs}")

                return data

            raise RuntimeError("GitHub GraphQL request exceeded maximum retry attempts.")
        finally:
            if should_close:
                await client.aclose()

    def _apply_page_records(
        self,
        repo_node: Dict[str, Any],
        owner: str,
        repo: str,
        now_iso: str,
        request: GraphQLMiningRequest,
        since_dt: Optional[datetime.datetime],
        state: Dict[str, Any],
    ) -> Tuple[bool, bool, bool]:
        """
        Extracts and deduplicates records from a single GraphQL page response,
        updating cursor state and returning `(need_prs, need_issues, need_commits)`.
        """
        if state["repo_info"] is None:
            state["repo_info"] = self._transform_repo_info(repo_node, owner, repo, now_iso)

        # 1. Pull Requests
        need_prs = state["need_prs"]
        if need_prs:
            pr_data = repo_node.get("pullRequests") or {}
            hit_pr_since = False
            for node in pr_data.get("nodes", []):
                pr_rec = self._transform_pr_node(node, owner, repo)
                if since_dt:
                    pr_dt = _parse_iso_datetime(pr_rec.created_at)
                    if pr_dt and pr_dt < since_dt:
                        hit_pr_since = True
                        continue
                if pr_rec.number not in state["seen_prs"] and len(state["all_prs"]) < request.max_prs:
                    state["seen_prs"].add(pr_rec.number)
                    state["all_prs"].append(pr_rec)

            pr_page_info = pr_data.get("pageInfo") or {}
            next_pr_cursor = pr_page_info.get("endCursor")
            raw_pr_has_next = bool(pr_page_info.get("hasNextPage")) and not hit_pr_since
            state["pr_has_more"] = raw_pr_has_next
            need_prs = (
                raw_pr_has_next
                and bool(next_pr_cursor)
                and next_pr_cursor != state["pr_cursor"]
                and len(state["all_prs"]) < request.max_prs
            )
            state["need_prs"] = need_prs
            if need_prs:
                state["pr_cursor"] = next_pr_cursor

        # 2. Issues
        need_issues = state["need_issues"]
        if need_issues:
            issue_data = repo_node.get("issues") or {}
            hit_issue_since = False
            for node in issue_data.get("nodes", []):
                issue_rec = self._transform_issue_node(node, owner, repo)
                if since_dt:
                    issue_dt = _parse_iso_datetime(issue_rec.created_at)
                    if issue_dt and issue_dt < since_dt:
                        hit_issue_since = True
                        continue
                if issue_rec.number not in state["seen_issues"] and len(state["all_issues"]) < request.max_issues:
                    state["seen_issues"].add(issue_rec.number)
                    state["all_issues"].append(issue_rec)

            issue_page_info = issue_data.get("pageInfo") or {}
            next_issue_cursor = issue_page_info.get("endCursor")
            raw_issue_has_next = bool(issue_page_info.get("hasNextPage")) and not hit_issue_since
            state["issue_has_more"] = raw_issue_has_next
            need_issues = (
                raw_issue_has_next
                and bool(next_issue_cursor)
                and next_issue_cursor != state["issue_cursor"]
                and len(state["all_issues"]) < request.max_issues
            )
            state["need_issues"] = need_issues
            if need_issues:
                state["issue_cursor"] = next_issue_cursor

        # 3. Commits
        need_commits = state["need_commits"]
        if need_commits:
            branch_ref = repo_node.get("defaultBranchRef") or {}
            target = branch_ref.get("target") or {}
            history = target.get("history") or {}
            commit_nodes = history.get("nodes", [])
            matched_on_page = 0
            for node in commit_nodes:
                commit_rec = self._transform_commit_node(node, owner, repo)
                if since_dt:
                    c_dt = _parse_iso_datetime(commit_rec.author_date or commit_rec.committer_date)
                    if c_dt and c_dt < since_dt:
                        continue
                matched_on_page += 1
                if commit_rec.sha and commit_rec.sha not in state["seen_commits"] and len(state["all_commits"]) < request.max_commits:
                    state["seen_commits"].add(commit_rec.sha)
                    state["all_commits"].append(commit_rec)

            all_commits_older = bool(since_dt) and len(commit_nodes) > 0 and matched_on_page == 0
            commit_page_info = history.get("pageInfo") or {}
            next_commit_cursor = commit_page_info.get("endCursor")
            raw_commit_has_next = bool(commit_page_info.get("hasNextPage")) and not all_commits_older
            state["commit_has_more"] = raw_commit_has_next
            need_commits = (
                raw_commit_has_next
                and bool(next_commit_cursor)
                and next_commit_cursor != state["commit_cursor"]
                and len(state["all_commits"]) < request.max_commits
                and not all_commits_older
            )
            state["need_commits"] = need_commits
            if need_commits:
                state["commit_cursor"] = next_commit_cursor

        # 4. Contributors (mentionableUsers, extracted once from page 1)
        if not state["contributors_collected"]:
            mention_nodes = (repo_node.get("mentionableUsers") or {}).get("nodes", [])
            for idx, user_node in enumerate(mention_nodes):
                login = user_node.get("login", "")
                if login and login not in state["seen_contributors"]:
                    state["seen_contributors"].add(login)
                    state["all_contributors"].append(
                        ContributorRecord(
                            id=idx + 1,
                            login=login,
                            avatar_url=user_node.get("avatarUrl"),
                            contributions_count=1,
                            html_url=f"https://github.com/{login}",
                        )
                    )
            state["contributors_collected"] = True

        return state["need_prs"], state["need_issues"], state["need_commits"]

    async def mine_repository(
        self,
        request: GraphQLMiningRequest,
        client: Optional[httpx.AsyncClient] = None,
    ) -> GraphQLMiningResponse:
        """
        Mines repository metadata, pull requests, issues, commits, and contributors
        using cursor-based GraphQL queries with caching, incremental collection, and API budget tracking.
        """
        owner, repo = parse_github_repo(request.url)
        full_name = f"{owner}/{repo}"
        now_iso = datetime.datetime.now(datetime.timezone.utc).isoformat()
        since_dt = _parse_iso_datetime(request.since) if request.since else None

        budget_tracker = budget_service.create_tracker(repositories_count=1)

        state: Dict[str, Any] = {
            "repo_info": None,
            "all_prs": [],
            "all_issues": [],
            "all_commits": [],
            "all_contributors": [],
            "seen_prs": set(),
            "seen_issues": set(),
            "seen_commits": set(),
            "seen_contributors": set(),
            "need_prs": True,
            "need_issues": True,
            "need_commits": True,
            "pr_has_more": False,
            "issue_has_more": False,
            "commit_has_more": False,
            "pr_cursor": None,
            "issue_cursor": None,
            "commit_cursor": None,
            "contributors_collected": False,
        }

        pages_fetched = 0
        total_cost = 0
        latest_rate_limit = GraphQLRateLimit(limit=5000, cost=1, remaining=5000, reset_at=now_iso)
        errors: List[str] = []
        warnings: List[str] = []
        from_cache = False
        raw_pages: List[Dict[str, Any]] = []

        cache_params = {
            "owner": owner,
            "name": repo,
            "max_prs": request.max_prs,
            "max_issues": request.max_issues,
            "max_commits": request.max_commits,
            "since": request.since,
        }
        cache_key = cache_service.generate_key("graphql", full_name, "repository", cache_params)

        if request.use_cache:
            try:
                cached_data = cache_service.get(cache_key)
                if cached_data is not None:
                    cached_payload, cached_rl = cached_data
                    raw_pages = cached_payload if isinstance(cached_payload, list) else [cached_payload]
                    from_cache = True
                    pages_fetched = len(raw_pages)
                    if cached_rl:
                        latest_rate_limit = GraphQLRateLimit(**cached_rl)
            except Exception as e:
                logger.warning("GraphQL cache retrieval error: %s", str(e))
                from_cache = False
                raw_pages = []

        if from_cache and raw_pages:
            try:
                for page_resp in raw_pages:
                    repo_node = (page_resp.get("data") or {}).get("repository")
                    if not repo_node:
                        raise ValueError(f"Repository '{owner}/{repo}' not found or inaccessible via GraphQL.")
                    self._apply_page_records(repo_node, owner, repo, now_iso, request, since_dt, state)
            except Exception as e:
                logger.error("GraphQL cached transformation error for %s/%s: %s", owner, repo, str(e))
                errors.append(str(e))
        elif not from_cache:
            try:
                while pages_fetched < MAX_GRAPHQL_PAGES and (
                    pages_fetched == 0 or state["need_prs"] or state["need_issues"] or state["need_commits"]
                ):
                    page_vars = {
                        "owner": owner,
                        "name": repo,
                        "prCursor": state["pr_cursor"] if state["need_prs"] else None,
                        "issueCursor": state["issue_cursor"] if state["need_issues"] else None,
                        "commitCursor": state["commit_cursor"] if state["need_commits"] else None,
                    }
                    page_resp = await self.execute_query(
                        query=REPOSITORY_GRAPHQL_QUERY,
                        variables=page_vars,
                        client=client,
                    )
                    pages_fetched += 1
                    raw_pages.append(page_resp)

                    rl_data = (page_resp.get("data") or {}).get("rateLimit")
                    if rl_data:
                        page_cost = int(rl_data.get("cost", 1) or 0)
                        total_cost += page_cost
                        latest_rate_limit = GraphQLRateLimit(
                            limit=rl_data.get("limit", 5000),
                            cost=total_cost,
                            remaining=rl_data.get("remaining", 5000),
                            reset_at=rl_data.get("resetAt"),
                        )

                    repo_node = (page_resp.get("data") or {}).get("repository")
                    if not repo_node:
                        raise ValueError(f"Repository '{owner}/{repo}' not found or inaccessible via GraphQL.")

                    more_prs, more_issues, more_commits = self._apply_page_records(
                        repo_node, owner, repo, now_iso, request, since_dt, state
                    )

                    if more_prs or more_issues or more_commits:
                        if latest_rate_limit.remaining is not None and latest_rate_limit.remaining <= 0:
                            warnings.append(
                                "GraphQL rate limit exhausted mid-pagination; returning partial results."
                            )
                            break
                        if pages_fetched >= MAX_GRAPHQL_PAGES:
                            warnings.append(
                                f"Reached maximum GraphQL pagination safety cap ({MAX_GRAPHQL_PAGES} pages)."
                            )
                            break

                if request.use_cache and raw_pages and not errors:
                    try:
                        cache_service.set(
                            cache_key,
                            (raw_pages, latest_rate_limit.model_dump()),
                        )
                    except Exception as e:
                        logger.warning("GraphQL cache store error: %s", str(e))

            except Exception as e:
                logger.error("GraphQL mining error for %s/%s: %s", owner, repo, str(e))
                errors.append(str(e))

        repo_info: Optional[RepositoryInfo] = state["repo_info"]
        all_prs: List[PullRequestRecord] = state["all_prs"]
        all_issues: List[IssueRecord] = state["all_issues"]
        all_commits: List[CommitRecord] = state["all_commits"]
        all_contributors: List[ContributorRecord] = state["all_contributors"]

        # Record API budget metrics
        budget_tracker.record_endpoint_call(
            endpoint_name="graphql",
            pages=pages_fetched,
            from_cache=from_cache,
            graphql_cost=latest_rate_limit.cost if not from_cache else 0,
        )
        budget_tracker.update_rate_limit(
            remaining=latest_rate_limit.remaining,
            limit=latest_rate_limit.limit,
            reset_str=latest_rate_limit.reset_at,
        )
        api_budget = budget_tracker.calculate_budget()

        # Handle incremental merge or baseline
        incoming_data = RepositoryMiningData(
            repository=repo_info,
            pull_requests=all_prs,
            issues=all_issues,
            commits=all_commits,
            contributors=all_contributors,
        )

        if request.existing_data is not None or request.since is not None:
            mining_data, sync_diag = mining_service.merge_mining_data(
                existing=request.existing_data,
                incoming=incoming_data,
                since_timestamp=request.since,
            )
        else:
            mining_data = incoming_data
            baseline_total = (
                (1 if repo_info else 0)
                + len(all_prs)
                + len(all_issues)
                + len(all_commits)
                + len(all_contributors)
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

        gql_categories: Dict[str, CategoryCollectionStats] = {
            "pull_requests": CategoryCollectionStats(
                records_count=len(all_prs),
                pages_fetched=pages_fetched,
                has_more=bool(state["pr_has_more"]),
                status="partial" if state["pr_has_more"] else ("error" if errors and repo_info is None else "success"),
                error_message=errors[0] if errors and repo_info is None else None,
            ),
            "issues": CategoryCollectionStats(
                records_count=len(all_issues),
                pages_fetched=pages_fetched,
                has_more=bool(state["issue_has_more"]),
                status="partial" if state["issue_has_more"] else ("error" if errors and repo_info is None else "success"),
                error_message=errors[0] if errors and repo_info is None else None,
            ),
            "commits": CategoryCollectionStats(
                records_count=len(all_commits),
                pages_fetched=pages_fetched,
                has_more=bool(state["commit_has_more"]),
                status="partial" if state["commit_has_more"] else ("error" if errors and repo_info is None else "success"),
                error_message=errors[0] if errors and repo_info is None else None,
            ),
            "contributors": CategoryCollectionStats(
                records_count=len(all_contributors),
                pages_fetched=1 if all_contributors else 0,
                has_more=False,
                status="error" if errors and repo_info is None else "success",
                error_message=errors[0] if errors and repo_info is None else None,
            ),
        }

        has_truncation = any(c.has_more for c in gql_categories.values())
        status_str = (
            "partial"
            if (has_truncation and repo_info is not None)
            else ("complete" if not errors and repo_info is not None else ("partial" if mining_data.pull_requests or mining_data.commits else "failed"))
        )
        metadata = GraphQLMiningMetadata(
            repository_full_name=full_name,
            collection_timestamp=now_iso,
            status=status_str,
            rate_limit=latest_rate_limit,
            pages_fetched=pages_fetched,
            api_budget=api_budget,
            incremental_sync=sync_diag,
            cache_hit=from_cache,
            cached_requests_avoided=pages_fetched if from_cache else 0,
            categories=gql_categories,
            errors=errors,
            warnings=warnings,
        )

        success = len(errors) == 0 and repo_info is not None
        if success:
            msg = "GraphQL repository mining completed successfully."
        else:
            primary_err = errors[0] if errors else "Repository not found or inaccessible via GraphQL."
            if "rate limit" in primary_err.lower() or "403" in primary_err or "401" in primary_err:
                msg = f"GraphQL Mining Error: {primary_err} (GitHub GraphQL requires authentication; please configure GITHUB_TOKEN in backend/.env, or switch to REST API mining)."
            else:
                msg = f"GraphQL Mining Error: {primary_err}"

        return GraphQLMiningResponse(
            success=success,
            message=msg,
            metadata=metadata,
            data=mining_data,
        )

    def _transform_repo_info(
        self, node: Dict[str, Any], owner: str, repo: str, now_iso: str
    ) -> RepositoryInfo:
        lic = node.get("licenseInfo") or {}
        lang = node.get("primaryLanguage") or {}
        branch = node.get("defaultBranchRef") or {}
        parent_node = node.get("parent") if isinstance(node.get("parent"), dict) else {}
        db_id = int(node["databaseId"]) if isinstance(node.get("databaseId"), int) else None
        parent_db_id = int(parent_node["databaseId"]) if isinstance(parent_node.get("databaseId"), int) else None
        is_fork_val = bool(node["isFork"]) if "isFork" in node and node.get("isFork") is not None else None
        return RepositoryInfo(
            name=node.get("name", repo),
            full_name=node.get("nameWithOwner", f"{owner}/{repo}"),
            description=node.get("description"),
            stars=node.get("stargazerCount", 0),
            forks=node.get("forkCount", 0),
            language=lang.get("name"),
            created_at=node.get("createdAt", now_iso),
            last_updated_at=node.get("updatedAt", now_iso),
            open_issues_count=node.get("issues", {}).get("totalCount", 0),
            default_branch=branch.get("name", "main"),
            is_archived=bool(node.get("isArchived", False)),
            license_name=lic.get("spdxId") or lic.get("name"),
            owner=owner,
            html_url=f"https://github.com/{node.get('nameWithOwner', f'{owner}/{repo}')}",
            fetched_at=now_iso,
            repository_id=db_id,
            is_fork=is_fork_val,
            parent_full_name=parent_node.get("nameWithOwner"),
            parent_id=parent_db_id,
        )

    def _transform_pr_node(self, node: Dict[str, Any], owner: str, repo: str) -> PullRequestRecord:
        author = node.get("author") or {}
        num = node.get("number", 0)
        return PullRequestRecord(
            id=num,
            number=num,
            title=node.get("title", ""),
            state=node.get("state", "CLOSED").lower(),
            is_merged=bool(node.get("merged", False)),
            created_at=node.get("createdAt", ""),
            closed_at=node.get("closedAt"),
            merged_at=node.get("mergedAt"),
            author_login=author.get("login"),
            draft=bool(node.get("isDraft", False)),
            html_url=f"https://github.com/{owner}/{repo}/pull/{num}",
            comments_count=node.get("comments", {}).get("totalCount", 0),
        )

    def _transform_issue_node(self, node: Dict[str, Any], owner: str, repo: str) -> IssueRecord:
        author = node.get("author") or {}
        num = node.get("number", 0)
        labels_nodes = node.get("labels", {}).get("nodes", [])
        labels = [l.get("name", "") for l in labels_nodes if l.get("name")]
        return IssueRecord(
            id=num,
            number=num,
            title=node.get("title", ""),
            state=node.get("state", "CLOSED").lower(),
            created_at=node.get("createdAt", ""),
            closed_at=node.get("closedAt"),
            author_login=author.get("login"),
            comments_count=node.get("comments", {}).get("totalCount", 0),
            labels=labels,
            html_url=f"https://github.com/{owner}/{repo}/issues/{num}",
        )

    def _transform_commit_node(self, node: Dict[str, Any], owner: str, repo: str) -> CommitRecord:
        author_dict = node.get("author") or {}
        user_dict = author_dict.get("user") or {}
        oid = node.get("oid", "")
        return CommitRecord(
            sha=oid,
            message=node.get("messageHeadline", ""),
            author_name=author_dict.get("name"),
            author_email=author_dict.get("email"),
            author_date=node.get("committedDate"),
            author_login=user_dict.get("login"),
            committer_date=node.get("committedDate"),
            html_url=f"https://github.com/{owner}/{repo}/commit/{oid}",
        )


graphql_service = GitHubGraphQLService()

