"""
External Data Enrichment Service
Module: M2.3 – External Data Enrichment

Integrates three key-free external repository intelligence APIs:
1. OpenSSF Scorecard REST API (security hygiene checks & overall score)
2. Google deps.dev API v3 (repository-to-package mapping, versions, dependent counts)
3. ecosyste.ms Packages API (package metadata, release timelines, adoption/downloads)

Guarantees:
- Never modifies existing M0.1 metric definitions or M0.3 RHI calculations.
- Keeps missing, unavailable, and not-applicable fields distinct (`None` + explicit status, never coerced to 0).
- Prevents duplicate checks, package versions, and repo-to-package mappings.
- Uses existing thread-safe `cache_service` with configurable TTL and bounded Retry-After rate-limit handling.
- Never attaches GitHub tokens to third-party APIs and never leaks credentials or contact emails in outputs.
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
from ..schemas.enrichment import (
    DataAvailabilityStatus,
    DepsDevPackageRecord,
    DepsDevResult,
    DepsDevVersionRecord,
    EcosystemsPackageRecord,
    EcosystemsResult,
    ExternalEnrichmentBundle,
    ExternalEnrichmentRequest,
    ExternalEnrichmentResponse,
    OpenSSFScorecardResult,
    PackageHint,
    PackageMappingRecord,
    ScorecardCheckRecord,
)
from ..utils.validators import parse_github_repo
from .cache_service import cache_service

logger = logging.getLogger("rip-enrichment")

MAX_EXTERNAL_RETRIES = 2
MAX_RETRY_WAIT_SECONDS = 5.0

SYSTEM_TO_ECOSYSTEMS_REGISTRY: Dict[str, str] = {
    "PYPI": "pypi.org",
    "NPM": "npmjs.org",
    "CARGO": "crates.io",
    "GO": "proxy.golang.org",
    "MAVEN": "repo1.maven.org",
    "NUGET": "nuget.org",
    "RUBYGEMS": "rubygems.org",
}

ECOSYSTEM_ALIAS_TO_SYSTEM: Dict[str, str] = {
    "pypi": "PYPI",
    "pypi.org": "PYPI",
    "npm": "NPM",
    "npmjs": "NPM",
    "npmjs.org": "NPM",
    "cargo": "CARGO",
    "crates": "CARGO",
    "crates.io": "CARGO",
    "go": "GO",
    "golang": "GO",
    "proxy.golang.org": "GO",
    "maven": "MAVEN",
    "repo1.maven.org": "MAVEN",
    "nuget": "NUGET",
    "nuget.org": "NUGET",
    "rubygems": "RUBYGEMS",
    "rubygems.org": "RUBYGEMS",
}


def _utc_now_iso() -> str:
    return datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _safe_int(value: Any) -> Optional[int]:
    if value is None or isinstance(value, bool):
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _safe_float(value: Any) -> Optional[float]:
    if value is None or isinstance(value, bool):
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _safe_headers(response: httpx.Response) -> Dict[str, Any]:
    raw = getattr(response, "headers", None)
    if isinstance(raw, (dict, httpx.Headers)):
        return raw
    return {}


def _normalize_system_name(raw_system: Optional[str]) -> str:
    cleaned = (raw_system or "unknown").strip().lower()
    return ECOSYSTEM_ALIAS_TO_SYSTEM.get(cleaned, (raw_system or "UNKNOWN").strip().upper())


class ExternalEnrichmentService:
    """Service coordinating M2.3 external repository and package enrichment."""

    def __init__(self, storage_dir: Optional[str] = None):
        self.timeout = settings.REQUEST_TIMEOUT_SECONDS
        self.storage_dir = storage_dir or settings.EXTERNAL_ENRICHMENT_DIR

    def _get_storage_root(self) -> Path:
        root = Path(self.storage_dir).resolve()
        root.mkdir(parents=True, exist_ok=True)
        return root

    def _build_headers(self, include_polite_contact: bool = False) -> Dict[str, str]:
        ua = "Repository-Intelligence-Platform/1.0"
        if include_polite_contact and settings.ECOSYSTEMS_MAILTO:
            ua = f"{ua} (mailto:{settings.ECOSYSTEMS_MAILTO})"
        return {
            "Accept": "application/json",
            "User-Agent": ua,
        }

    async def _safe_get_json(
        self,
        client: httpx.AsyncClient,
        url: str,
        *,
        params: Optional[Dict[str, Any]] = None,
        include_polite_contact: bool = False,
        source_label: str,
    ) -> Tuple[Optional[Any], int, Optional[str]]:
        """
        Executes a rate-limit-aware HTTP GET request returning `(json_data, status_code, error_message)`.
        Returns `(None, 404, None)` for HTTP 404 without treating missing external records as crashes.
        """
        headers = self._build_headers(include_polite_contact=include_polite_contact)
        attempts = 0
        while attempts < MAX_EXTERNAL_RETRIES:
            attempts += 1
            try:
                response = await client.get(url, params=params, headers=headers, follow_redirects=True)
            except httpx.ConnectTimeout:
                return None, 0, f"{source_label} request timed out."
            except httpx.RequestError as exc:
                return None, 0, f"{source_label} network error: {str(exc)}"

            status_code = response.status_code
            if status_code == 404:
                return None, 404, None

            if status_code in (429, 503):
                resp_headers = _safe_headers(response)
                retry_raw = resp_headers.get("retry-after") or resp_headers.get("Retry-After")
                retry_after = _safe_int(retry_raw)
                wait_s = float(retry_after) if retry_after is not None else 1.0
                if attempts < MAX_EXTERNAL_RETRIES and 0 <= wait_s <= MAX_RETRY_WAIT_SECONDS:
                    await asyncio.sleep(wait_s)
                    continue
                retry_msg = f" Retry-After: {retry_after}s." if retry_after is not None else ""
                return None, status_code, f"{source_label} rate limit or service unavailable (HTTP {status_code}).{retry_msg}"

            if status_code != 200:
                return None, status_code, f"{source_label} returned HTTP {status_code}."

            try:
                payload = response.json()
                return payload, 200, None
            except Exception as exc:
                return None, 200, f"{source_label} returned invalid JSON: {str(exc)}"

        return None, 0, f"{source_label} exceeded maximum retry attempts."

    # ------------------------------------------------------------------
    # STEP 2: OpenSSF Scorecard API
    # ------------------------------------------------------------------

    async def fetch_scorecard(
        self,
        owner: str,
        repo: str,
        *,
        client: Optional[httpx.AsyncClient] = None,
        use_cache: bool = True,
    ) -> OpenSSFScorecardResult:
        """Retrieve OpenSSF Scorecard overall & check-level scores for a GitHub repository."""
        canonical_repo = f"{owner}/{repo}".lower()
        now_iso = _utc_now_iso()
        url = f"{settings.SCORECARD_API_BASE_URL}/projects/github.com/{quote(owner, safe='')}/{quote(repo, safe='')}"
        cache_key = cache_service.generate_key("scorecard", canonical_repo, "project")

        if use_cache:
            cached = cache_service.get(cache_key)
            if isinstance(cached, dict):
                restored = OpenSSFScorecardResult(**cached)
                restored.cache_hit = True
                return restored

        should_close = False
        if client is None:
            client = httpx.AsyncClient(timeout=self.timeout)
            should_close = True

        try:
            payload, status_code, err = await self._safe_get_json(
                client, url, source_label="OpenSSF Scorecard API"
            )
        finally:
            if should_close:
                await client.aclose()

        if status_code == 404:
            result = OpenSSFScorecardResult(
                repository_full_name=canonical_repo,
                status=DataAvailabilityStatus.UNAVAILABLE,
                collected_at=now_iso,
                cache_hit=False,
                source_url=url,
                overall_score=None,
                error_message="Repository is not indexed in OpenSSF Scorecard.",
            )
            if use_cache:
                cache_service.set(cache_key, result.model_dump(), ttl_seconds=settings.EXTERNAL_ENRICHMENT_CACHE_TTL_SECONDS)
            return result

        if err is not None:
            return OpenSSFScorecardResult(
                repository_full_name=canonical_repo,
                status=DataAvailabilityStatus.ERROR,
                collected_at=now_iso,
                cache_hit=False,
                source_url=url,
                overall_score=None,
                error_message=err,
            )

        if not isinstance(payload, dict):
            return OpenSSFScorecardResult(
                repository_full_name=canonical_repo,
                status=DataAvailabilityStatus.ERROR,
                collected_at=now_iso,
                cache_hit=False,
                source_url=url,
                overall_score=None,
                error_message="OpenSSF Scorecard API returned unexpected non-object payload.",
            )

        raw_overall = _safe_float(payload.get("score"))
        overall_score = raw_overall if (raw_overall is not None and raw_overall >= 0) else None

        checks_list: List[ScorecardCheckRecord] = []
        seen_checks = set()
        available_cnt = 0
        na_cnt = 0

        for raw_check in payload.get("checks") or []:
            if not isinstance(raw_check, dict):
                continue
            name = (raw_check.get("name") or "").strip()
            if not name or name.lower() in seen_checks:
                continue
            seen_checks.add(name.lower())

            raw_score = _safe_int(raw_check.get("score"))
            if raw_score is None or raw_score < 0:
                chk_status = DataAvailabilityStatus.NOT_APPLICABLE
                chk_score: Optional[float] = None
                na_cnt += 1
            else:
                chk_status = DataAvailabilityStatus.AVAILABLE
                chk_score = float(raw_score)
                available_cnt += 1

            doc = raw_check.get("documentation")
            doc_url = doc.get("url") if isinstance(doc, dict) else None

            checks_list.append(
                ScorecardCheckRecord(
                    name=name,
                    score=chk_score,
                    raw_score=raw_score,
                    status=chk_status,
                    reason=raw_check.get("reason"),
                    documentation_url=doc_url,
                )
            )

        repo_meta = payload.get("repo") if isinstance(payload.get("repo"), dict) else {}
        sc_meta = payload.get("scorecard") if isinstance(payload.get("scorecard"), dict) else {}

        overall_status = DataAvailabilityStatus.AVAILABLE
        if overall_score is None and available_cnt == 0:
            overall_status = DataAvailabilityStatus.NOT_APPLICABLE

        result = OpenSSFScorecardResult(
            repository_full_name=canonical_repo,
            status=overall_status,
            collected_at=now_iso,
            cache_hit=False,
            source_url=url,
            scorecard_date=payload.get("date"),
            scorecard_version=sc_meta.get("version"),
            commit_sha=repo_meta.get("commit"),
            overall_score=overall_score,
            checks=checks_list,
            available_checks_count=available_cnt,
            not_applicable_checks_count=na_cnt,
        )

        if use_cache:
            cache_service.set(cache_key, result.model_dump(), ttl_seconds=settings.EXTERNAL_ENRICHMENT_CACHE_TTL_SECONDS)
        return result

    # ------------------------------------------------------------------
    # STEP 3: deps.dev API v3
    # ------------------------------------------------------------------

    async def fetch_deps_dev(
        self,
        owner: str,
        repo: str,
        *,
        package_hints: Optional[List[PackageHint]] = None,
        max_packages: int = 5,
        max_versions_per_package: int = 20,
        client: Optional[httpx.AsyncClient] = None,
        use_cache: bool = True,
    ) -> DepsDevResult:
        """Identify associated packages, available versions, and dependent counts via deps.dev API v3."""
        canonical_repo = f"{owner}/{repo}".lower()
        now_iso = _utc_now_iso()
        project_id = quote(f"github.com/{owner}/{repo}", safe="")
        project_versions_url = f"{settings.DEPS_DEV_API_BASE_URL}/projects/{project_id}:packageversions"

        hint_list = [{"system": _normalize_system_name(h.system), "name": h.name.strip()} for h in (package_hints or []) if h.name.strip()]
        cache_key = cache_service.generate_key(
            "depsdev",
            canonical_repo,
            "packageversions",
            {"hints": hint_list, "max_packages": max_packages, "max_versions": max_versions_per_package},
        )

        if use_cache:
            cached = cache_service.get(cache_key)
            if isinstance(cached, dict):
                restored = DepsDevResult(**cached)
                restored.cache_hit = True
                return restored

        should_close = False
        if client is None:
            client = httpx.AsyncClient(timeout=self.timeout)
            should_close = True

        try:
            payload, status_code, err = await self._safe_get_json(
                client, project_versions_url, source_label="deps.dev v3 API"
            )

            discovered_packages: Dict[Tuple[str, str], Optional[str]] = {}
            if status_code == 200 and isinstance(payload, dict):
                for ver_entry in payload.get("versions") or []:
                    if not isinstance(ver_entry, dict):
                        continue
                    vk = ver_entry.get("versionKey")
                    if not isinstance(vk, dict):
                        continue
                    sys_name = _normalize_system_name(vk.get("system"))
                    pkg_name = (vk.get("name") or "").strip()
                    ver_str = (vk.get("version") or "").strip() or None
                    if sys_name and pkg_name:
                        key = (sys_name, pkg_name.lower())
                        if key not in discovered_packages:
                            discovered_packages[key] = ver_str

            # Merge optional caller hints without duplicating
            for hint in hint_list:
                key = (hint["system"], hint["name"].lower())
                if key not in discovered_packages:
                    discovered_packages[key] = None

            if err is not None and not discovered_packages:
                return DepsDevResult(
                    repository_full_name=canonical_repo,
                    status=DataAvailabilityStatus.ERROR,
                    collected_at=now_iso,
                    cache_hit=False,
                    source_url=project_versions_url,
                    error_message=err,
                )

            if status_code == 200 and not isinstance(payload, dict) and not discovered_packages:
                return DepsDevResult(
                    repository_full_name=canonical_repo,
                    status=DataAvailabilityStatus.ERROR,
                    collected_at=now_iso,
                    cache_hit=False,
                    source_url=project_versions_url,
                    error_message="deps.dev v3 API returned unexpected non-object payload.",
                )

            if not discovered_packages:
                res_empty = DepsDevResult(
                    repository_full_name=canonical_repo,
                    status=DataAvailabilityStatus.NOT_APPLICABLE,
                    collected_at=now_iso,
                    cache_hit=False,
                    source_url=project_versions_url,
                    packages=[],
                    packages_identified_count=0,
                    error_message="No published packages identified for this repository in deps.dev v3.",
                )
                if use_cache:
                    cache_service.set(cache_key, res_empty.model_dump(), ttl_seconds=settings.EXTERNAL_ENRICHMENT_CACHE_TTL_SECONDS)
                return res_empty

            # Recover canonical casing from project versions or hints when fetching packages
            canonical_names: Dict[Tuple[str, str], Tuple[str, str]] = {}
            if isinstance(payload, dict):
                for ver_entry in payload.get("versions") or []:
                    if isinstance(ver_entry, dict) and isinstance(ver_entry.get("versionKey"), dict):
                        vk = ver_entry["versionKey"]
                        sys_u = _normalize_system_name(vk.get("system"))
                        nm = (vk.get("name") or "").strip()
                        if sys_u and nm:
                            canonical_names.setdefault((sys_u, nm.lower()), (sys_u, nm))
            for hint in hint_list:
                canonical_names.setdefault((hint["system"], hint["name"].lower()), (hint["system"], hint["name"]))

            package_records: List[DepsDevPackageRecord] = []
            for key in list(discovered_packages.keys())[:max_packages]:
                sys_upper, orig_name = canonical_names.get(key, (key[0], key[1]))
                sys_path = quote(sys_upper.lower(), safe="")
                pkg_path = quote(orig_name, safe="")
                pkg_url = f"{settings.DEPS_DEV_API_BASE_URL}/systems/{sys_path}/packages/{pkg_path}"

                pkg_payload, pkg_status, pkg_err = await self._safe_get_json(
                    client, pkg_url, source_label="deps.dev v3 Package API"
                )

                if pkg_status == 404:
                    package_records.append(
                        DepsDevPackageRecord(
                            system=sys_upper,
                            name=orig_name,
                            status=DataAvailabilityStatus.UNAVAILABLE,
                            error_message="Package record not found in deps.dev v3.",
                        )
                    )
                    continue

                if pkg_err is not None or not isinstance(pkg_payload, dict):
                    package_records.append(
                        DepsDevPackageRecord(
                            system=sys_upper,
                            name=orig_name,
                            status=DataAvailabilityStatus.ERROR,
                            error_message=pkg_err or "Invalid JSON from deps.dev package endpoint.",
                        )
                    )
                    continue

                raw_versions = pkg_payload.get("versions") or []
                seen_ver = set()
                version_records: List[DepsDevVersionRecord] = []
                default_ver: Optional[str] = None

                for v in raw_versions:
                    if not isinstance(v, dict):
                        continue
                    vk = v.get("versionKey") if isinstance(v.get("versionKey"), dict) else {}
                    v_str = (vk.get("version") or v.get("version") or "").strip()
                    if not v_str or v_str in seen_ver:
                        continue
                    seen_ver.add(v_str)
                    is_def = bool(v.get("isDefault", False))
                    if is_def and default_ver is None:
                        default_ver = v_str
                    if len(version_records) < max_versions_per_package:
                        version_records.append(
                            DepsDevVersionRecord(
                                version=v_str,
                                published_at=v.get("publishedAt"),
                                is_default=is_def,
                                is_deprecated=v.get("isDeprecated") if isinstance(v.get("isDeprecated"), bool) else None,
                            )
                        )

                if default_ver is None:
                    default_ver = discovered_packages.get(key) or (version_records[-1].version if version_records else None)

                dep_count: Optional[int] = None
                direct_cnt: Optional[int] = None
                indirect_cnt: Optional[int] = None

                if default_ver:
                    ver_path = quote(default_ver, safe="")
                    dep_url = f"{settings.DEPS_DEV_API_BASE_URL}/systems/{sys_path}/packages/{pkg_path}/versions/{ver_path}:dependents"
                    dep_payload, dep_status, _ = await self._safe_get_json(
                        client, dep_url, source_label="deps.dev v3 Dependents API"
                    )
                    if dep_status == 200 and isinstance(dep_payload, dict):
                        dep_count = _safe_int(dep_payload.get("dependentCount"))
                        direct_cnt = _safe_int(dep_payload.get("directDependentCount"))
                        indirect_cnt = _safe_int(dep_payload.get("indirectDependentCount"))
                        for vr in version_records:
                            if vr.version == default_ver:
                                vr.dependent_count = dep_count
                                vr.direct_dependent_count = direct_cnt
                                vr.indirect_dependent_count = indirect_cnt

                package_records.append(
                    DepsDevPackageRecord(
                        system=sys_upper,
                        name=orig_name,
                        status=DataAvailabilityStatus.AVAILABLE,
                        default_version=default_ver,
                        versions_count=len(seen_ver) if seen_ver else None,
                        versions=version_records,
                        dependent_count=dep_count,
                        direct_dependent_count=direct_cnt,
                        indirect_dependent_count=indirect_cnt,
                    )
                )
        finally:
            if should_close:
                await client.aclose()

        any_available = any(p.status == DataAvailabilityStatus.AVAILABLE for p in package_records)
        overall_status = (
            DataAvailabilityStatus.AVAILABLE
            if any_available
            else (package_records[0].status if package_records else DataAvailabilityStatus.NOT_APPLICABLE)
        )

        res = DepsDevResult(
            repository_full_name=canonical_repo,
            status=overall_status,
            collected_at=now_iso,
            cache_hit=False,
            source_url=project_versions_url,
            packages=package_records,
            packages_identified_count=len(package_records),
        )
        if use_cache and overall_status in (DataAvailabilityStatus.AVAILABLE, DataAvailabilityStatus.NOT_APPLICABLE):
            cache_service.set(cache_key, res.model_dump(), ttl_seconds=settings.EXTERNAL_ENRICHMENT_CACHE_TTL_SECONDS)
        return res

    # ------------------------------------------------------------------
    # STEP 4: ecosyste.ms Packages API
    # ------------------------------------------------------------------

    def _parse_ecosystems_package(self, raw_pkg: Dict[str, Any]) -> Optional[EcosystemsPackageRecord]:
        name = (raw_pkg.get("name") or "").strip()
        if not name:
            return None
        eco = (raw_pkg.get("ecosystem") or raw_pkg.get("registry") or "unknown").strip().lower()

        licenses_val = raw_pkg.get("licenses")
        if isinstance(licenses_val, list):
            licenses_str = ", ".join(str(x) for x in licenses_val if x) or None
        elif isinstance(licenses_val, str):
            licenses_str = licenses_val.strip() or None
        else:
            licenses_str = None

        return EcosystemsPackageRecord(
            ecosystem=eco,
            name=name,
            registry_url=raw_pkg.get("registry_url"),
            description=raw_pkg.get("description"),
            licenses=licenses_str,
            latest_release_number=raw_pkg.get("latest_release_number"),
            latest_release_published_at=raw_pkg.get("latest_release_published_at"),
            first_release_published_at=raw_pkg.get("first_release_published_at"),
            versions_count=_safe_int(raw_pkg.get("versions_count")),
            downloads=_safe_int(raw_pkg.get("downloads")),
            downloads_period=raw_pkg.get("downloads_period"),
            dependent_packages_count=_safe_int(raw_pkg.get("dependent_packages_count")),
            dependent_repos_count=_safe_int(raw_pkg.get("dependent_repos_count")),
            dependents_count=_safe_int(raw_pkg.get("dependents_count")),
            homepage=raw_pkg.get("homepage"),
            repository_url=raw_pkg.get("repository_url"),
        )

    async def fetch_ecosystems(
        self,
        owner: str,
        repo: str,
        *,
        package_hints: Optional[List[PackageHint]] = None,
        max_packages: int = 5,
        client: Optional[httpx.AsyncClient] = None,
        use_cache: bool = True,
    ) -> EcosystemsResult:
        """Retrieve package metadata, release versions, and adoption indicators via ecosyste.ms API."""
        canonical_repo = f"{owner}/{repo}".lower()
        now_iso = _utc_now_iso()
        repo_url = f"https://github.com/{owner}/{repo}"
        lookup_url = f"{settings.ECOSYSTEMS_API_BASE_URL}/packages/lookup"

        hint_list = [{"system": _normalize_system_name(h.system), "name": h.name.strip()} for h in (package_hints or []) if h.name.strip()]
        cache_key = cache_service.generate_key(
            "ecosystems",
            canonical_repo,
            "packages_lookup",
            {"hints": hint_list, "max_packages": max_packages},
        )

        if use_cache:
            cached = cache_service.get(cache_key)
            if isinstance(cached, dict):
                restored = EcosystemsResult(**cached)
                restored.cache_hit = True
                return restored

        should_close = False
        if client is None:
            client = httpx.AsyncClient(timeout=self.timeout)
            should_close = True

        seen_keys = set()
        packages: List[EcosystemsPackageRecord] = []
        last_err: Optional[str] = None

        try:
            payload, status_code, err = await self._safe_get_json(
                client,
                lookup_url,
                params={"repository_url": repo_url},
                include_polite_contact=True,
                source_label="ecosyste.ms API",
            )
            if err is not None:
                last_err = err
            elif status_code == 200:
                if isinstance(payload, list):
                    raw_items = payload
                elif isinstance(payload, dict):
                    raw_items = payload.get("packages") if isinstance(payload.get("packages"), list) else [payload]
                else:
                    raw_items = []
                    last_err = "ecosyste.ms API returned unexpected payload type."

                for item in raw_items:
                    if not isinstance(item, dict):
                        continue
                    rec = self._parse_ecosystems_package(item)
                    if rec is None:
                        continue
                    dedup_key = (_normalize_system_name(rec.ecosystem), rec.name.lower())
                    if dedup_key not in seen_keys and len(packages) < max_packages:
                        seen_keys.add(dedup_key)
                        packages.append(rec)

            # Enrich/fallback via explicit package hints mapped to ecosyste.ms registries
            for hint in hint_list:
                if len(packages) >= max_packages:
                    break
                dedup_key = (hint["system"], hint["name"].lower())
                if dedup_key in seen_keys:
                    continue
                registry = SYSTEM_TO_ECOSYSTEMS_REGISTRY.get(hint["system"])
                if not registry:
                    continue
                pkg_url = f"{settings.ECOSYSTEMS_API_BASE_URL}/registries/{registry}/packages/{quote(hint['name'], safe='')}"
                p_payload, p_status, p_err = await self._safe_get_json(
                    client,
                    pkg_url,
                    include_polite_contact=True,
                    source_label="ecosyste.ms Package API",
                )
                if p_status == 200 and isinstance(p_payload, dict):
                    rec = self._parse_ecosystems_package(p_payload)
                    if rec is not None:
                        seen_keys.add(dedup_key)
                        packages.append(rec)
                elif p_err is not None and last_err is None:
                    last_err = p_err
        finally:
            if should_close:
                await client.aclose()

        if packages:
            res = EcosystemsResult(
                repository_full_name=canonical_repo,
                status=DataAvailabilityStatus.AVAILABLE,
                collected_at=now_iso,
                cache_hit=False,
                source_url=lookup_url,
                packages=packages,
                packages_identified_count=len(packages),
            )
            if use_cache:
                cache_service.set(cache_key, res.model_dump(), ttl_seconds=settings.EXTERNAL_ENRICHMENT_CACHE_TTL_SECONDS)
            return res

        if last_err is not None:
            return EcosystemsResult(
                repository_full_name=canonical_repo,
                status=DataAvailabilityStatus.ERROR,
                collected_at=now_iso,
                cache_hit=False,
                source_url=lookup_url,
                error_message=last_err,
            )

        res_na = EcosystemsResult(
            repository_full_name=canonical_repo,
            status=DataAvailabilityStatus.NOT_APPLICABLE,
            collected_at=now_iso,
            cache_hit=False,
            source_url=lookup_url,
            packages=[],
            packages_identified_count=0,
            error_message="No published packages found in ecosyste.ms for this GitHub repository.",
        )
        if use_cache:
            cache_service.set(cache_key, res_na.model_dump(), ttl_seconds=settings.EXTERNAL_ENRICHMENT_CACHE_TTL_SECONDS)
        return res_na

    # ------------------------------------------------------------------
    # STEP 5: Unified Repository Enrichment Bundle & Reproducible Storage
    # ------------------------------------------------------------------

    def _merge_package_mappings(
        self,
        deps_res: Optional[DepsDevResult],
        eco_res: Optional[EcosystemsResult],
    ) -> List[PackageMappingRecord]:
        merged: Dict[Tuple[str, str], PackageMappingRecord] = {}

        if deps_res:
            for pkg in deps_res.packages:
                sys_norm = _normalize_system_name(pkg.system)
                key = (sys_norm, pkg.name.lower())
                if key not in merged:
                    merged[key] = PackageMappingRecord(
                        system=sys_norm,
                        name=pkg.name,
                        source_names=["deps_dev_v3"],
                        latest_version=pkg.default_version,
                    )
                elif "deps_dev_v3" not in merged[key].source_names:
                    merged[key].source_names.append("deps_dev_v3")

        if eco_res:
            for pkg in eco_res.packages:
                sys_norm = _normalize_system_name(pkg.ecosystem)
                key = (sys_norm, pkg.name.lower())
                if key not in merged:
                    merged[key] = PackageMappingRecord(
                        system=sys_norm,
                        name=pkg.name,
                        source_names=["ecosystems"],
                        latest_version=pkg.latest_release_number,
                    )
                else:
                    if "ecosystems" not in merged[key].source_names:
                        merged[key].source_names.append("ecosystems")
                    if not merged[key].latest_version and pkg.latest_release_number:
                        merged[key].latest_version = pkg.latest_release_number

        return list(merged.values())

    def save_bundle(self, bundle: ExternalEnrichmentBundle) -> str:
        """Persist enrichment bundle as deterministic JSON under EXTERNAL_ENRICHMENT_DIR."""
        root = self._get_storage_root()
        safe_slug = bundle.repository_full_name.strip().lower().replace("/", "__")
        safe_slug = "".join(c if (c.isalnum() or c in ("-", "_", ".")) else "_" for c in safe_slug)
        target = (root / f"{safe_slug}.json").resolve()
        if target.parent != root:
            raise ValueError("Invalid enrichment storage path.")
        with open(target, "w", encoding="utf-8") as fh:
            json.dump(bundle.model_dump(), fh, indent=2, sort_keys=True)
        return str(target)

    async def enrich_repository(
        self,
        request: ExternalEnrichmentRequest,
        *,
        client: Optional[httpx.AsyncClient] = None,
    ) -> ExternalEnrichmentResponse:
        """Enrich a GitHub repository across Scorecard, deps.dev v3, and ecosyste.ms."""
        owner, repo = parse_github_repo(request.url)
        canonical_repo = f"{owner}/{repo}".lower()
        now_iso = _utc_now_iso()

        should_close = False
        if client is None:
            client = httpx.AsyncClient(timeout=self.timeout)
            should_close = True

        scorecard_res: Optional[OpenSSFScorecardResult] = None
        deps_res: Optional[DepsDevResult] = None
        eco_res: Optional[EcosystemsResult] = None

        try:
            if request.include_scorecard:
                scorecard_res = await self.fetch_scorecard(
                    owner, repo, client=client, use_cache=request.use_cache
                )

            if request.include_deps_dev:
                deps_res = await self.fetch_deps_dev(
                    owner,
                    repo,
                    package_hints=request.package_hints,
                    max_packages=request.max_packages_to_enrich,
                    max_versions_per_package=request.max_versions_per_package,
                    client=client,
                    use_cache=request.use_cache,
                )

            # Reuse deps.dev discovered packages as hints for ecosyste.ms if caller didn't supply hints
            combined_hints = list(request.package_hints)
            if deps_res:
                existing_hint_keys = {(_normalize_system_name(h.system), h.name.lower()) for h in combined_hints}
                for pkg in deps_res.packages:
                    k = (_normalize_system_name(pkg.system), pkg.name.lower())
                    if k not in existing_hint_keys:
                        combined_hints.append(PackageHint(system=k[0], name=pkg.name))
                        existing_hint_keys.add(k)

            if request.include_ecosystems:
                eco_res = await self.fetch_ecosystems(
                    owner,
                    repo,
                    package_hints=combined_hints,
                    max_packages=request.max_packages_to_enrich,
                    client=client,
                    use_cache=request.use_cache,
                )
        finally:
            if should_close:
                await client.aclose()

        succeeded: List[str] = []
        unavailable: List[str] = []
        not_applicable: List[str] = []
        errored: List[str] = []

        for src_res in (scorecard_res, deps_res, eco_res):
            if src_res is None:
                continue
            if src_res.status == DataAvailabilityStatus.AVAILABLE:
                succeeded.append(src_res.source_name)
            elif src_res.status == DataAvailabilityStatus.UNAVAILABLE:
                unavailable.append(src_res.source_name)
            elif src_res.status == DataAvailabilityStatus.NOT_APPLICABLE:
                not_applicable.append(src_res.source_name)
            else:
                errored.append(src_res.source_name)

        package_mappings = self._merge_package_mappings(deps_res, eco_res)

        bundle = ExternalEnrichmentBundle(
            repository_full_name=canonical_repo,
            collected_at=now_iso,
            sources_succeeded=succeeded,
            sources_unavailable=unavailable,
            sources_not_applicable=not_applicable,
            sources_errored=errored,
            package_mappings=package_mappings,
            scorecard=scorecard_res,
            deps_dev=deps_res,
            ecosystems=eco_res,
        )

        if request.save_snapshot:
            bundle.stored_snapshot_path = self.save_bundle(bundle)

        all_failed = len(errored) > 0 and len(succeeded) == 0 and len(unavailable) == 0 and len(not_applicable) == 0
        msg = (
            "External enrichment failed across all requested sources."
            if all_failed
            else "External repository enrichment completed."
        )
        return ExternalEnrichmentResponse(
            success=not all_failed,
            message=msg,
            data=bundle,
        )


enrichment_service = ExternalEnrichmentService()
