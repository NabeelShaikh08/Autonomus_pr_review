"""
Standalone async worker process.

Pulls jobs from the Redis queue and runs PR reviews concurrently.
Deploy as a separate Railway service with start command: python -m app.worker

Graceful shutdown: on SIGTERM/SIGINT, stops accepting new jobs and
waits for all in-flight reviews to complete before exiting.
"""

import asyncio
import logging
import signal

from app.config import get_settings
from app.logging_config import configure_logging, set_trace_id
from app.queue import (
    ack_review,
    dequeue_review,
    dlq_depth,
    nack_review,
    promote_due_retries,
    requeue_stale_processing,
)

logger = logging.getLogger(__name__)

_shutdown = asyncio.Event()


def _handle_signal(sig, frame):
    logger.info("Received signal %s — initiating graceful shutdown", sig)
    _shutdown.set()


async def run_worker(concurrency: int = 3) -> None:
    if concurrency < 1:
        raise ValueError("worker concurrency must be at least 1")

    # Import here to avoid circular imports at module level
    from app.main import _handle_pr_event
    from app.metrics import (
        dlq_depth_gauge,
        jobs_dlq_total,
        jobs_retried_total,
        worker_inflight_jobs,
    )

    semaphore = asyncio.Semaphore(concurrency)
    in_flight: set[asyncio.Task] = set()

    async def _ack(job: dict) -> None:
        if not job.get("_raw"):
            return
        try:
            await ack_review(job)
        except Exception:
            # The reaper will recover the job if this ack was lost. Review
            # idempotency prevents a duplicate post for the same head SHA.
            logger.exception("Failed to ack review job")

    async def _nack(job: dict, error: str) -> None:
        if not job.get("_raw"):
            return
        try:
            outcome = await nack_review(job, error)
            if outcome == "dlq":
                jobs_dlq_total.inc()
            else:
                jobs_retried_total.inc()
        except Exception:
            logger.exception("Failed to schedule review job retry; reaper will recover it")

    async def process_one(job: dict) -> None:
        """Process one job. The caller has already acquired the semaphore."""
        try:
            delivery_id = job.get("delivery_id", "-")
            payload = job.get("payload")
            if not isinstance(payload, dict):
                logger.error("Skipping malformed job for delivery %s", delivery_id)
                await _ack(job)
                return
            set_trace_id(str(delivery_id))
            logger.info(
                "Processing delivery %s (attempt %d)",
                delivery_id, int(job.get("attempt") or 0) + 1,
            )
            status = await _handle_pr_event(payload, str(delivery_id))
            if status == "error":
                await _nack(job, "review pipeline returned error")
            else:
                await _ack(job)
        except Exception as exc:
            logger.exception("Worker job failed")
            await _nack(job, str(exc) or exc.__class__.__name__)
        finally:
            semaphore.release()

    async def maintenance_loop() -> None:
        """Promote due retries and reap abandoned processing jobs."""
        while not _shutdown.is_set():
            await asyncio.sleep(15)
            if _shutdown.is_set():
                break
            try:
                await promote_due_retries()
                await requeue_stale_processing()
                dlq_depth_gauge.set(await dlq_depth())
            except Exception:
                logger.exception("Queue maintenance failed; will retry")

    def _task_done(task: asyncio.Task) -> None:
        in_flight.discard(task)
        worker_inflight_jobs.set(len(in_flight))
        if not task.cancelled() and task.exception() is not None:
            logger.error("Worker task ended with an error", exc_info=task.exception())

    logger.info("Worker started (concurrency=%d)", concurrency)
    maintenance_task = asyncio.create_task(maintenance_loop())

    while not _shutdown.is_set():
        # Acquire before dequeuing so this worker never prefetches more jobs
        # than it can run. This preserves queue depth/fairness for other
        # workers and bounds the number of jobs held only in memory.
        await semaphore.acquire()
        if _shutdown.is_set():
            semaphore.release()
            break

        try:
            job = await dequeue_review(timeout=2)
        except Exception:
            semaphore.release()
            logger.exception("Failed to dequeue review job; retrying shortly")
            await asyncio.sleep(1)
            continue

        if job is None:
            semaphore.release()
            continue

        task = asyncio.create_task(process_one(job))
        in_flight.add(task)
        worker_inflight_jobs.set(len(in_flight))
        task.add_done_callback(_task_done)

    maintenance_task.cancel()
    try:
        await maintenance_task
    except asyncio.CancelledError:
        pass

    # Drain in-flight tasks before exiting
    if in_flight:
        logger.info("Draining %d in-flight tasks before shutdown", len(in_flight))
        await asyncio.gather(*in_flight, return_exceptions=True)

    logger.info("Worker shutdown complete")


async def _run_worker_with_services(concurrency: int, metrics_port: int) -> None:
    """Initialise worker-owned services, run, then close them cleanly."""
    from app.db import close_db, init_db

    if metrics_port:
        try:
            from prometheus_client import start_http_server

            start_http_server(metrics_port)
            logger.info("Worker metrics listening on port %d", metrics_port)
        except Exception:
            # Metrics must never prevent reviews from running.
            logger.exception("Failed to start worker metrics server")

    await init_db()
    try:
        await run_worker(concurrency=concurrency)
    finally:
        await close_db()


def main() -> None:
    settings = get_settings()
    configure_logging(settings.log_level)

    errors = settings.validate_runtime_config()
    if errors:
        raise RuntimeError("Invalid worker configuration: " + "; ".join(errors))

    signal.signal(signal.SIGTERM, _handle_signal)
    signal.signal(signal.SIGINT, _handle_signal)

    asyncio.run(
        _run_worker_with_services(
            concurrency=settings.worker_concurrency,
            metrics_port=settings.worker_metrics_port,
        )
    )


if __name__ == "__main__":
    main()
