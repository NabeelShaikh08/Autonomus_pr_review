"""
All GitHub REST API interactions.

Handles:
  - Fetching PR metadata and changed files
  - Posting inline review comments (batched into a single review)
  - Rate limit detection and back-off
  - Retries on transient 5xx errors
  - One token-refresh retry on 401 when a refresher is supplied
  - Summary-only fallback when GitHub rejects inline comments with 422
"""

import asyncio
import logging
import time
from collections.abc import Awaitable, Callable
from typing import Any

import httpx

from app.metrics import github_errors_total
from app.redaction import sanitise_markdown

logger = logging.getLogger(__name__)

GITHUB_API = "https://api.github.com"
_RETRY_STATUSES = {500, 502, 503, 504}
_MAX_RETRIES = 3
_RETRY_BACKOFF = 2  # seconds
_MAX_INLINE_COMMENTS = 50

TokenRefresher = Callable[[], Awaitable[str]]


def _headers(token: str) -> dict[str, str]:
    return {
        "Authorization": f"Bearer {token}",
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
    }


def _rate_limit_wait(resp: httpx.Response) -> int | None:
    """Return seconds to wait for a GitHub rate-limit response, if any."""
    if resp.status_code not in (403, 429):
        return None
    retry_after = resp.headers.get("Retry-After")
    if retry_after:
        try:
            return max(int(retry_after), 1)
        except ValueError:
            pass
    if "rate limit" not in resp.text.lower() and resp.headers.get("X-RateLimit-Remaining") != "0":
        return None
    try:
        reset = int(resp.headers.get("X-RateLimit-Reset", 0))
    except ValueError:
        return 60
    return max(reset - int(time.time()), 1)


async def _get(
    client: httpx.AsyncClient,
    url: str,
    token: str,
    *,
    token_refresher: TokenRefresher | None = None,
    **kwargs,
) -> Any:
    """GET with retry, rate-limit handling and one optional 401 refresh."""
    refreshed = False
    for attempt in range(1, _MAX_RETRIES + 1):
        resp = await client.get(url, headers=_headers(token), timeout=20, **kwargs)

        if resp.status_code == 200:
            return resp.json()

        if resp.status_code == 401 and token_refresher and not refreshed:
            refreshed = True
            token = await token_refresher()
            continue

        wait = _rate_limit_wait(resp)
        if wait is not None and attempt < _MAX_RETRIES:
            logger.warning("GitHub rate limit hit; waiting %ds", wait)
            await asyncio.sleep(min(wait, 60))
            continue

        if resp.status_code in _RETRY_STATUSES and attempt < _MAX_RETRIES:
            await asyncio.sleep(_RETRY_BACKOFF * attempt)
            continue

        logger.error("GitHub GET %s → %d: %s", url, resp.status_code, resp.text[:300])
        github_errors_total.labels(status_code=str(resp.status_code)).inc()
        resp.raise_for_status()

    raise RuntimeError(f"GitHub GET {url} failed after {_MAX_RETRIES} attempts")


async def get_pr_files(
    owner: str,
    repo: str,
    pr_number: int,
    token: str,
    *,
    token_refresher: TokenRefresher | None = None,
) -> list[dict]:
    """
    Return the list of files changed in a PR.
    Each item has: filename, status, patch (may be None for binaries).
    GitHub paginates at 30 files; we fetch up to page 10 (300 files).
    """
    files: list[dict] = []
    async with httpx.AsyncClient() as client:
        for page in range(1, 11):
            url = f"{GITHUB_API}/repos/{owner}/{repo}/pulls/{pr_number}/files"
            page_data = await _get(
                client,
                url,
                token,
                token_refresher=token_refresher,
                params={"per_page": 30, "page": page},
            )
            if not page_data:
                break
            files.extend(page_data)
            if len(page_data) < 30:
                break

    logger.info("Fetched %d changed files for %s/%s #%d", len(files), owner, repo, pr_number)
    return files


async def get_compare_files(
    owner: str,
    repo: str,
    base_sha: str,
    head_sha: str,
    token: str,
    *,
    token_refresher: TokenRefresher | None = None,
) -> list[dict] | None:
    """
    Return files changed between two commits, or None when the comparison is
    not a clean fast-forward (force-push/rebase/diverged history), in which
    case the caller should fall back to a full PR review.
    """
    async with httpx.AsyncClient() as client:
        url = f"{GITHUB_API}/repos/{owner}/{repo}/compare/{base_sha}...{head_sha}"
        data = await _get(client, url, token, token_refresher=token_refresher)
    if not isinstance(data, dict):
        return None
    if data.get("status") not in ("ahead", "identical"):
        logger.info(
            "Compare %s...%s status=%s; falling back to full review",
            base_sha[:7], head_sha[:7], data.get("status"),
        )
        return None
    files = data.get("files")
    return files if isinstance(files, list) else None


async def get_pr_details(
    owner: str,
    repo: str,
    pr_number: int,
    token: str,
    *,
    token_refresher: TokenRefresher | None = None,
) -> dict:
    """Return PR metadata (title, body, head SHA, base branch)."""
    async with httpx.AsyncClient() as client:
        url = f"{GITHUB_API}/repos/{owner}/{repo}/pulls/{pr_number}"
        return await _get(client, url, token, token_refresher=token_refresher)


def _normalise_comments(comments: list[dict]) -> tuple[list[dict], list[str]]:
    valid_comments: list[dict] = []
    overflow_notes: list[str] = []

    for comment in comments or []:
        if not isinstance(comment, dict):
            continue
        path = comment.get("path")
        line = comment.get("line")
        body = sanitise_markdown(comment.get("body", ""), max_chars=4_000).strip()
        if not body:
            continue
        if (
            isinstance(path, str)
            and path.strip()
            and isinstance(line, int)
            and not isinstance(line, bool)
            and line > 0
            and len(valid_comments) < _MAX_INLINE_COMMENTS
        ):
            valid_comments.append(
                {"path": path.strip(), "line": line, "side": "RIGHT", "body": body}
            )
        else:
            label = path.strip() if isinstance(path, str) and path.strip() else "general"
            if isinstance(line, int) and not isinstance(line, bool) and line > 0:
                label = f"{label}:{line}"
            overflow_notes.append(f"**{label}**: {body}")

    return valid_comments, overflow_notes


async def post_review(
    owner: str,
    repo: str,
    pr_number: int,
    commit_sha: str,
    token: str,
    summary: str,
    comments: list[dict],
    *,
    token_refresher: TokenRefresher | None = None,
) -> None:
    """
    Post a GitHub pull request review.

    Batches all inline comments into a single API call. If GitHub rejects the
    inline positions with 422, retries once as a summary-only review so the
    findings are not lost.
    """
    valid_comments, overflow_notes = _normalise_comments(comments)
    full_body = sanitise_markdown(summary)
    if overflow_notes:
        full_body += "\n\n---\n**Additional notes:**\n" + "\n".join(
            f"- {note}" for note in overflow_notes
        )
        full_body = sanitise_markdown(full_body, max_chars=60_000)

    url = f"{GITHUB_API}/repos/{owner}/{repo}/pulls/{pr_number}/reviews"
    refreshed = False
    summary_only = False

    for attempt in range(1, _MAX_RETRIES + 1):
        payload = {
            "commit_id": commit_sha,
            "body": full_body,
            "event": "COMMENT",
            "comments": [] if summary_only else valid_comments,
        }
        async with httpx.AsyncClient() as client:
            resp = await client.post(
                url,
                headers=_headers(token),
                json=payload,
                timeout=20,
            )

        if resp.status_code in (200, 201):
            logger.info(
                "Posted review on %s/%s #%d (%d inline comments)",
                owner,
                repo,
                pr_number,
                0 if summary_only else len(valid_comments),
            )
            return

        if resp.status_code == 401 and token_refresher and not refreshed:
            refreshed = True
            token = await token_refresher()
            continue

        if resp.status_code == 422 and valid_comments and not summary_only:
            logger.warning(
                "GitHub rejected inline review comments for %s/%s #%d; "
                "retrying as summary-only",
                owner,
                repo,
                pr_number,
            )
            inline_notes = [
                f"**{c['path']}:{c['line']}**: {c['body']}" for c in valid_comments
            ]
            full_body = sanitise_markdown(
                full_body
                + "\n\n---\n**Inline findings:**\n"
                + "\n".join(f"- {note}" for note in inline_notes),
                max_chars=60_000,
            )
            summary_only = True
            continue

        wait = _rate_limit_wait(resp)
        if wait is not None and attempt < _MAX_RETRIES:
            await asyncio.sleep(min(wait, 60))
            continue

        if resp.status_code in _RETRY_STATUSES and attempt < _MAX_RETRIES:
            await asyncio.sleep(_RETRY_BACKOFF * attempt)
            continue

        logger.error("Failed to post review: %d %s", resp.status_code, resp.text[:300])
        github_errors_total.labels(status_code=str(resp.status_code)).inc()
        resp.raise_for_status()

    raise RuntimeError(f"GitHub review post failed after {_MAX_RETRIES} attempts")
