# M2.1: GitHub REST and GraphQL Collector Improvements

**Major Project:** AI-Assisted Developer Decision Support and Repository Intelligence Platform  
**Module:** M2.1 – Collector Improvements (Caching, Incremental Data Collection, and API Budget Tracking)

---

## 1. Executive Summary

Milestone **M2.1** upgrades the repository data collection pipeline for both **GitHub REST** and **GitHub GraphQL** collectors. It introduces three core enhancements:
1. **Response Caching Engine:** An in-memory, thread-safe cache that prevents redundant HTTP/GraphQL queries, isolates repositories and query parameters, and provides configurable TTL.
2. **Incremental Data Collection:** Enables incremental mining using ISO-8601 `since` timestamps, seamlessly merging new records into existing datasets while preventing duplicate PRs, issues, commits, and contributors.
3. **API Budget Tracking:** Real-time tracking of API consumption based on the formal estimation model:
   $$\text{Requests} = \text{Repositories} \times \text{Endpoints} \times \text{Pages}$$
   It tracks actual network executions, cached requests avoided, GraphQL point costs, and rate-limit reset horizons.

---

## 2. Architecture & Design

### 2.1 Caching Engine (`GitHubAPICacheService`)

The caching layer resides in `backend/app/services/cache_service.py` and is integrated directly into `github_service.py`, `mining_service.py`, and `graphql_service.py`.

* **Deterministic, Collision-Resistant Keys:**
  Cache keys are generated using:
  ```
  {prefix}:{owner/repo}:{operation}:{param_hash}
  ```
  Where `param_hash` is a 16-character SHA-256 hash of sorted query parameters. This guarantees that:
  * Different repositories never share responses (e.g. `octo/repoA` vs `octo/repoB`).
  * Different operations never collide (e.g. `pulls` vs `issues` vs `commits`).
  * Distinct query parameters (e.g. `page=1` vs `page=2`, or `since=2024-01-01`) produce isolated keys.
* **Bounded Capacity & Eviction:**
  When `CACHE_MAX_ENTRIES` is reached, the oldest entries are evicted automatically without throwing memory exceptions.
* **Targeted Repository Invalidation:**
  `cache_service.invalidate_repository(owner_repo)` purges all cached keys belonging to that repository.
* **Fault-Tolerant Resilience:**
  All cache reads and writes are wrapped in safe exception barriers. Any cache failure gracefully falls back to live network querying without interrupting repository analysis.

### 2.2 Configurable Cache Settings

Configured in `backend/app/config.py` and overrideable via environment variables (`backend/.env`):

| Environment Variable | Type | Default | Description |
| :--- | :--- | :--- | :--- |
| `GITHUB_CACHE_ENABLED` | boolean | `true` | Enables or disables API response caching globally. |
| `GITHUB_CACHE_TTL_SECONDS` | integer | `3600` (1 hour) | Time-to-live for cached responses before eviction. |
| `GITHUB_CACHE_MAX_ENTRIES` | integer | `1000` | Maximum entries retained in the in-memory cache ring. |

---

## 3. Incremental Data Collection & Deduplication

Implemented in `backend/app/services/mining_service.py` and `backend/app/services/graphql_service.py`.

### 3.1 Workflow
1. **Initial Baseline Collection:**
   * When `since` and `existing_data` are omitted, the collector executes a full baseline collection.
   * `metadata.incremental_sync.is_incremental` is set to `false`.
2. **Subsequent Incremental Collection:**
   * Pass `since` (an ISO-8601 timestamp string) and optionally `existing_data` (`RepositoryMiningData`).
   * The collector instructs GitHub endpoints to filter items updated since that date (`since` param or GraphQL date filtering).
   * Records are parsed and merged via `mining_service.merge_mining_data()`.

### 3.2 Deduplication Keys & Preservation Rules
* **Pull Requests (`number`):** If an incoming PR matches an existing PR number, it updates the record (capturing state transitions from open to merged/closed). Brand-new PRs are appended.
* **Issues (`number`):** Updated if matching, or appended. Genuine issue separation is strictly preserved (PRs excluded).
* **Commits (`sha`):** Commits are immutable. Existing commits are retained; new commit SHAs are appended.
* **Contributors (`login`):** Contributor records are updated with updated contribution counts.

### 3.3 Diagnostic Auditing (`IncrementalSyncDiagnostics`)
Every mining response provides audit counters:
* `records_added`: Count of new records inserted.
* `records_updated`: Count of existing records modified.
* `records_retained`: Count of unchanged prior records preserved.
* `total_records`: Final count of unified records.

---

## 4. API Budget Tracking & Rate Limit Monitoring

Implemented in `backend/app/services/budget_service.py`.

### 4.1 Budget Formula
Budget estimation strictly adheres to:
$$\text{Requests} = \text{Repositories} \times \text{Endpoints} \times \text{Pages}$$

### 4.2 Telemetry Captured in `APIBudgetDiagnostics`
* `repositories_count`: Repositories in scope.
* `endpoints_called`: Count of distinct endpoints queried (`metadata`, `pulls`, `issues`, `commits`, `contributors`, `graphql`).
* `pages_requested`: Total pages requested.
* `calculated_requests`: Output of the budget formula.
* `actual_requests_executed`: Real HTTP calls made over the wire.
* `cached_requests_avoided`: Calls answered directly from cache (quota saved).
* `graphql_cost_total`: Sum of GraphQL point costs incurred.
* `rate_limit_remaining`: Live remaining quota reported by GitHub.
* `rate_limit_limit`: Maximum hourly quota (e.g. 5,000 for authenticated).
* `rate_limit_reset`: ISO / UTC reset timestamp.

### 4.3 Rate Limit Handling
* **Primary Rate Limit (HTTP 403 / 429):** When remaining quota reaches 0, the collector halts cleanly without infinite retry loops and outputs diagnostic warnings.
* **Secondary Rate Limit (Abuse / Burst):** Detects `Retry-After` headers and executes exponential backoff (up to 3 retries, capped at 5.0 seconds).

---

## 5. REST & GraphQL API Endpoints

### Collector Management Endpoints
* **`GET /api/collector/cache`**: Returns cache telemetry (hits, misses, evictions, hit ratio, active entries).
* **`DELETE /api/collector/cache`**: Flushes the cache and resets telemetry counters.
* **`GET /api/collector/budget?repositories=1&endpoints=5&pages=3`**: Computes theoretical budget from query inputs.

### REST Mining Endpoints
* **`POST /api/repository/mine`**:
  ```json
  {
    "url": "https://github.com/fastapi/fastapi",
    "max_pages_per_category": 3,
    "per_page": 100,
    "since": "2024-01-01T00:00:00Z",
    "use_cache": true
  }
  ```
* **`GET /api/repository/mine?url=fastapi/fastapi&since=2024-01-01T00:00:00Z&use_cache=true`**

### GraphQL Mining Endpoints
* **`POST /api/repository/mine/graphql`**:
  ```json
  {
    "url": "https://github.com/fastapi/fastapi",
    "since": "2024-01-01T00:00:00Z",
    "use_cache": true
  }
  ```
* **`GET /api/repository/mine/graphql?url=fastapi/fastapi&use_cache=true`**

---

## 6. Verification and Test Suite

All tests use mocked network responses via `httpx.MockTransport` and `AsyncMock`; no personal access tokens or live GitHub API connections are required.

### 6.1 Run M2.1 Tests
```bash
python -m pytest backend/tests/test_collector_improvements.py -v
```

### 6.2 Run Full Backend Test Suite
```bash
python -m pytest backend/tests -v
```
All 86 tests (M0.1 through M2.1) pass with zero errors and zero regressions.

