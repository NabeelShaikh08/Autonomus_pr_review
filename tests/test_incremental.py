"""Incremental re-review: fixed / remaining / new finding merge."""

from unittest.mock import AsyncMock, patch

import pytest

from app import review_state
from app.review_state import (
    build_incremental_summary,
    fingerprint,
    merge_findings,
    verdict_for,
)


def finding(path, line, body, risk="MEDIUM"):
    return {"path": path, "line": line, "body": body, "risk": risk}


def test_five_findings_two_fixed_three_remaining():
    previous = [
        finding("a.py", 10, "SQL injection risk"),
        finding("a.py", 20, "Missing null check"),
        finding("b.py", 5, "Hardcoded secret"),
        finding("c.py", 7, "Inefficient loop"),
        finding("d.py", 3, "No tests for edge case"),
    ]
    # User changed a.py and b.py; re-review of those files now reports only
    # the still-present a.py null-check issue (line moved 20 -> 24).
    new = [finding("a.py", 24, "Missing null check")]
    merged = merge_findings(previous, new, {"a.py", "b.py"})

    assert {f["body"] for f in merged["fixed"]} == {
        "SQL injection risk",
        "Hardcoded secret",
    }
    assert {f["body"] for f in merged["remaining"]} == {
        "Missing null check",
        "Inefficient loop",
        "No tests for edge case",
    }
    assert merged["new"] == []
    # Remaining version uses the fresh line number.
    remaining_a = [f for f in merged["remaining"] if f["path"] == "a.py"][0]
    assert remaining_a["line"] == 24


def test_new_finding_in_changed_file_is_new_not_duplicate():
    previous = [finding("a.py", 10, "SQL injection risk")]
    new = [
        finding("a.py", 10, "SQL injection risk"),
        finding("a.py", 30, "New race condition", risk="HIGH"),
    ]
    merged = merge_findings(previous, new, {"a.py"})
    assert merged["fixed"] == []
    assert len(merged["remaining"]) == 1
    assert [f["body"] for f in merged["new"]] == ["New race condition"]
    assert verdict_for(merged["remaining"] + merged["new"]) == "CRITICAL"


def test_fingerprint_ignores_line_movement_and_formatting():
    a = finding("a.py", 10, "**Missing** null-check!")
    b = finding("a.py", 99, "missing null check")
    assert fingerprint(a) == fingerprint(b)


def test_summary_reports_fixed_remaining_new_counts():
    summary = build_incremental_summary(
        previous_sha="1111111aaaa",
        current_sha="2222222bbbb",
        fixed=[finding("a.py", 1, "Fixed thing")],
        remaining=[finding("b.py", 2, "Still broken")],
        new=[],
    )
    assert "1 fixed · 1 remaining · 0 new" in summary
    assert "Fixed since last review" in summary
    assert "Still remaining" in summary
    assert "NEEDS_WORK" in summary


def test_all_fixed_is_approved():
    merged = merge_findings(
        [finding("a.py", 1, "Bug")], [], {"a.py"}
    )
    assert len(merged["fixed"]) == 1
    assert verdict_for(merged["remaining"] + merged["new"]) == "APPROVED"


@pytest.mark.asyncio
async def test_review_state_round_trip():
    store = {}

    class FakeRedis:
        async def get(self, key):
            return store.get(key)

        async def set(self, key, value, ex=None):
            store[key] = value
            return True

    with patch.object(
        review_state, "get_redis", new=AsyncMock(return_value=FakeRedis())
    ):
        assert await review_state.get_review_state("owner/repo#7") is None
        await review_state.save_review_state(
            "owner/repo#7", "abc123", [finding("a.py", 1, "Bug")]
        )
        state = await review_state.get_review_state("owner/repo#7")
    assert state["last_sha"] == "abc123"
    assert state["findings"][0]["body"] == "Bug"
    assert state["findings"][0]["fingerprint"]


@pytest.mark.asyncio
async def test_incremental_flow_posts_summary_without_duplicate_inline():
    from app import main

    payload = {
        "action": "synchronize",
        "installation": {"id": 1},
        "repository": {"name": "repo", "owner": {"login": "owner"}},
        "pull_request": {
            "number": 7,
            "title": "Change",
            "body": "",
            "head": {"sha": "newsha222"},
        },
    }
    previous = [
        finding("a.py", 10, "SQL injection risk"),
        finding("a.py", 20, "Missing null check"),
        finding("b.py", 5, "Hardcoded secret"),
        finding("c.py", 7, "Inefficient loop"),
        finding("d.py", 3, "No tests for edge case"),
    ]
    compare_files = [
        {"filename": "a.py", "status": "modified", "patch": "@@ -1 +1 @@\n+x"},
        {"filename": "b.py", "status": "modified", "patch": "@@ -1 +1 @@\n+y"},
    ]
    post_mock = AsyncMock()
    save_mock = AsyncMock()
    with patch.object(main, "get_installation_token", new=AsyncMock(return_value="tok")), \
         patch.object(main, "get_compare_files", new=AsyncMock(return_value=compare_files)), \
         patch.object(main, "get_pr_files", new=AsyncMock(side_effect=AssertionError("full fetch used"))), \
         patch.object(main, "run_review", new=AsyncMock(return_value=(
             "summary", [finding("a.py", 24, "Missing null check")]
         ))), \
         patch.object(main, "get_pr_details", new=AsyncMock(return_value={
             "state": "open", "head": {"sha": "newsha222"}
         })), \
         patch.object(main, "post_review", new=post_mock), \
         patch("app.queue.is_stale_payload", new=AsyncMock(return_value=False)), \
         patch("app.queue.acquire_review_lock", new=AsyncMock(return_value="lock")), \
         patch("app.queue.release_review_lock", new=AsyncMock()), \
         patch("app.queue.mark_review_done", new=AsyncMock()), \
         patch("app.review_state.get_review_state", new=AsyncMock(return_value={
             "last_sha": "oldsha111", "findings": previous
         })), \
         patch("app.review_state.save_review_state", new=save_mock), \
         patch("app.db.log_review", new=AsyncMock()):
        outcome = await main._handle_pr_event(payload, "delivery-1")

    assert outcome == "posted"
    kwargs = post_mock.await_args.kwargs
    assert kwargs["comments"] == []  # no duplicate inline comments
    assert "2 fixed · 3 remaining · 0 new" in kwargs["summary"]
    saved = save_mock.await_args.args
    assert saved[1] == "newsha222"
    assert len(saved[2]) == 3
