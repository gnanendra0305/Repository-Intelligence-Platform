"""
Unit and Integration Tests for M2.3: External Data Enrichment.
Covers:
1. Successful OpenSSF Scorecard, deps.dev v3, and ecosyste.ms mocked API responses.
2. Missing Scorecard results (404 -> unavailable, overall_score=None, never 0).
3. Distinct handling of -1 / not-applicable vs 0 scores and missing dependent counts.
4. Repositories without published packages (not_applicable).
5. API failures, timeouts, rate limits (429 Retry-After), and invalid JSON responses.
6. Caching (cache miss -> hit avoiding network requests).
7. Duplicate prevention across Scorecard checks, deps.dev versions, and package mappings.
8. UTC timestamp recording, zero secret/token leakage to third-party APIs, and FastAPI endpoints.
"""

import json
import pytest
import httpx
from fastapi.testclient import TestClient

from backend.app.main import app
from backend.app.config import settings
from backend.app.schemas.enrichment import (
    DataAvailabilityStatus,
    ExternalEnrichmentRequest,
    PackageHint,
)
from backend.app.services.enrichment_service import ExternalEnrichmentService, enrichment_service

client = TestClient(app)


@pytest.mark.asyncio
async def test_m23_successful_full_enrichment_dedup_and_caching(tmp_path, monkeypatch):
    """Verify full mocked enrichment, duplicate prevention, timestamps, snapshot saving, and caching."""
    monkeypatch.setattr(settings, "GITHUB_TOKEN", "ghp_secret_must_never_leak")
    request_log = []

    def handler(request: httpx.Request) -> httpx.Response:
        # Ensure GitHub token is NEVER sent to external APIs
        assert "authorization" not in {k.lower() for k in request.headers.keys()}
        url = str(request.url)
        request_log.append(url)

        if "api.securityscorecards.dev" in url:
            return httpx.Response(
                200,
                json={
                    "date": "2025-02-10T00:00:00Z",
                    "repo": {"name": "github.com/fastapi/fastapi", "commit": "abc123"},
                    "scorecard": {"version": "v5.0.0"},
                    "score": 8.4,
                    "checks": [
                        {
                            "name": "Maintained",
                            "score": 10,
                            "reason": "recent commits",
                            "documentation": {"url": "https://scorecard.dev#maintained"},
                        },
                        {
                            "name": "Maintained",  # Duplicate check name -> must be deduplicated
                            "score": 10,
                            "reason": "duplicate",
                        },
                        {
                            "name": "Binary-Artifacts",
                            "score": 10,
                            "reason": "no binaries",
                        },
                        {
                            "name": "CII-Best-Practices",
                            "score": -1,  # N/A -> score=None, NOT 0!
                            "reason": "no badge check",
                        },
                        {
                            "name": "Signed-Releases",
                            "score": 0,  # True zero score must stay 0.0 (AVAILABLE)
                            "reason": "no signed releases",
                        },
                    ],
                },
                request=request,
            )

        if "api.deps.dev/v3/projects/" in url and ":packageversions" in url:
            return httpx.Response(
                200,
                json={
                    "versions": [
                        {"versionKey": {"system": "PYPI", "name": "fastapi", "version": "0.115.0"}},
                        {"versionKey": {"system": "PYPI", "name": "FastAPI", "version": "0.114.0"}},  # duplicate pkg
                    ]
                },
                request=request,
            )

        if "api.deps.dev/v3/systems/pypi/packages/fastapi:dependents" in url or ":dependents" in url:
            return httpx.Response(
                200,
                json={
                    "dependentCount": 14500,
                    "directDependentCount": 4200,
                    "indirectDependentCount": 10300,
                },
                request=request,
            )

        if "api.deps.dev/v3/systems/pypi/packages/fastapi" in url:
            return httpx.Response(
                200,
                json={
                    "packageKey": {"system": "PYPI", "name": "fastapi"},
                    "versions": [
                        {
                            "versionKey": {"system": "PYPI", "name": "fastapi", "version": "0.114.0"},
                            "publishedAt": "2024-08-01T00:00:00Z",
                            "isDefault": False,
                        },
                        {
                            "versionKey": {"system": "PYPI", "name": "fastapi", "version": "0.114.0"},  # duplicate ver
                            "publishedAt": "2024-08-01T00:00:00Z",
                            "isDefault": False,
                        },
                        {
                            "versionKey": {"system": "PYPI", "name": "fastapi", "version": "0.115.0"},
                            "publishedAt": "2024-09-20T00:00:00Z",
                            "isDefault": True,
                            "isDeprecated": False,
                        },
                    ],
                },
                request=request,
            )

        if "packages.ecosyste.ms" in url and "/packages/lookup" in url:
            return httpx.Response(
                200,
                json=[
                    {
                        "name": "fastapi",
                        "ecosystem": "pypi",
                        "registry_url": "https://pypi.org/project/fastapi",
                        "licenses": "MIT",
                        "latest_release_number": "0.115.0",
                        "latest_release_published_at": "2024-09-20T00:00:00Z",
                        "versions_count": 120,
                        "downloads": 50000000,
                        "downloads_period": "last-month",
                        "dependent_repos_count": 90000,
                    },
                    {
                        "name": "fastapi",  # Duplicate in ecosyste.ms array
                        "ecosystem": "pypi.org",
                    },
                ],
                request=request,
            )

        return httpx.Response(404, request=request)

    svc = ExternalEnrichmentService(storage_dir=str(tmp_path))
    req = ExternalEnrichmentRequest(
        url="https://github.com/fastapi/fastapi",
        package_hints=[PackageHint(system="pypi", name="fastapi")],
        use_cache=True,
        save_snapshot=True,
    )

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as mock_client:
        res1 = await svc.enrich_repository(req, client=mock_client)
        assert res1.success is True
        bundle = res1.data
        assert bundle.repository_full_name == "fastapi/fastapi"
        assert bundle.collected_at.endswith("Z")
        assert set(bundle.sources_succeeded) == {"openssf_scorecard", "deps_dev_v3", "ecosystems"}

        # Scorecard assertions: -1 must be NOT_APPLICABLE/None, 0 stays 0.0
        sc = bundle.scorecard
        assert sc is not None
        assert sc.overall_score == 8.4
        assert sc.collected_at.endswith("Z")
        assert len(sc.checks) == 4  # deduplicated
        na_check = next(c for c in sc.checks if c.name == "CII-Best-Practices")
        zero_check = next(c for c in sc.checks if c.name == "Signed-Releases")
        assert na_check.status == DataAvailabilityStatus.NOT_APPLICABLE
        assert na_check.score is None
        assert zero_check.status == DataAvailabilityStatus.AVAILABLE
        assert zero_check.score == 0.0

        # deps.dev assertions: deduplicated package + versions + dependent count
        dd = bundle.deps_dev
        assert dd is not None
        assert dd.packages_identified_count == 1
        assert dd.packages[0].default_version == "0.115.0"
        assert len(dd.packages[0].versions) == 2
        assert dd.packages[0].dependent_count == 14500
        assert dd.collected_at.endswith("Z")

        # ecosyste.ms + merged mapping deduplication
        eco = bundle.ecosystems
        assert eco is not None
        assert eco.packages_identified_count == 1
        assert eco.packages[0].downloads == 50000000
        assert len(bundle.package_mappings) == 1
        assert set(bundle.package_mappings[0].source_names) == {"deps_dev_v3", "ecosystems"}

        # Snapshot file written reproducibly
        assert bundle.stored_snapshot_path is not None
        with open(bundle.stored_snapshot_path, "r", encoding="utf-8") as fh:
            saved = json.load(fh)
        assert saved["repository_full_name"] == "fastapi/fastapi"

        calls_after_first = len(request_log)
        # Second call uses cache -> zero additional HTTP requests!
        res2 = await svc.enrich_repository(req, client=mock_client)
        assert len(request_log) == calls_after_first
        assert res2.data.scorecard.cache_hit is True
        assert res2.data.deps_dev.cache_hit is True
        assert res2.data.ecosystems.cache_hit is True


@pytest.mark.asyncio
async def test_m23_missing_scorecard_and_no_published_packages(tmp_path):
    """Verify missing Scorecard (404) and repos with no packages stay distinct (None, not 0)."""
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(404, request=request)

    svc = ExternalEnrichmentService(storage_dir=str(tmp_path))
    req = ExternalEnrichmentRequest(url="octo/research-only-repo", use_cache=False)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as mock_client:
        res = await svc.enrich_repository(req, client=mock_client)

    assert res.success is True
    bundle = res.data
    assert bundle.scorecard.status == DataAvailabilityStatus.UNAVAILABLE
    assert bundle.scorecard.overall_score is None
    assert bundle.deps_dev.status == DataAvailabilityStatus.NOT_APPLICABLE
    assert bundle.deps_dev.packages == []
    assert bundle.ecosystems.status == DataAvailabilityStatus.NOT_APPLICABLE
    assert bundle.ecosystems.packages == []
    assert "openssf_scorecard" in bundle.sources_unavailable
    assert set(bundle.sources_not_applicable) == {"deps_dev_v3", "ecosystems"}


@pytest.mark.asyncio
async def test_m23_depsdev_missing_dependents_not_replaced_with_zero(tmp_path):
    """Verify unsupported/404 dependent counts remain None rather than being coerced to 0."""
    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if ":packageversions" in url:
            return httpx.Response(
                200,
                json={"versions": [{"versionKey": {"system": "GO", "name": "github.com/octo/mod", "version": "v1.2.0"}}]},
                request=request,
            )
        if ":dependents" in url:
            return httpx.Response(404, request=request)
        if "/systems/go/packages/" in url:
            return httpx.Response(
                200,
                json={
                    "versions": [
                        {"versionKey": {"system": "GO", "name": "github.com/octo/mod", "version": "v1.2.0"}, "isDefault": True}
                    ]
                },
                request=request,
            )
        return httpx.Response(404, request=request)

    svc = ExternalEnrichmentService(storage_dir=str(tmp_path))
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as mock_client:
        dd = await svc.fetch_deps_dev("octo", "mod", client=mock_client, use_cache=False)

    assert dd.status == DataAvailabilityStatus.AVAILABLE
    assert dd.packages[0].dependent_count is None
    assert dd.packages[0].versions[0].dependent_count is None


@pytest.mark.asyncio
async def test_m23_rate_limit_retry_api_failure_and_invalid_json(tmp_path):
    """Verify 429 Retry-After recovery, HTTP 500 handling, and malformed JSON resilience."""
    attempts = {"scorecard": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if "api.securityscorecards.dev" in url:
            attempts["scorecard"] += 1
            if attempts["scorecard"] == 1:
                return httpx.Response(429, headers={"Retry-After": "0"}, request=request)
            return httpx.Response(
                200,
                json={"score": 6.5, "checks": [{"name": "License", "score": 10}]},
                request=request,
            )
        if "api.deps.dev" in url:
            return httpx.Response(200, content=b"{not-valid-json", request=request)
        if "packages.ecosyste.ms" in url:
            return httpx.Response(500, request=request)
        return httpx.Response(404, request=request)

    svc = ExternalEnrichmentService(storage_dir=str(tmp_path))
    req = ExternalEnrichmentRequest(url="octo/flaky-repo", use_cache=False)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as mock_client:
        res = await svc.enrich_repository(req, client=mock_client)

    assert res.success is True  # Scorecard succeeded after retry while deps.dev & ecosyste.ms reported errors
    assert attempts["scorecard"] == 2
    assert res.data.scorecard.status == DataAvailabilityStatus.AVAILABLE
    assert res.data.scorecard.overall_score == 6.5
    assert res.data.deps_dev.status == DataAvailabilityStatus.ERROR
    assert "invalid JSON" in res.data.deps_dev.error_message
    assert res.data.ecosystems.status == DataAvailabilityStatus.ERROR
    assert "HTTP 500" in res.data.ecosystems.error_message


def test_m23_api_endpoints_post_and_get(monkeypatch):
    """Verify POST and GET /api/enrichment/collect FastAPI endpoints cleanly."""
    async def fake_enrich(request, client=None):
        return await ExternalEnrichmentService().enrich_repository(
            request,
            client=httpx.AsyncClient(
                transport=httpx.MockTransport(
                    lambda req: httpx.Response(200, json={"score": 7.0, "checks": []}, request=req)
                    if "securityscorecards" in str(req.url)
                    else httpx.Response(404, request=req)
                )
            ),
        )

    monkeypatch.setattr(enrichment_service, "enrich_repository", fake_enrich)

    post_res = client.post("/api/enrichment/collect", json={"url": "pallets/flask", "use_cache": False})
    assert post_res.status_code == 200
    body = post_res.json()
    assert body["success"] is True
    assert body["data"]["repository_full_name"] == "pallets/flask"
    assert body["data"]["scorecard"]["overall_score"] == 7.0

    get_res = client.get("/api/enrichment/collect?url=pallets/flask&use_cache=false")
    assert get_res.status_code == 200
    assert get_res.json()["data"]["repository_full_name"] == "pallets/flask"

    bad_res = client.post("/api/enrichment/collect", json={"url": "not_a_valid_repo"})
    assert bad_res.status_code == 400
