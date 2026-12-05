import sys
from pathlib import Path
from unittest.mock import patch

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))

import free_model_pool as pool_mod
import opencode_cli_runner as runner


# The pool is fed by the live shared route, never by a hardcoded module list.
MODEL_IDS = (
    "iceman-contributor-free",
    "beam-free",
)


class FakeClock:
    def __init__(self, start: float = 1000.0) -> None:
        self.now = start
        self.sleeps: list[float] = []

    def __call__(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.now += seconds


def _pool(clock, **overrides):
    kwargs = {"models": MODEL_IDS, "clock": clock, "sleeper": clock.sleep}
    kwargs.update(overrides)
    return pool_mod.FreeModelPool(**kwargs)


def test_first_model_429_second_succeeds():
    clock = FakeClock()
    pool = _pool(clock)
    called: list[str] = []

    def dispatch(model_id: str):
        called.append(model_id)
        if model_id == "iceman-contributor-free":
            raise RuntimeError("HTTP 429 Too Many Requests")
        return {"ok": True, "model": model_id}

    res = pool.run_with_pool(dispatch)
    assert res.status == "SUCCESS"
    assert res.model_id == "beam-free"
    assert called == ["iceman-contributor-free", "beam-free"]


def test_first_model_timeout_other_models_continue():
    clock = FakeClock()
    pool = _pool(clock)
    called: list[str] = []

    def dispatch(model_id: str):
        called.append(model_id)
        if model_id == "iceman-contributor-free":
            raise TimeoutError("Network request timed out")
        return {"ok": True, "model": model_id}

    res = pool.run_with_pool(dispatch)
    assert res.status == "SUCCESS"
    assert res.model_id == "beam-free"
    assert called == ["iceman-contributor-free", "beam-free"]


def test_long_retry_after_does_not_block_others():
    clock = FakeClock()
    pool = _pool(
        clock,
        models=("longcat-2.5-free", "iceman-contributor-free", "beam-free"),
    )
    called: list[str] = []

    def dispatch(model_id: str):
        called.append(model_id)
        if model_id == "longcat-2.5-free":
            raise RuntimeError("429 rate limit retryAfterMs=3600000")
        return {"ok": True, "model": model_id}

    res = pool.run_with_pool(dispatch)
    assert res.status == "SUCCESS"
    assert res.model_id == "iceman-contributor-free"
    assert clock.sleeps == []
    assert pool.states["longcat-2.5-free"].remaining_cooldown(clock()) > 3500.0


def test_recovers_after_multiple_rounds_within_15_min():
    clock = FakeClock()
    pool = _pool(clock, min_wait_seconds=900.0, poll_interval_seconds=5.0)
    attempts_by_model: dict[str, int] = {}

    def dispatch(model_id: str):
        attempts_by_model[model_id] = attempts_by_model.get(model_id, 0) + 1
        if clock() < 1120.0:
            raise RuntimeError("429 rate limit")
        return {"recovered": model_id}

    res = pool.run_with_pool(dispatch)
    assert res.status == "SUCCESS"
    assert clock() >= 1120.0
    assert clock() < 1000.0 + 900.0


def test_returns_unavailable_only_after_full_15_min_window():
    clock = FakeClock()
    pool = _pool(clock, min_wait_seconds=900.0, poll_interval_seconds=5.0)

    def dispatch(model_id: str):
        raise RuntimeError("429 rate limit")

    res = pool.run_with_pool(dispatch)
    assert res.status == "MODEL_POOL_UNAVAILABLE"
    assert res.elapsed_seconds >= 900.0
    assert set(res.model_states.keys()) == set(MODEL_IDS)
    for st in res.model_states.values():
        assert st["last_error_category"] == pool_mod.PoolErrorCategory.RATE_LIMIT


def test_paid_or_unknown_model_rejected_before_pool():
    # A model outside the authorized free route is rejected by the route check.
    with pytest.raises(ValueError):
        pool_mod.normalize_whitelist_model("gpt-4o", MODEL_IDS)

    # An empty route must fail closed instead of falling back to any hardcoded list.
    with pytest.raises(ValueError):
        pool_mod.normalize_whitelist_model("iceman-contributor-free")
    with pytest.raises(ValueError):
        pool_mod.FreeModelPool(models=())

    with patch.object(runner.subprocess, "Popen") as mock_popen:
        with pytest.raises(ValueError):
            runner.cli_model_id("gpt-4o")
    mock_popen.assert_not_called()


def test_single_model_permanent_error_isolates_only_that_model():
    clock = FakeClock()
    pool = _pool(clock)
    called: list[str] = []

    def dispatch(model_id: str):
        called.append(model_id)
        if model_id == "iceman-contributor-free":
            raise RuntimeError("HTTP 401 unauthorized for this model")
        return {"ok": True, "model": model_id}

    res = pool.run_with_pool(dispatch)
    assert res.status == "SUCCESS"
    assert res.model_id == "beam-free"
    assert called == ["iceman-contributor-free", "beam-free"]


def test_global_config_error_stops_immediately():
    clock = FakeClock()
    pool = _pool(clock)

    def dispatch(model_id: str):
        raise RuntimeError("OpenCode CLI was not found on PATH.")

    res = pool.run_with_pool(dispatch)
    assert res.status == "NON_RETRYABLE_ERROR"
    assert res.attempts == 1


def test_orchestrator_dispatch_entry_uses_live_free_route():
    import scripts.worker_orchestrator as wo

    clock = FakeClock()
    called: list[str] = []
    routes = {
        "translator": [
            {"model_id": "iceman-contributor-free", "pricing_class": "free"},
            {"model_id": "beam-free", "pricing_class": "free"},
        ]
    }

    def fake_start(model_id: str):
        called.append(model_id)
        if model_id == "iceman-contributor-free":
            raise RuntimeError("429 rate limit")
        return {"job_id": f"cli-{model_id}"}

    with patch.object(wo, "_load_runtime_model_routes", return_value=(None, {}, routes)):
        res = wo.dispatch_with_free_model_pool(
            fake_start,
            clock=clock,
            sleeper=clock.sleep,
            project_root=str(ROOT),
            role="translator",
        )
    assert res.status == "SUCCESS"
    assert res.model_id == "beam-free"
    assert called == ["iceman-contributor-free", "beam-free"]


def test_orchestrator_dispatch_entry_fails_closed_without_free_route():
    import scripts.worker_orchestrator as wo

    clock = FakeClock()
    called: list[str] = []

    def fake_start(model_id: str):
        called.append(model_id)
        return {"job_id": f"cli-{model_id}"}

    with patch.object(wo, "_load_runtime_model_routes", return_value=(None, {}, {"translator": []})):
        res = wo.dispatch_with_free_model_pool(
            fake_start,
            clock=clock,
            sleeper=clock.sleep,
            project_root=str(ROOT),
            role="translator",
        )
    assert res.status == "MODEL_POOL_UNAVAILABLE"
    assert called == []