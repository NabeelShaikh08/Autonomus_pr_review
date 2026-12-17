"""
FastAPI webhook server.

POST /webhook  — receives GitHub webhooks, enqueues reviews via Redis
GET  /health   — checks GitHub + Groq reachability
GET  /metrics  — Prometheus metrics
"""

import asyncio
import hashlib
import hmac
import json
import logging
import re
import subprocess
import time as _time
import uuid
from contextlib import asynccontextmanager

from fastapi import FastAPI, Header, HTTPException, Request
from fastapi.responses import JSONResponse, Response

from app.agent import run_review
from app.auth import get_installation_token
from app.config import get_settings
from app.filters import build_diff_text, filter_files
from app.github import get_compare_files, get_pr_details, get_pr_files, post_review
from app.logging_config import configure_logging, set_trace_id
from app.queue import QueueFullError, enqueue_review

logger = logging.getLogger(__name__)

_REVIEW_TIMEOUT_SECONDS = 600  # 10-minute hard cap per review


def _get_version() -> str:
    try:
        return subprocess.check_output(
            ["git", "rev-parse", "--short", "HEAD"],
            stderr=subprocess.DEVNULL,
            text=True,
        ).strip()
    except Exception:
        return "unknown"


# ---------------------------------------------------------------------------
# Lifespan
# ---------------------------------------------------------------------------

@asynccontextmanager
async def lifespan(app: FastAPI):
    settings = get_settings()
    configure_logging(settings.log_level)

    config_errors = settings.validate_runtime_config()
    if config_errors:
        raise RuntimeError(
            "Invalid configuration: " + "; ".join(config_errors)
            + ". Copy .env.example to .env and fill in all values."
        )

    logger.info(
        "PR Reviewer starting up (App ID: %s, version: %s)",
        settings.github_app_id,
        _get_version(),
    )

    # Init database if configured
    from app.db import close_db, init_db
    await init_db()

    # Start queue depth poller
    poller_task = asyncio.create_task(_poll_queue_depth())

    yield

    poller_task.cancel()
    try:
        await poller_task
    except asyncio.CancelledError:
        pass

    await close_db()
    logger.info("PR Reviewer shutting down")


app = FastAPI(
    title="PR Reviewer",
    description="Autonomous PR code reviewer",
    version="2.0.0",
    lifespan=lifespan,
)

# ---------------------------------------------------------------------------
# Signature verification
# ---------------------------------------------------------------------------

def _verify_signature(payload: bytes, signature_header: str | None) -> None:
    if not signature_header:
        raise HTTPException(status_code=401, detail="Missing X-Hub-Signature-256")
    secret = get_settings().github_webhook_secret.encode()
    expected = "sha256=" + hmac.new(secret, payload, hashlib.sha256).hexdigest()
    if not hmac.compare_digest(expected, signature_header):
        raise HTTPException(status_code=401, detail="Invalid webhook signature")


# ---------------------------------------------------------------------------
# Verdict extraction
# ---------------------------------------------------------------------------

_VERDICT_RE = re.compile(r"\b(APPROVED|NEEDS_WORK|CRITICAL)\b")

def _extract_verdict(summary: str) -> str | None:
    m = _VERDICT_RE.search(summary)
    return m.group(1) if m else None


# ---------------------------------------------------------------------------
# Core review orchestration
# ---------------------------------------------------------------------------

async def _handle_pr_event(payload: dict, trace_id: str = "-") -> str:
    """
    Full review pipeline. Called by the worker (or BackgroundTasks in local mode).

    Returns an outcome for queue ack/nack decisions: "posted", "skipped",
    "stale", "duplicate", "permanent_error" or "error" (retryable).
    """
    set_trace_id(trace_id)
    start = _time.monotonic()
    owner = repo_name = ""
    pr_number = 0
    verdict: str | None = None
    comment_count = 0
    error_msg: str | None = None

    try:
        pr = payload["pull_request"]
        repo = payload["repository"]
        installation_id: int = payload["installation"]["id"]
        owner = repo["owner"]["login"]
        repo_name = repo["name"]
        pr_number = pr["number"]
        commit_sha: str = pr["head"]["sha"]
        pr_title: str = pr["title"]
        pr_body: str = pr.get("body") or ""
    except KeyError as e:
        logger.error("Malformed webhook payload — missing key: %s", e)
        return "permanent_error"

    logger.info(
        "Processing PR #%d in %s/%s (commit %s)",
        pr_number, owner, repo_name, commit_sha[:7],
    )

    pr_key = f"{owner}/{repo_name}#{pr_number}"
    idempotency_key = f"{pr_key}@{commit_sha}"
    previous_state: dict | None = None
    incremental = False
    merged: dict | None = None
    current_findings: list[dict] | None = None
    timed_out = False
    lock_token: str | None = None
    outcome = "error"

    async def _refresh_token() -> str:
        return await get_installation_token(installation_id, force_refresh=True)

    try:
        # Latest-wins coalescing: if a newer push was enqueued for this PR,
        # do not spend Groq/GitHub calls reviewing an obsolete head SHA.
        try:
            from app.queue import acquire_review_lock, is_stale_payload
            if await is_stale_payload(payload):
                logger.info("Skipping stale review for %s — newer head SHA queued", idempotency_key)
                from app.metrics import stale_reviews_skipped_total
                stale_reviews_skipped_total.inc()
                verdict = "STALE"
                outcome = "stale"
                return outcome
            lock_token = await acquire_review_lock(idempotency_key)
            if lock_token is None:
                logger.info("Skipping duplicate review for %s", idempotency_key)
                verdict = "DUPLICATE"
                outcome = "duplicate"
                return outcome
        except Exception:
            # Redis is the queue in production; if it is briefly unavailable
            # during local/in-process mode, preserve the old behaviour rather
            # than dropping the review. The queue retry path still protects
            # normal worker processing.
            logger.warning("Review idempotency check unavailable; continuing", exc_info=True)

        token = await get_installation_token(installation_id)

        # Incremental re-review: if we have reviewed this PR before, compare
        # last-reviewed SHA -> current SHA and only re-review what changed.
        # Any doubt (no state, force-push/diverged compare, Redis/GitHub
        # error) falls back to the existing full-PR review.
        raw_files: list[dict] | None = None
        changed_paths: set[str] = set()
        try:
            from app.review_state import get_review_state

            previous_state = await get_review_state(pr_key)
            previous_sha = (previous_state or {}).get("last_sha")
            if previous_sha and previous_sha != commit_sha:
                compare_files = await get_compare_files(
                    owner, repo_name, previous_sha, commit_sha, token,
                    token_refresher=_refresh_token,
                )
                if compare_files is not None:
                    raw_files = compare_files
                    incremental = True
                    from app.metrics import incremental_reviews_total

                    incremental_reviews_total.inc()
                    logger.info(
                        "Incremental review for %s: %s -> %s (%d changed files)",
                        pr_key, previous_sha[:7], commit_sha[:7], len(raw_files),
                    )
        except Exception:
            logger.warning("Incremental state unavailable; full review", exc_info=True)
            raw_files = None
            incremental = False

        if raw_files is None:
            raw_files = await get_pr_files(
                owner, repo_name, pr_number, token, token_refresher=_refresh_token
            )
        for changed in raw_files:
            if isinstance(changed, dict):
                if changed.get("filename"):
                    changed_paths.add(str(changed["filename"]))
                if changed.get("previous_filename"):
                    changed_paths.add(str(changed["previous_filename"]))

        reviewable = filter_files(raw_files)
        summary = ""
        comments: list[dict] = []

        if not reviewable:
            if incremental and previous_state:
                from app.review_state import build_incremental_summary, merge_findings, verdict_for

                merged = merge_findings(
                    previous_state.get("findings") or [], [], changed_paths
                )
                if not merged["fixed"]:
                    # Nothing reviewable changed and nothing was fixed; do
                    # not post a noisy duplicate summary. Still advance the
                    # last-reviewed SHA.
                    logger.info("Incremental push for %s changed nothing reviewable", pr_key)
                    verdict = verdict_for(merged["remaining"])
                    outcome = "skipped"
                    try:
                        from app.queue import mark_review_done
                        from app.review_state import save_review_state

                        await mark_review_done(idempotency_key)
                        await save_review_state(pr_key, commit_sha, merged["remaining"])
                    except Exception:
                        logger.warning("Could not save review state", exc_info=True)
                    return outcome
                summary = build_incremental_summary(
                    previous_sha=previous_state["last_sha"],
                    current_sha=commit_sha,
                    fixed=merged["fixed"],
                    remaining=merged["remaining"],
                    new=[],
                )
                verdict = verdict_for(merged["remaining"])
                comments = []
                current_findings = merged["remaining"]
                comment_count = 0
            else:
                logger.info("PR #%d has no reviewable files — skipping", pr_number)
                verdict = "SKIPPED"
                outcome = "skipped"
                try:
                    from app.queue import mark_review_done
                    from app.review_state import save_review_state

                    await mark_review_done(idempotency_key)
                    await save_review_state(pr_key, commit_sha, [])
                except Exception:
                    logger.warning("Could not mark skipped review as done", exc_info=True)
                return outcome
        else:
            logger.info(
                "Reviewing %d/%d files for PR #%d%s",
                len(reviewable), len(raw_files), pr_number,
                " (incremental)" if incremental else "",
            )
            diff_text, diff_truncated = build_diff_text(reviewable)
            try:
                summary, comments = await asyncio.wait_for(
                    run_review(pr_title, pr_body, diff_text),
                    timeout=_REVIEW_TIMEOUT_SECONDS,
                )
            except TimeoutError:
                timed_out = True
                logger.error(
                    "Review timed out after %ds for %s/%s #%d",
                    _REVIEW_TIMEOUT_SECONDS, owner, repo_name, pr_number,
                )
                summary = (
                    "## PR Review ⏱️ TIMED OUT\n\n"
                    "The review could not be completed within the time limit. "
                    "This usually means the diff is very large or the AI service is under heavy load. "
                    "Please re-open or push a new commit to trigger a fresh review.\n\n"
                    "---\n*Reviewed by [PR Reviewer](https://github.com/NabeelShaikh08/prreview)*"
                )
                comments = []
                verdict = "ERROR"

            if incremental and previous_state and not timed_out:
                from app.review_state import build_incremental_summary, merge_findings, verdict_for

                merged = merge_findings(
                    previous_state.get("findings") or [], comments, changed_paths
                )
                summary = build_incremental_summary(
                    previous_sha=previous_state["last_sha"],
                    current_sha=commit_sha,
                    fixed=merged["fixed"],
                    remaining=merged["remaining"],
                    new=merged["new"],
                )
                verdict = verdict_for(merged["remaining"] + merged["new"])
                # Only genuinely new findings get inline comments; remaining
                # findings are listed in the summary to avoid duplicates.
                comments = merged["new"]
                current_findings = merged["remaining"] + merged["new"]
                if merged["fixed"]:
                    from app.metrics import findings_fixed_total

                    findings_fixed_total.inc(len(merged["fixed"]))
            elif not timed_out:
                verdict = _extract_verdict(summary)
                current_findings = comments

            comment_count = len(comments)
            if diff_truncated and not incremental:
                summary += (
                    "\n\n> ⚠️ **Note:** This PR's diff was too large to review in full. "
                    "Some files may not have been included in this review."
                )

        # Final stale check: a newer commit may have arrived while the
        # specialists were running. Prefer the queue's latest marker and
        # GitHub's current head; if either says this SHA is obsolete, do not
        # post a misleading review.
        try:
            from app.queue import is_stale_payload
            stale = await is_stale_payload(payload)
        except Exception:
            stale = False
        if not stale:
            try:
                details = await get_pr_details(
                    owner, repo_name, pr_number, token, token_refresher=_refresh_token
                )
                current_sha = ((details.get("head") or {}).get("sha"))
                if details.get("state") != "open" or (current_sha and current_sha != commit_sha):
                    stale = True
            except Exception:
                logger.warning("Could not verify current PR head before posting", exc_info=True)
        if stale:
            logger.info("Not posting stale review for %s", idempotency_key)
            from app.metrics import stale_reviews_skipped_total
            stale_reviews_skipped_total.inc()
            verdict = "STALE"
            outcome = "stale"
            return outcome

        await post_review(
            owner=owner,
            repo=repo_name,
            pr_number=pr_number,
            commit_sha=commit_sha,
            token=token,
            summary=summary,
            comments=comments,
            token_refresher=_refresh_token,
        )

        logger.info(
            "Review posted for %s/%s #%d — verdict=%s comments=%d",
            owner, repo_name, pr_number, verdict, comment_count,
        )

        # Metrics
        from app.metrics import review_latency_seconds, reviews_total
        reviews_total.labels(verdict=verdict or "UNKNOWN").inc()
        review_latency_seconds.observe(_time.monotonic() - start)
        outcome = "posted"
        try:
            from app.queue import mark_review_done

            await mark_review_done(idempotency_key)
            if current_findings is not None and not timed_out:
                from app.review_state import save_review_state

                await save_review_state(pr_key, commit_sha, current_findings)
        except Exception:
            logger.warning("Could not mark review as done / save state", exc_info=True)

    except Exception as exc:
        error_msg = str(exc)
        logger.exception(
            "Unhandled error while reviewing %s/%s #%d",
            owner, repo_name, pr_number,
        )
        from app.metrics import reviews_total
        reviews_total.labels(verdict="ERROR").inc()
        outcome = "error"

    finally:
        from app.db import log_review
        latency_ms = int((_time.monotonic() - start) * 1000)
        await log_review(
            delivery_id=trace_id,
            repo_owner=owner,
            repo_name=repo_name,
            pr_number=pr_number,
            verdict=verdict,
            comment_count=comment_count,
            latency_ms=latency_ms,
            error=error_msg,
        )
        if lock_token:
            try:
                from app.queue import release_review_lock
                await release_review_lock(idempotency_key, lock_token)
            except Exception:
                logger.warning("Could not release review lock", exc_info=True)
    return outcome


# ---------------------------------------------------------------------------
# Webhook endpoint
# ---------------------------------------------------------------------------

@app.post("/webhook", status_code=202)
async def webhook(
    request: Request,
    x_hub_signature_256: str | None = Header(default=None),
    x_github_event: str | None = Header(default=None),
    x_github_delivery: str | None = Header(default=None),
) -> JSONResponse:
    payload_bytes = await request.body()

    # Security: verify before parsing
    _verify_signature(payload_bytes, x_hub_signature_256)

    # Track all received webhooks
    from app.metrics import webhooks_received_total

    if x_github_event != "pull_request":
        logger.debug("Ignoring event: %s", x_github_event)
        webhooks_received_total.labels(event=x_github_event or "", action="").inc()
        return JSONResponse({"status": "ignored", "event": x_github_event}, status_code=202)

    try:
        payload = json.loads(payload_bytes)
    except json.JSONDecodeError:
        raise HTTPException(status_code=400, detail="Invalid JSON payload") from None

    action: str = payload.get("action", "")
    webhooks_received_total.labels(event="pull_request", action=action).inc()

    if action not in {"opened", "synchronize", "reopened"}:
        logger.debug("Ignoring pull_request action: %s", action)
        return JSONResponse({"status": "ignored", "action": action}, status_code=202)

    if "installation" not in payload:
        logger.error("No installation in payload — is this a GitHub App webhook?")
        raise HTTPException(
            status_code=400,
            detail="Missing installation field. Configure this webhook via a GitHub App.",
        )

    delivery_id = x_github_delivery or str(uuid.uuid4())
    set_trace_id(delivery_id)

    # Overflow protection: reject if queue is too deep
    from app.queue import queue_depth
    try:
        depth = await queue_depth()
        max_depth = get_settings().max_queue_depth
        if depth >= max_depth:
            logger.warning(
                "Queue depth %d >= limit %d — rejecting delivery %s",
                depth, max_depth, delivery_id,
            )
            raise HTTPException(
                status_code=503,
                detail="Reviewer is busy — too many pending reviews. Please retry later.",
            )
    except HTTPException:
        raise
    except Exception:
        if not get_settings().allow_inprocess_fallback:
            raise HTTPException(
                status_code=503,
                detail="Review queue unavailable. Please retry later.",
            ) from None
        # Redis unavailable — local/dev fallback handles it below.

    # Enqueue via Redis if available, else run in-process (local/test mode)
    try:
        enqueued = await enqueue_review(delivery_id, payload)
        if not enqueued:
            from app.metrics import duplicates_skipped_total
            duplicates_skipped_total.inc()
            return JSONResponse(
                {"status": "duplicate", "delivery_id": delivery_id},
                status_code=202,
            )
    except QueueFullError:
        raise HTTPException(
            status_code=503,
            detail="Reviewer is busy — too many pending reviews. Please retry later.",
        ) from None
    except Exception:
        if not get_settings().allow_inprocess_fallback:
            raise HTTPException(
                status_code=503,
                detail="Review queue unavailable. Please retry later.",
            ) from None
        # Redis unavailable — fall back to in-process background task
        logger.warning("Redis unavailable — falling back to in-process review")
        import asyncio as _asyncio
        _asyncio.create_task(_handle_pr_event(payload, delivery_id))

    return JSONResponse({"status": "accepted", "delivery_id": delivery_id}, status_code=202)


# ---------------------------------------------------------------------------
# Health checks
# ---------------------------------------------------------------------------

_health_cache: tuple[float, dict[str, str]] | None = None
_HEALTH_CACHE_SECONDS = 15


async def _dependency_checks() -> dict[str, str]:
    """Run dependency checks in parallel, cached briefly to avoid amplification."""
    global _health_cache
    now = _time.monotonic()
    if _health_cache and now - _health_cache[0] < _HEALTH_CACHE_SECONDS:
        return dict(_health_cache[1])

    import httpx

    async def _check_url(url: str, ok_statuses: set[int] | None = None) -> str:
        try:
            async with httpx.AsyncClient() as client:
                response = await client.get(url, timeout=5)
            if ok_statuses is not None:
                return "ok" if response.status_code in ok_statuses else "degraded"
            return "ok" if response.status_code < 500 else "degraded"
        except Exception:
            return "unreachable"

    async def _check_redis() -> tuple[str, str]:
        from app.queue import queue_depth
        from app.redis_client import get_redis
        try:
            redis = await get_redis()
            await redis.ping()
            return "ok", str(await queue_depth())
        except Exception:
            return "unreachable", "unavailable"

    async def _check_postgres() -> tuple[str, str | None]:
        from app.db import _pool as db_pool
        try:
            if db_pool is None:
                return "not_configured", None
            async with db_pool.acquire() as conn:
                await conn.fetchval("SELECT 1")
            return "ok", None
        except Exception:
            return "unreachable", None

    github, groq, (redis, queue_depth_value), (postgres, _) = await asyncio.gather(
        _check_url("https://api.github.com", {200, 301}),
        _check_url("https://api.groq.com"),
        _check_redis(),
        _check_postgres(),
    )
    checks = {
        "github": github,
        "groq": groq,
        "redis": redis,
        "queue_depth": queue_depth_value,
        "postgres": postgres,
    }
    _health_cache = (now, dict(checks))
    return checks


def _overall_health(checks: dict[str, str]) -> str:
    return "ok" if all(
        checks.get(key) in ("ok", "not_configured")
        for key in ("github", "groq", "redis", "postgres")
    ) else "degraded"


@app.get("/health/live")
async def health_live() -> JSONResponse:
    """Cheap liveness check: the process is up and able to serve HTTP."""
    return JSONResponse({"status": "ok"})


@app.get("/health/ready")
async def health_ready() -> JSONResponse:
    """Readiness check with a truthful HTTP status for load balancers."""
    checks = await _dependency_checks()
    overall = _overall_health(checks)
    return JSONResponse(
        {"status": overall, "checks": checks},
        status_code=200 if overall == "ok" else 503,
    )


@app.get("/health")
async def health() -> JSONResponse:
    """Backward-compatible health response (always HTTP 200)."""
    checks = await _dependency_checks()
    return JSONResponse({"status": _overall_health(checks), "checks": checks})


# ---------------------------------------------------------------------------
# Metrics endpoint
# ---------------------------------------------------------------------------

@app.get("/metrics")
async def metrics() -> Response:
    from app.metrics import CONTENT_TYPE_LATEST, generate_latest
    return Response(generate_latest(), media_type=CONTENT_TYPE_LATEST)


# ---------------------------------------------------------------------------
# Background queue depth poller
# ---------------------------------------------------------------------------

async def _poll_queue_depth() -> None:
    from app.metrics import dlq_depth_gauge, queue_depth_gauge
    from app.queue import dlq_depth, queue_depth
    while True:
        try:
            queue_depth_gauge.set(await queue_depth())
            dlq_depth_gauge.set(await dlq_depth())
        except Exception:
            pass
        await asyncio.sleep(15)
