"""Self-contained runnable checks for astrbot_plugin_quota_guard."""

from __future__ import annotations

import asyncio
import importlib.util
import sys
import tempfile
import types
from pathlib import Path


def _install_astrbot_stubs() -> None:
    if "astrbot" in sys.modules:
        return
    astrbot_mod = types.ModuleType("astrbot")
    api_mod = types.ModuleType("astrbot.api")
    event_mod = types.ModuleType("astrbot.api.event")
    star_mod = types.ModuleType("astrbot.api.star")

    class DummyLogger:
        def info(self, *args, **kwargs):
            pass

        def warning(self, *args, **kwargs):
            pass

    class DummyFilter:
        @staticmethod
        def on_astrbot_loaded():
            return lambda fn: fn

        @staticmethod
        def on_waiting_llm_request(**kwargs):
            return lambda fn: fn

        @staticmethod
        def command(*args, **kwargs):
            return lambda fn: fn

    class DummyStar:
        def __init__(self, context):
            self.context = context

    api_mod.AstrBotConfig = dict
    api_mod.logger = DummyLogger()
    event_mod.AstrMessageEvent = object
    event_mod.filter = DummyFilter()
    star_mod.Context = object
    star_mod.Star = DummyStar

    sys.modules["astrbot"] = astrbot_mod
    sys.modules["astrbot.api"] = api_mod
    sys.modules["astrbot.api.event"] = event_mod
    sys.modules["astrbot.api.star"] = star_mod

    core_mod = types.ModuleType("astrbot.core")
    prov_mod = types.ModuleType("astrbot.core.provider")
    sources_mod = types.ModuleType("astrbot.core.provider.sources")
    retry_mod = types.ModuleType("astrbot.core.provider.sources.request_retry")

    def _is_retryable_provider_request_error(error: BaseException, *, retry_rate_limits: bool) -> bool:
        code = getattr(error, "code", None) or getattr(error, "status_code", None)
        return code in {429, 500, 502, 503, 504} if (code != 429 or retry_rate_limits) else False

    retry_mod._is_retryable_provider_request_error = _is_retryable_provider_request_error
    sources_mod.request_retry = retry_mod
    sys.modules["astrbot.core"] = core_mod
    sys.modules["astrbot.core.provider"] = prov_mod
    sys.modules["astrbot.core.provider.sources"] = sources_mod
    sys.modules["astrbot.core.provider.sources.request_retry"] = retry_mod


class FakeAPIError(Exception):
    def __init__(self, code: int, message: str):
        super().__init__(message)
        self.code = code
        self.message = message


class FakeRetryableGeminiProvider:
    """Simulates chat_request retry loop using request_retry._is_retryable_provider_request_error."""

    def __init__(self, retry_mod, error_to_raise: Exception | None = None, max_attempts: int = 2):
        self.retry_mod = retry_mod
        self.error_to_raise = error_to_raise
        self.max_attempts = max_attempts
        self.calls = 0

    async def text_chat(self, *args, **kwargs):
        last_exc = None
        for attempt in range(1, self.max_attempts + 1):
            self.calls += 1
            try:
                if self.error_to_raise is not None:
                    raise self.error_to_raise
                return "ok"
            except Exception as exc:
                last_exc = exc
                if attempt < self.max_attempts and self.retry_mod._is_retryable_provider_request_error(
                    exc, retry_rate_limits=True
                ):
                    continue
                raise last_exc

    async def text_chat_stream(self, *args, **kwargs):
        self.calls += 1
        yield "partial"
        if self.error_to_raise is not None:
            raise self.error_to_raise


class FakeGeminiProvider:
    def __init__(self, error_to_raise: Exception | None = None):
        self.error_to_raise = error_to_raise
        self.calls = 0

    async def _handle_api_error(self, e, keys, failed_key):
        if failed_key in keys:
            keys.remove(failed_key)
        if keys:
            return True
        raise Exception("Gemini API rate limit reached or API key issue detected.")

    async def text_chat(self, *args, **kwargs):
        self.calls += 1
        if self.error_to_raise is not None:
            try:
                raise self.error_to_raise
            except FakeAPIError as e:
                await self._handle_api_error(e, ["k1"], "k1")
        return "ok"

    async def text_chat_stream(self, *args, **kwargs):
        self.calls += 1
        if self.error_to_raise is not None:
            try:
                raise self.error_to_raise
            except FakeAPIError as e:
                await self._handle_api_error(e, ["k1"], "k1")
        yield "ok-chunk"


class FakeEvent:
    def __init__(self, umo: str = "QQBot:FriendMessage:2123416219"):
        self.unified_msg_origin = umo
        self._extra: dict = {}

    def get_extra(self, key: str, default=None):
        return self._extra.get(key, default)

    def set_extra(self, key: str, value):
        self._extra[key] = value


class FakeContext:
    def __init__(self, providers: dict[str, object], cfg: dict):
        self._providers = providers
        self._cfg = cfg

    def get_provider_by_id(self, pid: str):
        return self._providers.get(pid)

    def get_config(self, umo=None):
        return self._cfg


async def _run_checks() -> None:
    _install_astrbot_stubs()
    spec = importlib.util.spec_from_file_location(
        "quota_guard_main", Path(__file__).with_name("main.py")
    )
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)

    daily_err = FakeAPIError(
        429,
        "429 RESOURCE_EXHAUSTED. {'quotaId': 'GenerateRequestsPerDayPerProjectPerModel-FreeTier', "
        "'description': 'Generate content requests per day limit exceeded on Free Tier.\n"
        "Please retry in 18h48m43.312281531s.', 'retryDelay': '67723s'}",
    )
    rpm_err = FakeAPIError(429, "429 RESOURCE_EXHAUSTED. GenerateRequestsPerMinutePerProjectPerModel")
    svc_err = FakeAPIError(503, "503 UNAVAILABLE")
    svc_dict_err = Exception("ServerError: {'error': {'code': 503, 'status': 'UNAVAILABLE'}}")
    unrelated_503 = Exception("latency 503ms timeout")

    assert mod.is_daily_quota_error(daily_err) is True
    assert mod.is_daily_quota_error(rpm_err) is False
    assert mod.is_daily_quota_error(svc_err) is False
    assert mod.is_service_unavailable_error(svc_err) is True
    assert mod.is_service_unavailable_error(svc_dict_err) is True
    assert mod.is_service_unavailable_error(daily_err) is False
    assert mod.is_service_unavailable_error(unrelated_503) is False

    reset_ts = mod.compute_reset_timestamp(daily_err, now_ts=1000.0, strategy="retry_delay")
    assert abs(reset_ts - (1000.0 + 67723.0 + 2.0)) < 1e-6

    with tempfile.TemporaryDirectory() as tmp:
        state_file = Path(tmp) / "state.json"
        primary = FakeGeminiProvider(error_to_raise=daily_err)
        dzzi = FakeGeminiProvider(error_to_raise=None)
        cfg = {
            "agent": {
                "config": {
                    "model": {
                        "provider_id": "google_gemini/gemini-4-hydrogen",
                        "fallback_provider_ids": ["DZZI/[Build]gemini-4-hydrogen"],
                    }
                }
            }
        }
        ctx = FakeContext(
            {
                "google_gemini/gemini-4-hydrogen": primary,
                "DZZI/[Build]gemini-4-hydrogen": dzzi,
            },
            cfg,
        )
        plugin = mod.QuotaGuardPlugin(ctx, {}, state_file=state_file)
        await plugin.on_loaded()

        # 1) First daily-limit error triggers exhaustion cooldown.
        try:
            await primary.text_chat()
            raise AssertionError("expected error")
        except Exception:
            pass
        assert primary.calls == 1
        assert plugin.get_active_cooldown("google_gemini/gemini-4-hydrogen") is not None
        assert state_file.exists()

        # 2) Subsequent on_waiting_llm_request redirects straight to fallback.
        ev = FakeEvent()
        await plugin.route_away_if_cooling_down(ev)
        assert ev.get_extra("selected_provider") == "DZZI/[Build]gemini-4-hydrogen"

        # 3) Direct call to wrapped primary (e.g. if in fallback list) fails fast with 0 SDK calls.
        for call_coro in (primary.text_chat(),):
            try:
                await call_coro
                raise AssertionError("expected fast skip")
            except RuntimeError as exc:
                assert "quota_guard" in str(exc)
        try:
            async for _ in primary.text_chat_stream():
                pass
            raise AssertionError("expected fast skip on stream")
        except RuntimeError as exc:
            assert "quota_guard" in str(exc)
        assert primary.calls == 1  # unchanged!

        # 4) Persistence reload keeps cooldown active; clear_cooldown & terminate restore state.
        plugin2 = mod.QuotaGuardPlugin(ctx, {}, state_file=state_file)
        assert plugin2.get_active_cooldown("google_gemini/gemini-4-hydrogen") is not None
        assert plugin2.clear_cooldown() == 1
        assert plugin2.get_active_cooldown("google_gemini/gemini-4-hydrogen") is None
        await plugin.terminate()
        assert primary._handle_api_error.__name__ == "_handle_api_error"

    # 5) 503 single-failure cooldown (default 300 min) aborts internal retries on 1st attempt.
    retry_mod = sys.modules["astrbot.core.provider.sources.request_retry"]
    with tempfile.TemporaryDirectory() as tmp:
        state_file = Path(tmp) / "state_503.json"
        primary_503 = FakeRetryableGeminiProvider(retry_mod, error_to_raise=svc_err, max_attempts=2)
        dzzi = FakeGeminiProvider(error_to_raise=None)
        ctx = FakeContext(
            {
                "google_gemini/gemini-4-hydrogen": primary_503,
                "DZZI/[Build]gemini-4-hydrogen": dzzi,
            },
            cfg,
        )
        plugin_503 = mod.QuotaGuardPlugin(ctx, {}, state_file=state_file)
        await plugin_503.on_loaded()

        try:
            await primary_503.text_chat()
            raise AssertionError("expected 503 error")
        except FakeAPIError:
            pass
        assert primary_503.calls == 1, f"expected retry short-circuit after 1 call, got {primary_503.calls}"
        until = plugin_503.get_active_cooldown("google_gemini/gemini-4-hydrogen")
        assert until is not None
        info = plugin_503._cooldowns["google_gemini/gemini-4-hydrogen"]
        assert info["kind"] == "503"
        assert abs((info["until"] - info["triggered_at"]) - 300 * 60) < 1e-6

        ev = FakeEvent()
        await plugin_503.route_away_if_cooling_down(ev)
        assert ev.get_extra("selected_provider") == "DZZI/[Build]gemini-4-hydrogen"

        # Custom minutes (15) & disabled (0) + mid-stream 503 + legacy state.json compat.
        assert plugin_503.clear_cooldown() == 1
        plugin_503.config["cooldown_503_minutes"] = 15
        try:
            async for _ in primary_503.text_chat_stream():
                pass
            raise AssertionError("expected stream 503")
        except FakeAPIError:
            pass
        info_15 = plugin_503._cooldowns["google_gemini/gemini-4-hydrogen"]
        assert abs((info_15["until"] - info_15["triggered_at"]) - 15 * 60) < 1e-6

        plugin_503.clear_cooldown()
        plugin_503.config["cooldown_503_minutes"] = 0
        primary_503.calls = 0
        try:
            await primary_503.text_chat()
            raise AssertionError("expected 503 when disabled")
        except FakeAPIError:
            pass
        assert primary_503.calls == 2  # retries normally when 503 cooldown is disabled
        assert plugin_503.get_active_cooldown("google_gemini/gemini-4-hydrogen") is None

        # Legacy state.json without "kind" still loads as daily quota cooldown.
        state_file.write_text(
            '{"google_gemini/gemini-4-hydrogen": {"until": 9999999999.0, "reason": "legacy"}}',
            encoding="utf-8",
        )
        plugin_legacy = mod.QuotaGuardPlugin(ctx, {}, state_file=state_file)
        assert plugin_legacy.get_active_cooldown("google_gemini/gemini-4-hydrogen") == 9999999999.0
        assert plugin_legacy._cooldown_label("google_gemini/gemini-4-hydrogen") == "每日免费限额"

        await plugin_503.terminate()
        assert retry_mod._is_retryable_provider_request_error.__name__ == "_is_retryable_provider_request_error"

    print("ALL QUOTA GUARD CHECKS PASSED")


if __name__ == "__main__":
    asyncio.run(_run_checks())
