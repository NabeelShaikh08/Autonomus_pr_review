"""Regression tests for Phase 1 production-hardening changes."""

import asyncio
import time
from unittest.mock import AsyncMock, MagicMock, patch

import pytest


def _resp(status_code, text=""):
    resp = MagicMock()
    resp.status_code = status_code
    resp.text = text
    resp.headers = {}
    resp.json.return_value = []
    resp.raise_for_status = MagicMock()
    return resp


class TestAsyncGroq:
    @pytest.mark.asyncio
    async def test_groq_calls_can_overlap(self):
        from app.agent import _call_groq

        current = 0
        max_current = 0

        async def fake_create(**kwargs):
            nonlocal current, max_current
            current += 1
            max_current = max(max_current, current)
            await asyncio.sleep(0.03)
            current -= 1
            return MagicMock()

        client = MagicMock()
        client.chat.completions.create = AsyncMock(side_effect=fake_create)
        settings = MagicMock(groq_model="test-model")

        with patch("app.agent.get_settings", return_value=settings):
            await asyncio.gather(
                _call_groq(client, [], []),
                _call_groq(client, [], []),
            )

        assert max_current == 2


class TestWorkerBounds:
    @pytest.mark.asyncio
    async def test_worker_does_not_prefetch_beyond_concurrency(self):
        from app.worker import _shutdown, run_worker

        _shutdown.clear()
        dequeue_count = 0
        started = asyncio.Event()
        release = asyncio.Event()

        async def fake_dequeue(timeout):
            nonlocal dequeue_count
            dequeue_count += 1
            return {"delivery_id": f"d-{dequeue_count}", "payload": {}}

        async def blocking_handler(payload, trace_id):
            started.set()
            await release.wait()

        try:
            with patch("app.worker.dequeue_review", side_effect=fake_dequeue), patch(
                "app.main._handle_pr_event", side_effect=blocking_handler
            ):
                task = asyncio.create_task(run_worker(concurrency=1))
                await asyncio.wait_for(started.wait(), timeout=1)
                await asyncio.sleep(0.05)
                assert dequeue_count == 1
                _shutdown.set()
                release.set()
                await asyncio.wait_for(task, timeout=1)
        finally:
            _shutdown.clear()

    @pytest.mark.asyncio
    async def test_worker_services_initialise_and_close_db(self):
        from app.worker import _run_worker_with_services

        with patch("app.db.init_db", new_callable=AsyncMock) as init_db, patch(
            "app.db.close_db", new_callable=AsyncMock
        ) as close_db, patch(
            "app.worker.run_worker", new_callable=AsyncMock
        ) as run_worker:
            await _run_worker_with_services(concurrency=2, metrics_port=0)

        init_db.assert_awaited_once()
        run_worker.assert_awaited_once_with(concurrency=2)
        close_db.assert_awaited_once()


class TestConfigValidation:
    def test_rejects_zero_worker_concurrency(self):
        from pydantic import ValidationError

        from app.config import Settings

        with pytest.raises(ValidationError):
            Settings(worker_concurrency=0)

    def test_rejects_placeholder_credentials(self):
        from app.config import Settings

        settings = Settings(
            github_app_id="your_app_id_here",
            github_private_key="-----BEGIN RSA PRIVATE KEY-----",
            github_webhook_secret="your_webhook_secret_here",
            groq_api_key="your_groq_api_key_here",
        )
        assert settings.is_configured() is False
        assert settings.validate_runtime_config()


class TestRedactionAndValidation:
    def test_redacts_secrets_and_neutralises_mentions(self):
        from app.redaction import redact_secrets, sanitise_markdown

        fake_token = "ghp_" + "A" * 30
        text = f"token={fake_token} password='correct-horse-battery' ping @octocat"
        redacted = redact_secrets(text)
        assert fake_token not in redacted
        assert "correct-horse-battery" not in redacted
        assert "@\u200boctocat" in sanitise_markdown(text)

    def test_invalid_diff_position_becomes_overflow(self):
        from app.agent import _normalise_comment, _valid_diff_lines

        diff = (
            "### src/app.py (modified)\n```diff\n"
            "@@ -1,2 +1,3 @@\n context\n+new_line()\n```"
        )
        valid = _valid_diff_lines(diff)
        assert ("src/app.py", 2) in valid

        comment = _normalise_comment(
            {"path": "src/app.py", "line": 999, "risk": "URGENT", "body": "Check this."},
            "security",
            valid,
        )
        assert comment["line"] is None
        assert comment["risk"] == "LOW"


class TestGitHubRecovery:
    @pytest.mark.asyncio
    async def test_post_review_422_falls_back_to_summary_only(self):
        from app.github import post_review

        responses = [_resp(422, "Validation Failed"), _resp(201)]
        with patch("httpx.AsyncClient") as mock_cls:
            mock_client = AsyncMock()
            mock_client.post = AsyncMock(side_effect=responses)
            mock_cls.return_value.__aenter__ = AsyncMock(return_value=mock_client)
            mock_cls.return_value.__aexit__ = AsyncMock(return_value=False)

            await post_review(
                owner="o",
                repo="r",
                pr_number=1,
                commit_sha="sha",
                token="old",
                summary="Summary",
                comments=[{"path": "a.py", "line": 5, "body": "Finding"}],
            )

        assert mock_client.post.call_count == 2
        second_payload = mock_client.post.call_args_list[1].kwargs["json"]
        assert second_payload["comments"] == []
        assert "a.py:5" in second_payload["body"]

    @pytest.mark.asyncio
    async def test_post_review_401_refreshes_token_once(self):
        from app.github import post_review

        responses = [_resp(401, "Bad credentials"), _resp(201)]
        refresher = AsyncMock(return_value="fresh-token")
        with patch("httpx.AsyncClient") as mock_cls:
            mock_client = AsyncMock()
            mock_client.post = AsyncMock(side_effect=responses)
            mock_cls.return_value.__aenter__ = AsyncMock(return_value=mock_client)
            mock_cls.return_value.__aexit__ = AsyncMock(return_value=False)

            await post_review(
                owner="o",
                repo="r",
                pr_number=1,
                commit_sha="sha",
                token="stale",
                summary="Summary",
                comments=[],
                token_refresher=refresher,
            )

        refresher.assert_awaited_once()
        second_headers = mock_client.post.call_args_list[1].kwargs["headers"]
        assert second_headers["Authorization"] == "Bearer fresh-token"

    @pytest.mark.asyncio
    async def test_force_refresh_bypasses_local_token_cache(self):
        import app.auth as auth_module

        auth_module._local_cache[123] = ("stale", time.time() + 3600)
        mock_resp = _resp(201)
        mock_resp.json.return_value = {
            "token": "fresh",
            "expires_at": "2099-01-01T00:00:00Z",
        }

        with patch(
            "app.auth.invalidate_installation_token", new_callable=AsyncMock
        ), patch("app.auth._build_jwt", return_value="jwt"), patch(
            "app.auth._set_in_redis", new_callable=AsyncMock
        ), patch("httpx.AsyncClient") as mock_cls:
            mock_client = AsyncMock()
            mock_client.post = AsyncMock(return_value=mock_resp)
            mock_cls.return_value.__aenter__ = AsyncMock(return_value=mock_client)
            mock_cls.return_value.__aexit__ = AsyncMock(return_value=False)

            token = await auth_module.get_installation_token(123, force_refresh=True)

        assert token == "fresh"
        auth_module._local_cache.pop(123, None)


class TestHealthEndpoints:
    @pytest.mark.asyncio
    async def test_liveness_is_cheap_and_ready_reports_503(self):
        from app.main import health_live, health_ready

        live = await health_live()
        assert live.status_code == 200

        checks = {
            "github": "ok",
            "groq": "ok",
            "redis": "unreachable",
            "queue_depth": "unavailable",
            "postgres": "not_configured",
        }
        with patch("app.main._dependency_checks", new_callable=AsyncMock, return_value=checks):
            ready = await health_ready()
        assert ready.status_code == 503
