"""
Reliable Redis-backed review queue.

Data model:
  LIST  pr_review_queue       jobs waiting to run (LPUSH in, BLMOVE out)
  LIST  pr_review_processing  jobs claimed by a worker until ack/nack
  ZSET  pr_review_delayed     retries waiting for their backoff time
  LIST  pr_review_dlq         jobs that exhausted attempts / were poisoned
  STRING pr_delivery:{id}     per-delivery dedup marker with its own TTL
  STRING pr_latest:{repo#pr}  newest head SHA seen for latest-wins coalescing

Legacy jobs shaped as {"delivery_id": ..., "payload": ...} are still read and
normalised to the version-2 envelope when they are retried.
"""

import hashlib
import json
import logging
import random
import time
import uuid

from app.config import get_settings
from app.redis_client import get_redis

logger = logging.getLogger(__name__)

QUEUE_KEY = "pr_review_queue"
PROCESSING_KEY = "pr_review_processing"
DELAYED_KEY = "pr_review_delayed"
DLQ_KEY = "pr_review_dlq"
PROCESSING_SEEN_KEY = "pr_review_processing_seen"

# Kept for compatibility with older deployments / diagnostics.
DEDUP_KEY = "pr_delivery_seen"


class QueueFullError(RuntimeError):
    """Raised when the atomic enqueue sees the queue at its configured cap."""


_ENQUEUE_LUA = """
if redis.call('EXISTS', KEYS[2]) == 1 then
  return 0
end
if redis.call('LLEN', KEYS[1]) >= tonumber(ARGV[3]) then
  return -1
end
redis.call('SET', KEYS[2], '1', 'EX', tonumber(ARGV[2]))
if KEYS[3] ~= '' then
  redis.call('SET', KEYS[3], ARGV[4], 'EX', tonumber(ARGV[2]))
end
redis.call('LPUSH', KEYS[1], ARGV[1])
return 1
"""


def _payload_identity(payload: dict) -> tuple[str | None, str | None, str | None]:
    """Return (idempotency_key, latest_key, head_sha) when extractable."""
    try:
        pr = payload["pull_request"]
        repo = payload["repository"]
        owner = repo["owner"]["login"]
        repo_name = repo["name"]
        pr_number = pr["number"]
        head_sha = pr["head"]["sha"]
    except (KeyError, TypeError):
        return None, None, None
    base = f"{owner}/{repo_name}#{pr_number}"
    return f"{base}@{head_sha}", f"pr_latest:{base}", str(head_sha)


def build_job(delivery_id: str, payload: dict) -> dict:
    idempotency_key, _, _ = _payload_identity(payload)
    return {
        "version": 2,
        "delivery_id": delivery_id,
        "payload": payload,
        "attempt": 0,
        "enqueued_at": time.time(),
        "idempotency_key": idempotency_key or f"delivery:{delivery_id}",
    }


def normalise_job(job: dict) -> dict:
    """Accept legacy and version-2 jobs; always return a version-2 shape."""
    if not isinstance(job, dict):
        return {"version": 2, "delivery_id": "-", "payload": None, "attempt": 0}
    payload = job.get("payload")
    delivery_id = str(job.get("delivery_id") or "-")
    idempotency_key = job.get("idempotency_key")
    if not idempotency_key and isinstance(payload, dict):
        idempotency_key, _, _ = _payload_identity(payload)
    return {
        **job,
        "version": 2,
        "delivery_id": delivery_id,
        "payload": payload,
        "attempt": int(job.get("attempt") or 0),
        "enqueued_at": float(job.get("enqueued_at") or time.time()),
        "idempotency_key": idempotency_key or f"delivery:{delivery_id}",
    }


async def enqueue_review(delivery_id: str, payload: dict) -> bool:
    """
    Atomically dedupe, enforce queue capacity, record latest SHA and enqueue.

    Returns True if enqueued, False for a duplicate delivery. Raises
    QueueFullError at capacity (without marking the delivery as seen, so a
    later GitHub redelivery can still succeed) and propagates Redis errors.
    """
    settings = get_settings()
    r = await get_redis()
    job = build_job(delivery_id, payload)
    _, latest_key, head_sha = _payload_identity(payload)
    result = await r.eval(
        _ENQUEUE_LUA,
        3,
        QUEUE_KEY,
        f"pr_delivery:{delivery_id}",
        latest_key or "",
        json.dumps(job),
        settings.dedup_ttl_seconds,
        settings.max_queue_depth,
        head_sha or "",
    )
    if int(result) == 0:
        logger.info("Duplicate delivery %s — skipping", delivery_id)
        return False
    if int(result) == -1:
        raise QueueFullError("review queue is at capacity")
    logger.info("Enqueued delivery %s", delivery_id)
    return True


async def dequeue_review(timeout: int = 5) -> dict | None:
    """
    Atomically move one job to the processing list.

    The job stays there until ack_review()/nack_review(), so a worker crash
    does not lose it; the reaper eventually returns stale processing jobs.
    """
    r = await get_redis()
    raw = await r.blmove(QUEUE_KEY, PROCESSING_KEY, timeout=timeout, src="RIGHT", dest="LEFT")
    if raw is None:
        return None
    if isinstance(raw, bytes):
        raw = raw.decode()
    try:
        job = normalise_job(json.loads(raw))
    except (json.JSONDecodeError, TypeError, ValueError):
        logger.error("Poison job in queue; moving it to the DLQ")
        await r.lrem(PROCESSING_KEY, 1, raw)
        await r.lpush(DLQ_KEY, json.dumps({
            "version": 2,
            "delivery_id": "-",
            "payload": None,
            "attempt": 0,
            "failed_at": time.time(),
            "error": "invalid JSON job",
            "raw": str(raw)[:2000],
        }))
        return None
    job["_raw"] = raw
    job["processing_started_at"] = time.time()
    return job


async def ack_review(job: dict) -> bool:
    """Remove a successfully handled (or permanently skipped) job."""
    raw = job.get("_raw")
    if not raw:
        return False
    r = await get_redis()
    removed = await r.lrem(PROCESSING_KEY, 1, raw)
    await r.hdel(PROCESSING_SEEN_KEY, str(job.get("delivery_id") or "-"))
    return bool(removed)


async def nack_review(job: dict, error: str) -> str:
    """
    Schedule a bounded retry with exponential backoff, or move to the DLQ.

    Returns "retry" or "dlq".
    """
    settings = get_settings()
    r = await get_redis()
    raw = job.get("_raw")
    if raw:
        await r.lrem(PROCESSING_KEY, 1, raw)
    await r.hdel(PROCESSING_SEEN_KEY, str(job.get("delivery_id") or "-"))

    retry_job = normalise_job({k: v for k, v in job.items() if not k.startswith("_")})
    retry_job.pop("processing_started_at", None)
    retry_job["attempt"] = int(retry_job.get("attempt") or 0) + 1
    retry_job["last_error"] = str(error)[:500]

    if retry_job["attempt"] >= settings.max_job_attempts:
        retry_job["failed_at"] = time.time()
        await r.lpush(DLQ_KEY, json.dumps(retry_job))
        logger.error(
            "Delivery %s moved to DLQ after %d attempts: %s",
            retry_job["delivery_id"], retry_job["attempt"], error,
        )
        return "dlq"

    backoff = settings.retry_backoff_seconds * (2 ** (retry_job["attempt"] - 1))
    backoff += random.uniform(0, min(5.0, backoff * 0.2))
    retry_job["enqueued_at"] = time.time()
    await r.zadd(DELAYED_KEY, {json.dumps(retry_job): time.time() + backoff})
    logger.warning(
        "Delivery %s scheduled for retry %d/%d in %.1fs: %s",
        retry_job["delivery_id"], retry_job["attempt"],
        settings.max_job_attempts, backoff, error,
    )
    return "retry"


async def promote_due_retries(now: float | None = None) -> int:
    """Move due delayed retries back to the main queue. Safe across workers."""
    r = await get_redis()
    current = time.time() if now is None else now
    due = await r.zrangebyscore(DELAYED_KEY, "-inf", current)
    promoted = 0
    for raw in due:
        if isinstance(raw, bytes):
            raw = raw.decode()
        # Only the worker that removes the member promotes it.
        if await r.zrem(DELAYED_KEY, raw):
            await r.lpush(QUEUE_KEY, raw)
            promoted += 1
    return promoted


async def requeue_stale_processing(now: float | None = None) -> int:
    """
    Return jobs abandoned in processing (worker crash/deploy) to the queue.

    A job is only reaped after a reaper has observed it in processing for the
    full visibility timeout, which avoids racing a worker that has just
    claimed it. Reaped jobs count as an attempt and eventually reach the DLQ.
    """
    settings = get_settings()
    r = await get_redis()
    current = time.time() if now is None else now
    raw_jobs = await r.lrange(PROCESSING_KEY, 0, -1)
    reaped = 0
    for raw in raw_jobs:
        if isinstance(raw, bytes):
            raw = raw.decode()
        try:
            job = normalise_job(json.loads(raw))
        except (json.JSONDecodeError, TypeError, ValueError):
            if await r.lrem(PROCESSING_KEY, 1, raw):
                await r.lpush(DLQ_KEY, json.dumps({
                    "version": 2, "delivery_id": "-", "payload": None,
                    "attempt": 0, "failed_at": current,
                    "error": "invalid JSON job in processing",
                    "raw": str(raw)[:2000],
                }))
                reaped += 1
            continue

        delivery_id = str(job.get("delivery_id") or "-")
        created = await r.hsetnx(PROCESSING_SEEN_KEY, delivery_id, str(current))
        if created:
            continue
        seen_at_raw = await r.hget(PROCESSING_SEEN_KEY, delivery_id)
        try:
            seen_at = float(seen_at_raw)
        except (TypeError, ValueError):
            await r.hdel(PROCESSING_SEEN_KEY, delivery_id)
            continue
        if current - seen_at < settings.job_visibility_timeout_seconds:
            continue
        if not await r.lrem(PROCESSING_KEY, 1, raw):
            continue
        await r.hdel(PROCESSING_SEEN_KEY, delivery_id)
        job["_raw"] = raw
        await nack_review(job, "processing visibility timeout exceeded")
        reaped += 1
    if raw_jobs:
        await r.expire(PROCESSING_SEEN_KEY, max(3600, settings.job_visibility_timeout_seconds * 2))
    return reaped


async def queue_depth() -> int:
    """Return current number of jobs waiting in the queue."""
    r = await get_redis()
    return await r.llen(QUEUE_KEY)


async def dlq_depth() -> int:
    r = await get_redis()
    return await r.llen(DLQ_KEY)


def _digest_key(prefix: str, value: str) -> str:
    return f"{prefix}:{hashlib.sha256(value.encode()).hexdigest()}"


async def latest_head_sha(payload: dict) -> str | None:
    _, latest_key, _ = _payload_identity(payload)
    if not latest_key:
        return None
    r = await get_redis()
    value = await r.get(latest_key)
    return value.decode() if isinstance(value, bytes) else value


async def is_stale_payload(payload: dict) -> bool:
    """True when a newer head SHA has been enqueued for the same PR."""
    _, _, head_sha = _payload_identity(payload)
    if not head_sha:
        return False
    latest = await latest_head_sha(payload)
    return bool(latest and latest != head_sha)


async def acquire_review_lock(idempotency_key: str) -> str | None:
    """Claim repo#PR@SHA for one reviewer; returns a token or None if held/done."""
    settings = get_settings()
    r = await get_redis()
    if await r.exists(_digest_key("pr_review_done", idempotency_key)):
        return None
    token = uuid.uuid4().hex
    lock_ttl = max(900, settings.job_visibility_timeout_seconds)
    acquired = await r.set(
        _digest_key("pr_review_lock", idempotency_key), token, nx=True, ex=lock_ttl
    )
    return token if acquired else None


async def release_review_lock(idempotency_key: str, token: str | None) -> None:
    if not token:
        return
    r = await get_redis()
    key = _digest_key("pr_review_lock", idempotency_key)
    # Only release our own lock.
    await r.eval(
        "if redis.call('GET', KEYS[1]) == ARGV[1] then return redis.call('DEL', KEYS[1]) else return 0 end",
        1, key, token,
    )


async def mark_review_done(idempotency_key: str) -> None:
    settings = get_settings()
    r = await get_redis()
    await r.set(
        _digest_key("pr_review_done", idempotency_key), "1",
        ex=settings.dedup_ttl_seconds,
    )
