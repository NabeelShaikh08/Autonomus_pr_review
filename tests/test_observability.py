"""Static validation for Prometheus/Grafana configuration as code."""

import json
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def test_prometheus_scrapes_web_and_worker_with_alerts():
    config = (ROOT / "observability/prometheus.yml").read_text()
    alerts = (ROOT / "observability/alerts.yml").read_text()

    assert "job_name: pr-guard-web" in config
    assert "host.docker.internal:8000" in config
    assert "job_name: pr-guard-worker" in config
    assert "host.docker.internal:8001" in config
    assert "alerts.yml" in config
    assert "PRGuardQueueBacklog" in alerts
    assert "PRGuardWorkerDown" in alerts


def test_grafana_dashboard_covers_core_metrics():
    dashboard_path = (
        ROOT / "observability/grafana/dashboards/pr-guard-overview.json"
    )
    dashboard = json.loads(dashboard_path.read_text())
    expressions = "\n".join(
        target.get("expr", "")
        for panel in dashboard["panels"]
        for target in panel.get("targets", [])
    )

    assert dashboard["uid"] == "pr-guard-overview"
    assert len(dashboard["panels"]) >= 10
    for metric in (
        "prreviewer_reviews_total",
        "prreviewer_review_latency_seconds_bucket",
        "prreviewer_queue_depth",
        "prreviewer_worker_inflight_jobs",
        "prreviewer_agent_comments_total",
        "prreviewer_agent_latency_seconds_bucket",
        "prreviewer_agent_timeouts_total",
        "prreviewer_github_errors_total",
        "prreviewer_groq_errors_total",
    ):
        assert metric in expressions


def test_observability_compose_binds_localhost_and_provisions_grafana():
    compose = (ROOT / "docker-compose.observability.yml").read_text()

    assert "127.0.0.1:9090:9090" in compose
    assert "127.0.0.1:3000:3000" in compose
    assert "observability/grafana/provisioning" in compose
    assert "observability/grafana/dashboards" in compose
    assert "GRAFANA_ADMIN_PASSWORD" in compose
