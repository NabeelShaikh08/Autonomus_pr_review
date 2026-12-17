"""
Prometheus metrics for the PR reviewer.
Exposed at GET /metrics.
"""

from prometheus_client import (
    CONTENT_TYPE_LATEST,
    Counter,
    Gauge,
    Histogram,
    generate_latest,
)

__all__ = [
    "reviews_total",
    "github_errors_total",
    "groq_errors_total",
    "webhooks_received_total",
    "duplicates_skipped_total",
    "review_latency_seconds",
    "queue_depth_gauge",
    "agent_comments_total",
    "agent_latency_seconds",
    "agent_timeouts_total",
    "worker_inflight_jobs",
    "jobs_retried_total",
    "jobs_dlq_total",
    "stale_reviews_skipped_total",
    "dlq_depth_gauge",
    "incremental_reviews_total",
    "findings_fixed_total",
    "generate_latest",
    "CONTENT_TYPE_LATEST",
]

reviews_total = Counter(
    "prreviewer_reviews_total",
    "Total reviews completed",
    ["verdict"],
)

github_errors_total = Counter(
    "prreviewer_github_errors_total",
    "GitHub API errors by HTTP status code",
    ["status_code"],
)

groq_errors_total = Counter(
    "prreviewer_groq_errors_total",
    "Groq API errors by error type",
    ["error_type"],
)

webhooks_received_total = Counter(
    "prreviewer_webhooks_received_total",
    "Webhooks received by event and action",
    ["event", "action"],
)

duplicates_skipped_total = Counter(
    "prreviewer_duplicates_skipped_total",
    "Duplicate webhook deliveries skipped",
)

review_latency_seconds = Histogram(
    "prreviewer_review_latency_seconds",
    "End-to-end review latency in seconds",
    buckets=[5, 10, 20, 30, 60, 120, 300],
)

queue_depth_gauge = Gauge(
    "prreviewer_queue_depth",
    "Current number of jobs waiting in the Redis review queue",
)

agent_comments_total = Counter(
    "prreviewer_agent_comments_total",
    "Comments flagged per specialist agent and risk level",
    ["agent", "risk"],
)

agent_latency_seconds = Histogram(
    "prreviewer_agent_latency_seconds",
    "Per-agent wall-clock time in seconds",
    ["agent"],
    buckets=[1, 5, 10, 20, 30, 60, 120, 180],
)

agent_timeouts_total = Counter(
    "prreviewer_agent_timeouts_total",
    "Number of times a specialist or coordinator agent timed out",
    ["agent"],
)


worker_inflight_jobs = Gauge(
    "prreviewer_worker_inflight_jobs",
    "Reviews currently running in this worker process",
)


jobs_retried_total = Counter(
    "prreviewer_jobs_retried_total",
    "Review jobs scheduled for a retry",
)

jobs_dlq_total = Counter(
    "prreviewer_jobs_dlq_total",
    "Review jobs moved to the dead-letter queue",
)

stale_reviews_skipped_total = Counter(
    "prreviewer_stale_reviews_skipped_total",
    "Reviews skipped because a newer head SHA superseded them",
)

dlq_depth_gauge = Gauge(
    "prreviewer_dlq_depth",
    "Current number of jobs in the dead-letter queue",
)

incremental_reviews_total = Counter(
    "prreviewer_incremental_reviews_total",
    "Reviews run incrementally against the last reviewed SHA",
)

findings_fixed_total = Counter(
    "prreviewer_findings_fixed_total",
    "Previous findings confirmed fixed on a later push",
)
