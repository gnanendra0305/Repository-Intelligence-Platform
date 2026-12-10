import os
from typing import List
from dotenv import load_dotenv

load_dotenv()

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

settings = Settings()
