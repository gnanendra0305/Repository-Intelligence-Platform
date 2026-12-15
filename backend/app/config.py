import os
from pathlib import Path
from typing import List
from dotenv import load_dotenv

load_dotenv()
_BACKEND_ENV = Path(__file__).resolve().parent.parent / ".env"
if _BACKEND_ENV.is_file():
    load_dotenv(_BACKEND_ENV, override=False)

class Settings:
    PROJECT_NAME: str = "Repository Intelligence Platform API"
    PROJECT_VERSION: str = "0.1.0"
    API_V1_PREFIX: str = "/api"
    
    # GitHub API configuration
    GITHUB_API_BASE_URL: str = "https://api.github.com"
    # Optional personal access token to increase rate limits and enable GraphQL queries
    GITHUB_TOKEN: str = os.getenv("GITHUB_TOKEN", "").strip()
    
    # CORS Origins
    CORS_ORIGINS: List[str] = [
        origin.strip() 
        for origin in os.getenv("CORS_ORIGINS", "http://localhost:5173,http://localhost:3000,http://127.0.0.1:5173").split(",")
        if origin.strip()
    ]
    
    # Network timeout for external calls (seconds)
    REQUEST_TIMEOUT_SECONDS: float = 12.0

    # M2.1 Collector Caching Configuration
    CACHE_ENABLED: bool = os.getenv("GITHUB_CACHE_ENABLED", "true").lower() in ("true", "1", "yes")
    CACHE_TTL_SECONDS: int = int(os.getenv("GITHUB_CACHE_TTL_SECONDS", "3600"))
    CACHE_MAX_ENTRIES: int = int(os.getenv("GITHUB_CACHE_MAX_ENTRIES", "1000"))

    # M2.2 Historical Events (GH Archive & BigQuery) Configuration
    GCP_PROJECT_ID: str = os.getenv("GCP_PROJECT_ID", "").strip()
    BIGQUERY_DATASET: str = os.getenv("GHARCHIVE_BIGQUERY_DATASET", "githubarchive.day").strip()
    BIGQUERY_MAX_BYTES_BILLED: int = int(
        os.getenv("BIGQUERY_MAX_BYTES_BILLED", str(5 * 1024 * 1024 * 1024))
    )
    BIGQUERY_USD_PER_TB: float = float(os.getenv("BIGQUERY_USD_PER_TB", "6.25"))
    HISTORICAL_ARCHIVE_DIR: str = os.getenv(
        "HISTORICAL_ARCHIVE_DIR", os.path.join("data", "historical_events")
    ).strip()

    # M2.3 External Data Enrichment Configuration (no API keys required)
    SCORECARD_API_BASE_URL: str = os.getenv(
        "SCORECARD_API_BASE_URL", "https://api.securityscorecards.dev"
    ).strip().rstrip("/")
    DEPS_DEV_API_BASE_URL: str = os.getenv(
        "DEPS_DEV_API_BASE_URL", "https://api.deps.dev/v3"
    ).strip().rstrip("/")
    ECOSYSTEMS_API_BASE_URL: str = os.getenv(
        "ECOSYSTEMS_API_BASE_URL", "https://packages.ecosyste.ms/api/v1"
    ).strip().rstrip("/")
    ECOSYSTEMS_MAILTO: str = os.getenv("ECOSYSTEMS_MAILTO", "").strip()
    EXTERNAL_ENRICHMENT_CACHE_TTL_SECONDS: int = int(
        os.getenv("EXTERNAL_ENRICHMENT_CACHE_TTL_SECONDS", "21600")
    )
    EXTERNAL_ENRICHMENT_DIR: str = os.getenv(
        "EXTERNAL_ENRICHMENT_DIR", os.path.join("data", "external_enrichment")
    ).strip()

    # M2.4 Time-Based Snapshot Storage & Privacy Configuration
    SNAPSHOT_STORAGE_DIR: str = os.getenv(
        "SNAPSHOT_STORAGE_DIR", os.path.join("data", "snapshots")
    ).strip()
    CONTRIBUTOR_HMAC_SECRET: str = os.getenv("CONTRIBUTOR_HMAC_SECRET", "").strip()
    CONTRIBUTOR_HMAC_SCOPE: str = os.getenv("CONTRIBUTOR_HMAC_SCOPE", "global").strip().lower()

    # M2.6 Software Heritage Archival Integration Configuration
    SWH_API_BASE_URL: str = os.getenv(
        "SWH_API_BASE_URL", "https://archive.softwareheritage.org/api/1"
    ).strip().rstrip("/")
    SWH_API_TOKEN: str = os.getenv("SWH_API_TOKEN", "").strip()
    SWH_CACHE_TTL_SECONDS: int = int(os.getenv("SWH_CACHE_TTL_SECONDS", "21600"))

settings = Settings()
