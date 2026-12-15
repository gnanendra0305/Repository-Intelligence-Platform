"""
API Budget Tracking Service
Module: M2.1 – Collector Improvements (API Budget Tracking)

Implements rigorous API budget tracking for GitHub REST and GraphQL collectors.
Follows the formula:
    Requests = Repositories × Endpoints × Pages
Tracks actual executed network requests, requests avoided via caching, GraphQL point costs,
and rate-limit quota consumption.
"""

import datetime
from typing import Dict, Any, Optional, Set

from ..schemas.mining import APIBudgetDiagnostics


class APIBudgetTracker:
    """
    Session-level tracker for measuring API budget consumption during a mining run.
    Follows: Requests = Repositories × Endpoints × Pages.
    """

    def __init__(self, repositories_count: int = 1):
        # Ensure at least 1 repository is counted so the budget formula stays non-zero.
        self.repositories_count = max(1, repositories_count)
        self.endpoints_called: Set[str] = set()
        self.pages_requested = 0
        self.actual_requests_executed = 0
        self.cached_requests_avoided = 0
        self.graphql_cost_total = 0
        self.rate_limit_remaining: Optional[int] = None
        self.rate_limit_limit: Optional[int] = None
        self.rate_limit_reset: Optional[str] = None

    def record_endpoint_call(
        self,
        endpoint_name: str,
        pages: int = 1,
        from_cache: bool = False,
        graphql_cost: int = 0,
    ) -> None:
        """Records an endpoint request, updating page counters and cache impact."""
        self.endpoints_called.add(endpoint_name.strip().lower())
        safe_pages = max(0, pages)
        self.pages_requested += safe_pages

        if safe_pages > 0:
            if from_cache:
                self.cached_requests_avoided += safe_pages
            else:
                self.actual_requests_executed += safe_pages

        if graphql_cost > 0:
            self.graphql_cost_total += graphql_cost

    def update_rate_limit(
        self,
        remaining: Optional[int],
        limit: Optional[int],
        reset_str: Optional[str],
    ) -> None:
        """Updates latest rate-limit telemetry."""
        if remaining is not None:
            self.rate_limit_remaining = remaining
        if limit is not None:
            self.rate_limit_limit = limit
        if reset_str is not None:
            self.rate_limit_reset = reset_str

    def calculate_budget(self) -> APIBudgetDiagnostics:
        """
        Calculates theoretical and actual budget according to the formula:
        Requests = Repositories × Endpoints × Pages per endpoint.
        Note: `self.pages_requested` tracks total pages summed across the endpoints
        for one repository, so Pages per endpoint = pages_requested / num_endpoints.
        """
        num_endpoints = len(self.endpoints_called)
        if num_endpoints > 0 and self.pages_requested > 0:
            avg_pages = self.pages_requested / num_endpoints
            calculated = round(self.repositories_count * num_endpoints * avg_pages)
            avg_pages_str = f"{avg_pages:.2f}".rstrip("0").rstrip(".")
        elif num_endpoints > 0:
            calculated = 0
            avg_pages_str = "0"
        else:
            num_endpoints = 0
            calculated = 0
            avg_pages_str = "0"

        return APIBudgetDiagnostics(
            repositories_count=self.repositories_count,
            endpoints_called=num_endpoints,
            pages_requested=self.pages_requested,
            calculated_requests=calculated,
            actual_requests_executed=self.actual_requests_executed,
            cached_requests_avoided=self.cached_requests_avoided,
            graphql_cost_total=self.graphql_cost_total,
            rate_limit_remaining=self.rate_limit_remaining,
            rate_limit_limit=self.rate_limit_limit,
            rate_limit_reset=self.rate_limit_reset,
            formula_explanation=(
                f"Requests ({calculated}) = Repositories ({self.repositories_count}) "
                f"× Endpoints ({num_endpoints}) × Pages/Endpoint ({avg_pages_str})"
            ),
        )


class APIBudgetService:
    """Service to create and manage API budget tracking instances."""

    @staticmethod
    def create_tracker(repositories_count: int = 1) -> APIBudgetTracker:
        """Factory method to create a new session budget tracker."""
        return APIBudgetTracker(repositories_count=repositories_count)

    @staticmethod
    def estimate_request_budget(repositories: int, endpoints: int, pages_per_endpoint: int) -> int:
        """Utility method to compute theoretical budget from formula: Repositories × Endpoints × Pages."""
        return max(1, repositories) * max(1, endpoints) * max(1, pages_per_endpoint)


budget_service = APIBudgetService()

