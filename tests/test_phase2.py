"""Phase 2 reliable queue processing tests with an in-memory Redis fake."""

import json
import time
from unittest.mock import AsyncMock, patch

import pytest

from app import queue


def payload(sha="abc123"):
    return {
        "action": "synchronize",
        "installation": {"id": 1},
        "repository": {"name": "repo", "owner": {"login": "owner"}},
        "pull_request": {
            "number": 7,
            "title": "Change",
            "body": "",
            "head": {"sha": sha},
        },
    }


class FakeRedis:
    def __init__(self):
        self.strings = {}
        self.lists = {}
        self.zsets = {}
        self.hashes = {}

    async def eval(self, script, numkeys, *keys_and_args):
        keys = keys_and_args[:numkeys]
        args = keys_and_args[numkeys:]
        if "LLEN" in script:  # atomic enqueue
            queue_key, delivery_key, latest_key = keys
            job, _ttl, max_depth, head_sha = args
            if delivery_key in self.strings:
                return 0
            if len(self.lists.get(queue_key, [])) >= int(max_depth):
                return -1
            self.strings[delivery_key] = "1"
            if latest_key:
                self.strings[latest_key] = head_sha
            self.lists.setdefault(queue_key, []).insert(0, job)
            return 1
        # lock release
        key = keys[0]
        if self.strings.get(key) == args[0]:
            del self.strings[key]
            return 1
        return 0

    async def blmove(self, first_list, second_list, timeout=0, **kwargs):
        # redis-py passes src=/dest= as side names; accept both spellings.
        items = self.lists.get(first_list, [])
        if not items:
            return None
        raw = items.pop()  # RIGHT
        self.lists.setdefault(second_list, []).insert(0, raw)  # LEFT
        return raw

    async def lpush(self, key, value):
        self.lists.setdefault(key, []).insert(0, value)
        return len(self.lists[key])

    async def llen(self, key):
        return len(self.lists.get(key, []))

    async def lrem(self, key, count, value):
        items = self.lists.get(key, [])
        removed = 0
        while value in items and removed < abs(count):
            items.remove(value)
            removed += 1
        return removed

    async def lrange(self, key, start, end):
        items = self.lists.get(key, [])
        return items[start:] if end == -1 else items[start:end + 1]

    async def zadd(self, key, mapping):
        self.zsets.setdefault(key, {}).update(mapping)
        return len(mapping)

    async def zrangebyscore(self, key, minimum, maximum):
        return [member for member, score in self.zsets.get(key, {}).items() if score <= maximum]

    async def zrem(self, key, member):
        return 1 if self.zsets.get(key, {}).pop(member, None) is not None else 0

    async def hsetnx(self, key, field, value):
        h = self.hashes.setdefault(key, {})
        if field in h:
            return 0
        h[field] = value
        return 1

    async def hget(self, key, field):
        return self.hashes.get(key, {}).get(field)

    async def hdel(self, key, field):
        return 1 if self.hashes.get(key, {}).pop(field, None) is not None else 0

    async def expire(self, key, ttl):
        return True

    async def get(self, key):
        return self.strings.get(key)

    async def set(self, key, value, nx=False, ex=None):
        if nx and key in self.strings:
            return None
        self.strings[key] = value
        return True

    async def exists(self, key):
        return 1 if key in self.strings else 0


@pytest.fixture
def fake_redis():
    fake = FakeRedis()
    with patch.object(queue, "get_redis", new=AsyncMock(return_value=fake)):
        yield fake


@pytest.mark.asyncio
async def test_atomic_enqueue_dedupes_and_records_latest_sha(fake_redis):
    assert await queue.enqueue_review("d1", payload("sha1")) is True
    assert await queue.enqueue_review("d1", payload("sha1")) is False
    assert await queue.queue_depth() == 1
    job = json.loads(fake_redis.lists[queue.QUEUE_KEY][0])
    assert job["version"] == 2
    assert job["attempt"] == 0
    assert job["idempotency_key"] == "owner/repo#7@sha1"
    assert await queue.is_stale_payload(payload("sha1")) is False
    assert await queue.enqueue_review("d2", payload("sha2")) is True
    assert await queue.is_stale_payload(payload("sha1")) is True
    assert await queue.is_stale_payload(payload("sha2")) is False


@pytest.mark.asyncio
async def test_queue_full_does_not_mark_delivery_seen(fake_redis, monkeypatch):
    settings = queue.get_settings()
    monkeypatch.setattr(settings, "max_queue_depth", 1)
    assert await queue.enqueue_review("d1", payload()) is True
    with pytest.raises(queue.QueueFullError):
        await queue.enqueue_review("d2", payload())
    assert "pr_delivery:d2" not in fake_redis.strings


@pytest.mark.asyncio
async def test_dequeue_moves_to_processing_and_ack_removes(fake_redis):
    await queue.enqueue_review("d1", payload())
    job = await queue.dequeue_review(timeout=0)
    assert job["delivery_id"] == "d1"
    assert await queue.queue_depth() == 0
    assert len(fake_redis.lists[queue.PROCESSING_KEY]) == 1
    assert await queue.ack_review(job) is True
    assert fake_redis.lists[queue.PROCESSING_KEY] == []


@pytest.mark.asyncio
async def test_legacy_job_is_normalised(fake_redis):
    fake_redis.lists[queue.QUEUE_KEY] = [
        json.dumps({"delivery_id": "old", "payload": payload()})
    ]
    job = await queue.dequeue_review(timeout=0)
    assert job["version"] == 2
    assert job["attempt"] == 0
    assert job["idempotency_key"] == "owner/repo#7@abc123"


@pytest.mark.asyncio
async def test_poison_job_goes_to_dlq(fake_redis):
    fake_redis.lists[queue.QUEUE_KEY] = ["not-json"]
    assert await queue.dequeue_review(timeout=0) is None
    assert await queue.dlq_depth() == 1
    assert fake_redis.lists[queue.PROCESSING_KEY] == []


@pytest.mark.asyncio
async def test_nack_retries_with_backoff_then_dlq(fake_redis, monkeypatch):
    settings = queue.get_settings()
    monkeypatch.setattr(settings, "max_job_attempts", 2)
    monkeypatch.setattr(settings, "retry_backoff_seconds", 30)
    await queue.enqueue_review("d1", payload())
    job = await queue.dequeue_review(timeout=0)

    assert await queue.nack_review(job, "boom") == "retry"
    assert fake_redis.lists[queue.PROCESSING_KEY] == []
    delayed = fake_redis.zsets[queue.DELAYED_KEY]
    assert len(delayed) == 1
    (raw, score), = delayed.items()
    assert score > time.time() + 20
    retry_job = json.loads(raw)
    assert retry_job["attempt"] == 1
    assert retry_job["last_error"] == "boom"

    assert await queue.promote_due_retries(now=score + 1) == 1
    job2 = await queue.dequeue_review(timeout=0)
    assert job2["attempt"] == 1
    assert await queue.nack_review(job2, "boom again") == "dlq"
    assert await queue.dlq_depth() == 1


@pytest.mark.asyncio
async def test_reaper_requeues_abandoned_processing_job(fake_redis, monkeypatch):
    settings = queue.get_settings()
    monkeypatch.setattr(settings, "job_visibility_timeout_seconds", 120)
    await queue.enqueue_review("d1", payload())
    await queue.dequeue_review(timeout=0)  # claimed, then worker "dies"

    start = time.time()
    assert await queue.requeue_stale_processing(now=start) == 0  # first sighting
    assert await queue.requeue_stale_processing(now=start + 60) == 0
    assert await queue.requeue_stale_processing(now=start + 121) == 1
    assert fake_redis.lists[queue.PROCESSING_KEY] == []
    # Reaped job is scheduled as a retry, not lost.
    assert len(fake_redis.zsets[queue.DELAYED_KEY]) == 1


@pytest.mark.asyncio
async def test_review_lock_and_done_marker_are_idempotent(fake_redis):
    key = "owner/repo#7@abc123"
    token = await queue.acquire_review_lock(key)
    assert token
    assert await queue.acquire_review_lock(key) is None
    await queue.release_review_lock(key, "wrong-token")
    assert await queue.acquire_review_lock(key) is None
    await queue.mark_review_done(key)
    await queue.release_review_lock(key, token)
    # Even after the lock is released, a completed SHA is not reviewed again.
    assert await queue.acquire_review_lock(key) is None
