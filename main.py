"""Daily free-tier quota & 503 circuit breaker for AstrBot chat providers."""

from __future__ import annotations

from contextlib import aclosing
from contextvars import ContextVar
import functools
import json
import re
import time
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

from astrbot.api import AstrBotConfig, logger
from astrbot.api.event import AstrMessageEvent, filter
from astrbot.api.star import Context, Star

try:
    from astrbot.core.provider.sources import request_retry as _request_retry_mod
except ImportError:  # pragma: no cover - fallback for unit tests outside container
    _request_retry_mod = None

try:
    from astrbot.core.utils.astrbot_path import get_astrbot_data_path
except ImportError:  # pragma: no cover - fallback for unit tests outside container
    get_astrbot_data_path = None

_PLUGIN_NAME = "astrbot_plugin_quota_guard"
_LOCAL_TZ = ZoneInfo("Asia/Shanghai")
_PACIFIC_TZ = ZoneInfo("America/Los_Angeles")
_ACTIVE_PROVIDER_ID: ContextVar[str | None] = ContextVar(
    "quota_guard_active_provider", default=None
)

_DAILY_QUOTA_MARKERS = (
    "generaterequestsperday",
    "per day limit exceeded",
    "requests per day",
    "free_tier_requests",
    "requestsperday",
)
_SERVICE_UNAVAILABLE_MARKERS = (
    "503 unavailable",
    "'status': 'unavailable'",
    '"status": "unavailable"',
)
_RETRY_DELAY_JSON_RE = re.compile(r"""['"]retryDelay['"]\s*:\s*['"](\d+(?:\.\d+)?)s['"]""")
_RETRY_IN_TEXT_RE = re.compile(
    r"Please retry in\s+(?:(\d+)h)?(?:(\d+)m)?(\d+(?:\.\d+)?)s", re.IGNORECASE
)


def _get_status_code(exc: BaseException) -> int | None:
    for attr in ("code", "status_code", "status"):
        value = getattr(exc, attr, None)
        if isinstance(value, int) and not isinstance(value, bool):
            return value
    response = getattr(exc, "response", None)
    if response is not None:
        status_code = getattr(response, "status_code", None)
        if isinstance(status_code, int) and not isinstance(status_code, bool):
            return status_code
    return None


def is_daily_quota_error(exc: BaseException) -> bool:
    """Return True only when exc represents a daily quota exhaustion (429 RPD)."""
    code = _get_status_code(exc)
    text = f"{getattr(exc, 'message', '') or ''} {exc}".lower()
    if code != 429 and "429" not in text and "resource_exhausted" not in text:
        return False
    return any(marker in text for marker in _DAILY_QUOTA_MARKERS)


def is_service_unavailable_error(exc: BaseException) -> bool:
    """Return True when exc represents an HTTP 503 UNAVAILABLE error."""
    if _get_status_code(exc) == 503:
        return True
    text = f"{getattr(exc, 'message', '') or ''} {exc}".lower()
    return any(marker in text for marker in _SERVICE_UNAVAILABLE_MARKERS)


def compute_reset_timestamp(
    exc: BaseException,
    *,
    now_ts: float | None = None,
    strategy: str = "retry_delay",
) -> float:
    """Compute the Unix timestamp when cooldown should expire."""
    now = time.time() if now_ts is None else now_ts
    if strategy == "local_midnight":
        now_local = datetime.fromtimestamp(now, _LOCAL_TZ)
        next_day = (now_local + timedelta(days=1)).replace(
            hour=0, minute=0, second=0, microsecond=0
        )
        return next_day.timestamp()

    text = f"{getattr(exc, 'message', '') or ''} {exc}"
    if match := _RETRY_DELAY_JSON_RE.search(text):
        delay = float(match.group(1))
        if delay > 0:
            return now + delay + 2.0

    if match := _RETRY_IN_TEXT_RE.search(text):
        hours = int(match.group(1) or 0)
        minutes = int(match.group(2) or 0)
        seconds = float(match.group(3) or 0)
        delay = hours * 3600 + minutes * 60 + seconds
        if delay > 0:
            return now + delay + 2.0

    # Google AI Studio free-tier RPD resets at midnight Pacific Time.
    now_pt = datetime.fromtimestamp(now, _PACIFIC_TZ)
    next_pt = (now_pt + timedelta(days=1)).replace(
        hour=0, minute=0, second=5, microsecond=0
    )
    return next_pt.timestamp()


def format_local_time(ts: float) -> str:
    """Format Unix timestamp in Asia/Shanghai time."""
    return datetime.fromtimestamp(ts, _LOCAL_TZ).strftime("%Y-%m-%d %H:%M:%S")


class QuotaGuardPlugin(Star):
    """Skip retries on daily-quota-exhausted providers and route directly to fallbacks."""

    def __init__(
        self,
        context: Context,
        config: AstrBotConfig | None = None,
        *,
        state_file: Path | None = None,
    ):
        super().__init__(context)
        self.config = config or {}
        if state_file is not None:
            self._state_path = state_file
        elif get_astrbot_data_path is not None:
            self._state_path = (
                Path(get_astrbot_data_path()) / "plugin_data" / _PLUGIN_NAME / "state.json"
            )
        else:
            self._state_path = Path("data") / "plugin_data" / _PLUGIN_NAME / "state.json"
        self._cooldowns: dict[str, dict] = {}
        self._wrapped_originals: dict[int, tuple[object, dict[str, object]]] = {}
        self._orig_retry_check: tuple[object, object] | None = None
        self._load_state()

    def _watched_providers(self) -> list[str]:
        raw = self.config.get("watched_providers")
        if raw is None:
            return ["google_gemini/gemini-4-hydrogen"]
        return [str(x).strip() for x in raw if str(x).strip()]

    def _reset_strategy(self) -> str:
        val = str(self.config.get("reset_strategy") or "retry_delay").strip()
        return val if val in ("retry_delay", "local_midnight") else "retry_delay"

    def _cooldown_503_minutes(self) -> int:
        raw = self.config.get("cooldown_503_minutes")
        if raw is None or isinstance(raw, bool) or str(raw).strip() == "":
            return 300
        try:
            return max(0, int(raw))
        except (TypeError, ValueError):
            return 300

    def _load_state(self) -> None:
        if not self._state_path.exists():
            return
        try:
            data = json.loads(self._state_path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            logger.warning(f"[quota_guard] 读取冷却状态失败: {exc}")
            return
        now = time.time()
        if isinstance(data, dict):
            self._cooldowns = {
                pid: info
                for pid, info in data.items()
                if isinstance(info, dict) and float(info.get("until", 0)) > now
            }

    def _save_state(self) -> None:
        try:
            self._state_path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self._state_path.with_suffix(".tmp")
            tmp.write_text(
                json.dumps(self._cooldowns, ensure_ascii=False, indent=2) + "\n",
                encoding="utf-8",
            )
            tmp.replace(self._state_path)
        except OSError as exc:
            logger.warning(f"[quota_guard] 保存冷却状态失败: {exc}")

    def get_active_cooldown(self, provider_id: str, *, now_ts: float | None = None) -> float | None:
        """Return cooldown expiry timestamp if provider_id is still cooling down."""
        if not provider_id:
            return None
        info = self._cooldowns.get(provider_id)
        if not info:
            return None
        until = float(info.get("until", 0))
        now = time.time() if now_ts is None else now_ts
        if until <= now:
            self._cooldowns.pop(provider_id, None)
            self._save_state()
            return None
        return until

    def _cooldown_label(self, provider_id: str) -> str:
        info = self._cooldowns.get(provider_id) or {}
        return "503 服务繁忙" if info.get("kind") == "503" else "每日免费限额"

    def _set_cooldown(
        self,
        provider_id: str,
        *,
        until: float,
        kind: str,
        exc: BaseException,
        now: float,
        log_prefix: str,
    ) -> float:
        self._cooldowns[provider_id] = {
            "until": until,
            "triggered_at": now,
            "kind": kind,
            "reason": str(exc)[:240],
        }
        self._save_state()
        logger.warning(
            f"[quota_guard] {provider_id} {log_prefix}，已熔断冷却至 {format_local_time(until)}。"
        )
        return until

    def mark_exhausted(
        self, provider_id: str, exc: BaseException, *, now_ts: float | None = None
    ) -> float:
        """Record daily quota exhaustion for provider_id and persist cooldown."""
        now = time.time() if now_ts is None else now_ts
        until = compute_reset_timestamp(
            exc, now_ts=now, strategy=self._reset_strategy()
        )
        return self._set_cooldown(
            provider_id,
            until=until,
            kind="429_rpd",
            exc=exc,
            now=now,
            log_prefix="触发每日免费限额",
        )

    def mark_service_unavailable(
        self, provider_id: str, exc: BaseException, *, now_ts: float | None = None
    ) -> float | None:
        """Record 503 cooldown for provider_id when cooldown_503_minutes > 0."""
        minutes = self._cooldown_503_minutes()
        if minutes <= 0:
            return None
        now = time.time() if now_ts is None else now_ts
        return self._set_cooldown(
            provider_id,
            until=now + minutes * 60,
            kind="503",
            exc=exc,
            now=now,
            log_prefix=f"遇到 503 服务繁忙（冷却 {minutes} 分钟）",
        )

    def clear_cooldown(self, provider_id: str | None = None) -> int:
        """Clear cooldown for one provider or all providers; return cleared count."""
        if provider_id:
            removed = 1 if self._cooldowns.pop(provider_id, None) is not None else 0
        else:
            removed = len(self._cooldowns)
            self._cooldowns.clear()
        if removed:
            self._save_state()
        return removed

    def _raise_if_cooling_down(self, provider_id: str, *, stream: bool = False) -> None:
        until = self.get_active_cooldown(provider_id)
        if until is None:
            return
        req_type = "流式请求" if stream else "请求"
        raise RuntimeError(
            f"[quota_guard] {provider_id} 冷却中（{self._cooldown_label(provider_id)}，"
            f"至 {format_local_time(until)}），跳过{req_type}。"
        )

    def _handle_call_error(self, provider_id: str, exc: BaseException) -> None:
        if is_daily_quota_error(exc):
            self.mark_exhausted(provider_id, exc)
        elif (
            self._cooldown_503_minutes() > 0
            and is_service_unavailable_error(exc)
            and self.get_active_cooldown(provider_id) is None
        ):
            self.mark_service_unavailable(provider_id, exc)

    def _ensure_retry_hook_wrapped(self) -> None:
        if self._orig_retry_check is not None or _request_retry_mod is None:
            return
        orig_fn = getattr(
            _request_retry_mod, "_is_retryable_provider_request_error", None
        )
        if not callable(orig_fn):
            return

        @functools.wraps(orig_fn)
        def wrapped_is_retryable(error: BaseException, *args, **kwargs) -> bool:
            pid = _ACTIVE_PROVIDER_ID.get()
            if (
                pid
                and self._cooldown_503_minutes() > 0
                and is_service_unavailable_error(error)
            ):
                if self.get_active_cooldown(pid) is None:
                    self.mark_service_unavailable(pid, error)
                return False
            return orig_fn(error, *args, **kwargs)

        _request_retry_mod._is_retryable_provider_request_error = wrapped_is_retryable
        self._orig_retry_check = (_request_retry_mod, orig_fn)

    def _wrap_provider(self, provider_id: str, provider: object) -> None:
        key = id(provider)
        if key in self._wrapped_originals:
            return

        originals: dict[str, object] = {}

        if hasattr(provider, "_handle_api_error"):
            orig_handle = provider._handle_api_error
            originals["_handle_api_error"] = orig_handle

            @functools.wraps(orig_handle)
            async def wrapped_handle_api_error(e, keys, failed_key):
                try:
                    return await orig_handle(e, keys, failed_key)
                except Exception:
                    if is_daily_quota_error(e):
                        self.mark_exhausted(provider_id, e)
                    raise

            provider._handle_api_error = wrapped_handle_api_error

        if hasattr(provider, "text_chat"):
            orig_text_chat = provider.text_chat
            originals["text_chat"] = orig_text_chat

            @functools.wraps(orig_text_chat)
            async def wrapped_text_chat(*args, **kwargs):
                self._raise_if_cooling_down(provider_id)
                token = _ACTIVE_PROVIDER_ID.set(provider_id)
                try:
                    return await orig_text_chat(*args, **kwargs)
                except Exception as exc:
                    self._handle_call_error(provider_id, exc)
                    raise
                finally:
                    _ACTIVE_PROVIDER_ID.reset(token)

            provider.text_chat = wrapped_text_chat

        if hasattr(provider, "text_chat_stream"):
            orig_stream = provider.text_chat_stream
            originals["text_chat_stream"] = orig_stream

            @functools.wraps(orig_stream)
            async def wrapped_text_chat_stream(*args, **kwargs):
                self._raise_if_cooling_down(provider_id, stream=True)
                async with aclosing(orig_stream(*args, **kwargs)) as stream:
                    iterator = stream.__aiter__()
                    while True:
                        token = _ACTIVE_PROVIDER_ID.set(provider_id)
                        try:
                            item = await iterator.__anext__()
                        except StopAsyncIteration:
                            break
                        except Exception as exc:
                            self._handle_call_error(provider_id, exc)
                            raise
                        finally:
                            _ACTIVE_PROVIDER_ID.reset(token)
                        yield item

            provider.text_chat_stream = wrapped_text_chat_stream

        if originals:
            self._wrapped_originals[key] = (provider, originals)

    def _ensure_all_wrapped(self) -> None:
        self._ensure_retry_hook_wrapped()
        for pid in self._watched_providers():
            provider = self.context.get_provider_by_id(pid)
            if provider is not None:
                self._wrap_provider(pid, provider)

    def _unwrap_all(self) -> None:
        if self._orig_retry_check is not None:
            mod, orig_fn = self._orig_retry_check
            mod._is_retryable_provider_request_error = orig_fn
            self._orig_retry_check = None
        for provider, originals in self._wrapped_originals.values():
            for attr, orig in originals.items():
                setattr(provider, attr, orig)
        self._wrapped_originals.clear()

    @filter.on_astrbot_loaded()
    async def on_loaded(self) -> None:
        """Attach quota guards once AstrBot finishes loading providers."""
        self._ensure_all_wrapped()

    @filter.on_waiting_llm_request(priority=10)
    async def route_away_if_cooling_down(self, event: AstrMessageEvent) -> None:
        """Redirect directly to the first healthy fallback when primary is in cooldown."""
        self._ensure_all_wrapped()
        if event.get_extra("selected_provider"):
            return

        cfg = self.context.get_config(umo=event.unified_msg_origin) or {}
        model_cfg = cfg.get("agent", {}).get("config", {}).get("model", {})
        primary_id = str(model_cfg.get("provider_id") or "")
        if primary_id not in self._watched_providers():
            return
        until = self.get_active_cooldown(primary_id)
        if until is None:
            return

        for fb_id in model_cfg.get("fallback_provider_ids") or []:
            fb_id = str(fb_id or "")
            if not fb_id or fb_id == primary_id:
                continue
            if self.get_active_cooldown(fb_id) is not None:
                continue
            if self.context.get_provider_by_id(fb_id) is None:
                continue
            event.set_extra("selected_provider", fb_id)
            logger.info(
                f"[quota_guard] {primary_id} 冷却中（{self._cooldown_label(primary_id)}，"
                f"至 {format_local_time(until)}），直切备用模型: {fb_id}"
            )
            return

    @filter.command("quotaguard")
    async def cmd_quotaguard(self, event: AstrMessageEvent, action: str = "", target: str = ""):
        """查看或重置每日配额熔断状态（/quotaguard [reset [provider_id]]）。"""
        if not self.config.get("enable_command", True):
            return
        act = (action or "").strip().lower()
        if act == "reset":
            if not event.is_admin():
                yield event.plain_result("仅管理员可重置配额熔断状态。")
                return
            count = self.clear_cooldown(target.strip() or None)
            yield event.plain_result(
                f"已清除 {count} 条配额冷却记录。" if count else "当前没有处于冷却中的模型。"
            )
            return

        watched = self._watched_providers()
        cd_mins = self._cooldown_503_minutes()
        lines = [
            f"监控模型：{', '.join(watched) if watched else '（无）'}",
            f"503 冷却时长：{cd_mins} 分钟" + ("（已关闭）" if cd_mins <= 0 else ""),
        ]
        active_any = False
        for pid in watched:
            until = self.get_active_cooldown(pid)
            if until is not None:
                active_any = True
                lines.append(
                    f"- {pid}：冷却中 [{self._cooldown_label(pid)}]（预计恢复：{format_local_time(until)}）"
                )
            else:
                lines.append(f"- {pid}：正常可用")
        if active_any:
            lines.append("管理员可发 `/quotaguard reset` 手动立即恢复。")
        yield event.plain_result("\n".join(lines))

    async def terminate(self) -> None:
        """Restore original provider methods on plugin unload/reload."""
        self._unwrap_all()
