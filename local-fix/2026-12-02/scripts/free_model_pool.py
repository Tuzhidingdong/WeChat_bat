"""Free-model pool round-robin scheduler with 15-minute minimum wait window."""

from __future__ import annotations

import re
import time
from dataclasses import dataclass, field
from typing import Any, Callable

# The free-model pool is intentionally NOT hardcoded: every caller must pass the
# currently authorized free model IDs from the shared live model route.

DEFAULT_MIN_POOL_WAIT_SECONDS = 900.0  # 15 minutes
DEFAULT_POLL_INTERVAL_SECONDS = 5.0
DEFAULT_RATE_LIMIT_COOLDOWN = 30.0
DEFAULT_TPM_COOLDOWN = 60.0
DEFAULT_TRANSIENT_COOLDOWN = 15.0
DEFAULT_TIMEOUT_COOLDOWN = 15.0
DEFAULT_EMPTY_COOLDOWN = 10.0

_RETRY_AFTER_MS_RE = re.compile(r"retryAfterMs\s*=\s*(\d+)", re.IGNORECASE)
_RETRY_AFTER_S_RE = re.compile(r"retry[-_\s]?after[:=\s]+(\d+(?:\.\d+)?)\s*(ms|s|sec|seconds)?", re.IGNORECASE)


class PoolErrorCategory:
    RATE_LIMIT = "RATE_LIMIT"
    TPM_LIMIT = "TPM_LIMIT"
    TRANSIENT_ERROR = "TRANSIENT_ERROR"
    TIMEOUT = "TIMEOUT"
    EMPTY_OUTPUT = "EMPTY_OUTPUT"
    MODEL_PERMANENT_ERROR = "MODEL_PERMANENT_ERROR"
    GLOBAL_CONFIG_ERROR = "GLOBAL_CONFIG_ERROR"
    BLOCKED_MODEL = "BLOCKED_MODEL"


@dataclass
class ModelState:
    model_id: str
    cooldown_until: float = 0.0
    last_error: str | None = None
    last_error_category: str | None = None
    consecutive_failures: int = 0

    def is_available(self, now: float) -> bool:
        return now >= self.cooldown_until

    def remaining_cooldown(self, now: float) -> float:
        return max(0.0, self.cooldown_until - now)


@dataclass
class PoolDispatchResult:
    status: str  # "SUCCESS" | "MODEL_POOL_UNAVAILABLE" | "NON_RETRYABLE_ERROR"
    model_id: str | None = None
    result: Any = None
    attempts: int = 0
    elapsed_seconds: float = 0.0
    error: str | None = None
    model_states: dict[str, dict[str, Any]] = field(default_factory=dict)


def normalize_whitelist_model(
    model_id: str,
    authorized_model_ids: tuple[str, ...] | list[str] | None = None,
) -> str:
    """Validate a model ID against the caller-supplied, centrally authorized free route."""
    raw = str(model_id or "").strip()
    if not raw:
        raise ValueError("Model ID is empty.")
    authorized = tuple(str(item).strip() for item in (authorized_model_ids or ()) if str(item).strip())
    if not authorized:
        raise ValueError(
            "No authorized free-model route was supplied; refusing to guess a model pool."
        )
    candidates = [raw]
    if raw.startswith("opencode-go/"):
        candidates.append(raw[len("opencode-go/"):])
    allowed = set(authorized)
    for candidate in candidates:
        if candidate in allowed:
            return candidate
    raise ValueError(
        f"Model '{raw}' is not in the authorized free-model route {sorted(allowed)}."
    )


def classify_worker_error(error_text: str, retry_after_seconds: float | None = None) -> tuple[str, float]:
    """Classify worker error into category and recommended cooldown seconds."""
    text = str(error_text or "")
    if retry_after_seconds is None:
        m_ms = _RETRY_AFTER_MS_RE.search(text)
        if m_ms:
            retry_after_seconds = int(m_ms.group(1)) / 1000.0
        else:
            m_s = _RETRY_AFTER_S_RE.search(text)
            if m_s:
                val = float(m_s.group(1))
                unit = (m_s.group(2) or "s").lower()
                retry_after_seconds = val / 1000.0 if unit == "ms" else val

    lower = text.lower()
    if "not in allowed_free_models" in lower or "free-model whitelist" in lower:
        return PoolErrorCategory.BLOCKED_MODEL, float("inf")
    if any(k in lower for k in ("global credentials", "opencode cli was not found", "missing required worker agent", "global permission")):
        return PoolErrorCategory.GLOBAL_CONFIG_ERROR, 0.0
    if any(k in lower for k in ("invalid parameter", "permission denied", "unauthorized", "bad request", "400", "401", "403")):
        return PoolErrorCategory.MODEL_PERMANENT_ERROR, float("inf")
    if "tpm" in lower or "tokens per minute" in lower:
        return PoolErrorCategory.TPM_LIMIT, max(DEFAULT_TPM_COOLDOWN, retry_after_seconds or 0.0)
    if "429" in lower or "rate limit" in lower or "rate-limit" in lower or "too many requests" in lower or "quota" in lower:
        return PoolErrorCategory.RATE_LIMIT, max(DEFAULT_RATE_LIMIT_COOLDOWN, retry_after_seconds or 0.0)
    if "timeout" in lower or "timed out" in lower:
        return PoolErrorCategory.TIMEOUT, DEFAULT_TIMEOUT_COOLDOWN
    if "empty" in lower and ("output" in lower or "response" in lower):
        return PoolErrorCategory.EMPTY_OUTPUT, DEFAULT_EMPTY_COOLDOWN
    return PoolErrorCategory.TRANSIENT_ERROR, max(DEFAULT_TRANSIENT_COOLDOWN, retry_after_seconds or 0.0)


class FreeModelPool:
    """Round-robin pool over the caller-supplied authorized free models with a 15-min minimum wait window."""

    def __init__(
        self,
        models: tuple[str, ...] | list[str],
        *,
        min_wait_seconds: float = DEFAULT_MIN_POOL_WAIT_SECONDS,
        poll_interval_seconds: float = DEFAULT_POLL_INTERVAL_SECONDS,
        clock: Callable[[], float] = time.monotonic,
        sleeper: Callable[[float], None] = time.sleep,
    ) -> None:
        supplied = tuple(str(model).strip() for model in models)
        self.models: tuple[str, ...] = tuple(
            normalize_whitelist_model(model, supplied) for model in supplied
        )
        if len(set(self.models)) != len(self.models):
            raise ValueError("FreeModelPool model IDs must be unique.")
        if not self.models:
            raise ValueError("FreeModelPool requires at least one authorized free model.")
        self.min_wait_seconds = float(min_wait_seconds)
        self.poll_interval_seconds = float(poll_interval_seconds)
        self.clock = clock
        self.sleeper = sleeper
        self.states: dict[str, ModelState] = {m: ModelState(model_id=m) for m in self.models}
        self._cursor = 0

    def _snapshot_states(self, now: float) -> dict[str, dict[str, Any]]:
        return {
            m: {
                "available": st.is_available(now),
                "remaining_cooldown_seconds": round(st.remaining_cooldown(now), 2),
                "last_error": st.last_error,
                "last_error_category": st.last_error_category,
                "consecutive_failures": st.consecutive_failures,
            }
            for m, st in self.states.items()
        }

    def run_with_pool(
        self,
        dispatch_fn: Callable[[str], Any],
    ) -> PoolDispatchResult:
        """
        Execute dispatch_fn(model_id) across the free-model pool.
        dispatch_fn should return a result on success or raise an Exception on failure.
        """
        pool_unavailable_since: float | None = None
        attempts = 0
        n = len(self.models)

        while True:
            now = self.clock()
            selected: str | None = None
            for offset in range(n):
                idx = (self._cursor + offset) % n
                candidate = self.models[idx]
                if self.states[candidate].is_available(now):
                    selected = candidate
                    self._cursor = (idx + 1) % n
                    break

            if selected is None:
                if pool_unavailable_since is None:
                    pool_unavailable_since = now
                elapsed_unavailable = now - pool_unavailable_since
                if elapsed_unavailable >= self.min_wait_seconds:
                    return PoolDispatchResult(
                        status="MODEL_POOL_UNAVAILABLE",
                        attempts=attempts,
                        elapsed_seconds=elapsed_unavailable,
                        error=(
                            f"All free models remained unavailable for the full "
                            f"{self.min_wait_seconds:.0f}s wait window."
                        ),
                        model_states=self._snapshot_states(now),
                    )
                next_ready = min(st.cooldown_until for st in self.states.values())
                remaining_window = self.min_wait_seconds - elapsed_unavailable
                wait_for = min(
                    max(0.1, next_ready - now),
                    max(0.1, self.poll_interval_seconds),
                    remaining_window,
                )
                self.sleeper(wait_for)
                continue

            # Ensure model passes the authorized route before calling dispatch_fn
            safe_model = normalize_whitelist_model(selected, self.models)
            attempts += 1
            try:
                res = dispatch_fn(safe_model)
                st = self.states[safe_model]
                st.consecutive_failures = 0
                st.last_error = None
                st.last_error_category = None
                return PoolDispatchResult(
                    status="SUCCESS",
                    model_id=safe_model,
                    result=res,
                    attempts=attempts,
                    elapsed_seconds=0.0 if pool_unavailable_since is None else (self.clock() - pool_unavailable_since),
                    model_states=self._snapshot_states(self.clock()),
                )
            except Exception as exc:
                err_now = self.clock()
                retry_after = getattr(exc, "retry_after_seconds", None)
                category, cooldown = classify_worker_error(str(exc), retry_after_seconds=retry_after)
                if category == PoolErrorCategory.GLOBAL_CONFIG_ERROR:
                    return PoolDispatchResult(
                        status="NON_RETRYABLE_ERROR",
                        model_id=safe_model,
                        attempts=attempts,
                        error=str(exc),
                        model_states=self._snapshot_states(err_now),
                    )
                st = self.states[safe_model]
                st.consecutive_failures += 1
                st.last_error = str(exc)
                st.last_error_category = category
                st.cooldown_until = float("inf") if cooldown == float("inf") else (err_now + cooldown)
                if all(s.cooldown_until == float("inf") for s in self.states.values()):
                    return PoolDispatchResult(
                        status="MODEL_POOL_UNAVAILABLE",
                        attempts=attempts,
                        elapsed_seconds=0.0 if pool_unavailable_since is None else (err_now - pool_unavailable_since),
                        error="All free models were permanently isolated due to model-level errors.",
                        model_states=self._snapshot_states(err_now),
                    )
                if pool_unavailable_since is None and all(not s.is_available(err_now) for s in self.states.values()):
                    pool_unavailable_since = err_now
