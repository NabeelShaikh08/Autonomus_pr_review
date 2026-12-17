"""
Per-PR incremental review state.

The first review of a PR is a full review. Later pushes compare against the
last reviewed head SHA and only re-review the files changed since then.
Previous findings are fingerprinted so fixed issues can be reported as fixed,
unchanged issues are carried forward without duplicate inline comments, and
only genuinely new findings are posted inline.
"""

import hashlib
import json
import logging
import re
import time

from app.redaction import sanitise_markdown
from app.redis_client import get_redis

logger = logging.getLogger(__name__)

_STATE_TTL_SECONDS = 30 * 24 * 3600


def _state_key(pr_key: str) -> str:
    digest = hashlib.sha256(pr_key.encode()).hexdigest()
    return f"pr_review_state:{digest}"


async def get_review_state(pr_key: str) -> dict | None:
    r = await get_redis()
    raw = await r.get(_state_key(pr_key))
    if not raw:
        return None
    if isinstance(raw, bytes):
        raw = raw.decode()
    try:
        state = json.loads(raw)
    except (json.JSONDecodeError, TypeError):
        logger.warning("Ignoring corrupt review state for %s", pr_key)
        return None
    if not isinstance(state, dict) or not state.get("last_sha"):
        return None
    findings = state.get("findings")
    state["findings"] = findings if isinstance(findings, list) else []
    return state


async def save_review_state(pr_key: str, last_sha: str, findings: list[dict]) -> None:
    r = await get_redis()
    state = {
        "last_sha": last_sha,
        "findings": [serialise_finding(f) for f in findings],
        "updated_at": time.time(),
    }
    await r.set(_state_key(pr_key), json.dumps(state), ex=_STATE_TTL_SECONDS)


def serialise_finding(comment: dict) -> dict:
    return {
        "path": str(comment.get("path") or ""),
        "line": int(comment.get("line") or 0),
        "risk": str(comment.get("risk") or "LOW").upper(),
        "body": str(comment.get("body") or "")[:4000],
        "agent": str(comment.get("agent") or ""),
        "fingerprint": fingerprint(comment),
    }


def _normalise_body(body: str) -> str:
    text = re.sub(r"[^a-z0-9 ]+", " ", str(body).lower())
    return re.sub(r"\s+", " ", text).strip()[:300]


def fingerprint(comment: dict) -> str:
    """Stable identity for a finding, ignoring line movement."""
    existing = comment.get("fingerprint")
    if isinstance(existing, str) and existing:
        return existing
    basis = f"{comment.get('path') or ''}\n{_normalise_body(comment.get('body') or '')}"
    return hashlib.sha256(basis.encode()).hexdigest()


def merge_findings(
    previous: list[dict],
    new_findings: list[dict],
    changed_paths: set[str],
) -> dict[str, list[dict]]:
    """
    Split findings into fixed / remaining / new.

    - Previous finding in an unchanged file: remaining (carried forward).
    - Previous finding in a changed file, still reported: remaining.
    - Previous finding in a changed file, no longer reported: fixed.
    - New finding not seen before: new (posted inline).
    """
    previous_by_fp = {fingerprint(f): f for f in previous if isinstance(f, dict)}
    new_by_fp: dict[str, dict] = {}
    for finding in new_findings:
        if isinstance(finding, dict):
            new_by_fp.setdefault(fingerprint(finding), finding)

    fixed: list[dict] = []
    remaining: list[dict] = []
    for fp, finding in previous_by_fp.items():
        if fp in new_by_fp:
            remaining.append(new_by_fp[fp])
        elif str(finding.get("path") or "") in changed_paths:
            fixed.append(finding)
        else:
            remaining.append(finding)

    new_only = [f for fp, f in new_by_fp.items() if fp not in previous_by_fp]
    return {"fixed": fixed, "remaining": remaining, "new": new_only}


def verdict_for(findings: list[dict]) -> str:
    risks = {str(f.get("risk") or "LOW").upper() for f in findings}
    if "HIGH" in risks:
        return "CRITICAL"
    if findings:
        return "NEEDS_WORK"
    return "APPROVED"


def _finding_line(finding: dict) -> str:
    path = sanitise_markdown(str(finding.get("path") or "unknown"), max_chars=200)
    line = finding.get("line") or "?"
    risk = str(finding.get("risk") or "LOW").upper()
    body = sanitise_markdown(str(finding.get("body") or ""), max_chars=300)
    body = " ".join(body.split())
    return f"- **[{risk}]** `{path}:{line}` — {body}"


def build_incremental_summary(
    *,
    previous_sha: str,
    current_sha: str,
    fixed: list[dict],
    remaining: list[dict],
    new: list[dict],
) -> str:
    verdict = verdict_for(remaining + new)
    lines = [
        f"## PR Review — {verdict}",
        "",
        f"Incremental review of changes since `{previous_sha[:7]}` "
        f"(now `{current_sha[:7]}`).",
        "",
        f"**{len(fixed)} fixed · {len(remaining)} remaining · {len(new)} new**",
    ]
    if fixed:
        lines += ["", "### Fixed since last review", *(_finding_line(f) for f in fixed)]
    if remaining:
        lines += ["", "### Still remaining", *(_finding_line(f) for f in remaining)]
    if new:
        lines += ["", "### New findings", *(_finding_line(f) for f in new)]
    if not remaining and not new:
        lines += ["", "No outstanding findings from PR Guard."]
    lines += ["", "---", "*Reviewed by PR Guard (incremental)*"]
    return sanitise_markdown("\n".join(lines), max_chars=20_000)
