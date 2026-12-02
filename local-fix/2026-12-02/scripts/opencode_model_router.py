from __future__ import annotations

import json
import math
from pathlib import Path
from typing import Any


DEFAULT_POLICY: dict[str, Any] = {
    "schema_version": 1,
    "paid_fallback_enabled": False,
    "unknown_price_policy": "exclude",
    "allow_over_limit": False,
    "roles": {},
}


def load_model_policy(path: str | Path) -> dict[str, Any]:
    """Load local policy; missing files use conservative defaults."""
    path = Path(path)
    if not path.is_file():
        return dict(DEFAULT_POLICY)
    with path.open("r", encoding="utf-8") as stream:
        policy = json.load(stream)
    if not isinstance(policy, dict):
        raise ValueError(f"Model policy must be a JSON object: {path}")
    merged = dict(DEFAULT_POLICY)
    merged.update(policy)
    roles = policy.get("roles", {})
    if not isinstance(roles, dict):
        raise ValueError("Model policy roles must be an object.")
    merged["roles"] = roles
    return merged


def _number(value: Any) -> float | None:
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, (int, float)):
        number = float(value)
    elif isinstance(value, str):
        try:
            number = float(value.strip())
        except ValueError:
            return None
    else:
        return None
    if not math.isfinite(number) or number < 0:
        return None
    return number


def _price_leaf_values(value: Any, parent_key: str = "") -> list[float]:
    ignored = (
        "token", "threshold", "context_length", "contextlength",
        "max_tokens", "min_tokens", "unit", "currency", "limit",
        "start_time", "end_time", "from", "to",
    )
    if any(term in parent_key.lower() for term in ignored):
        return []

    scalar = _number(value)
    if scalar is not None:
        return [scalar]
    if isinstance(value, dict):
        if "price" in value:
            return _price_leaf_values(value["price"], "price")
        values: list[float] = []
        for key, child in value.items():
            values.extend(_price_leaf_values(child, str(key)))
        return values
    if isinstance(value, list):
        values = []
        for child in value:
            values.extend(_price_leaf_values(child, parent_key))
        return values
    return []


def _parse_price(value: Any) -> float | None:
    values = _price_leaf_values(value)
    # Unknown tiered rules use their highest published numeric rate as a safe upper bound.
    return max(values) if values else None


def _cache_price(cache: Any, key: str) -> float | None:
    if cache is None or not isinstance(cache, dict):
        return None
    if key not in cache:
        return 0.0
    return _parse_price(cache.get(key))


def extract_model_prices(model: dict[str, Any]) -> dict[str, float | None]:
    cost = model.get("cost")
    if isinstance(cost, list):
        # Project Model API shape: cost is a list of price tiers (worst tier wins).
        keys = ("input", "output", "cache_read", "cache_write")
        if not cost:
            return {key: None for key in keys}
        values: dict[str, list[float]] = {key: [] for key in keys}
        for tier in cost:
            if not isinstance(tier, dict):
                return {key: None for key in keys}
            cache = tier.get("cache")
            raw_values = {
                "input": tier.get("input"),
                "output": tier.get("output"),
                "cache_read": cache.get("read") if isinstance(cache, dict) else None,
                "cache_write": cache.get("write") if isinstance(cache, dict) else None,
            }
            for key, raw in raw_values.items():
                parsed = _number(raw)
                if parsed is None:
                    return {item: None for item in keys}
                values[key].append(parsed)
        return {key: max(items) if items else None for key, items in values.items()}

    text_cost = cost.get("text", {}) if isinstance(cost, dict) else {}
    input_info = text_cost.get("input", {}) if isinstance(text_cost, dict) else {}
    output_info = text_cost.get("output", {}) if isinstance(text_cost, dict) else {}
    if not isinstance(input_info, dict):
        input_info = {}
    if not isinstance(output_info, dict):
        output_info = {}
    cache = input_info.get("cache", {})
    return {
        "input": _parse_price(input_info.get("price")),
        "output": _parse_price(output_info.get("price")),
        "cache_read": _cache_price(cache, "read"),
        "cache_write": _cache_price(cache, "write"),
    }


def _first_int(values: list[Any]) -> int | None:
    for value in values:
        number = _number(value)
        if number is not None and number > 0:
            return int(number)
    return None


def _context_limits(model: dict[str, Any]) -> tuple[int | None, int | None]:
    limit = model.get("limit") if isinstance(model.get("limit"), dict) else {}
    top_provider = (
        model.get("top_provider")
        if isinstance(model.get("top_provider"), dict)
        else {}
    )
    context = _first_int([
        model.get("context_length"),
        model.get("contextLength"),
        limit.get("context"),
        limit.get("context_length"),
        top_provider.get("context_length"),
    ])
    output = _first_int([
        model.get("max_output_tokens"),
        model.get("max_completion_tokens"),
        limit.get("output"),
        limit.get("max_output_tokens"),
        top_provider.get("max_completion_tokens"),
    ])
    return context, output


def _estimate_cost(
    prices: dict[str, float | None],
    token_estimates: dict[str, Any],
) -> float | None:
    required = ("input", "output", "cache_read", "cache_write")
    if any(prices.get(key) is None for key in required):
        return None
    if any(_number(token_estimates.get(key)) is None for key in required):
        return None
    total = sum(
        float(token_estimates[key]) * float(prices[key])
        for key in required
    )
    return total / 1_000_000.0


def _model_availability(model: dict[str, Any]) -> tuple[bool, str]:
    """Interpret only explicit availability signals; an API-listed model is otherwise selectable."""
    status_value = model.get("status")
    if isinstance(status_value, dict):
        status_value = status_value.get("status") or status_value.get("state")
    status = str(status_value).strip().casefold() if status_value is not None else ""

    unavailable_statuses = {
        "disabled", "deprecated", "retired", "unavailable", "inactive",
        "offline", "removed", "sunset", "suspended", "blocked",
    }
    if status in unavailable_statuses:
        return False, status

    for key in ("enabled", "active", "available", "is_enabled", "is_active", "is_available"):
        if model.get(key) is False:
            return False, status or f"{key}=false"
    for key in ("disabled", "deprecated", "deleted", "archived", "is_disabled", "is_deprecated"):
        if model.get(key) is True:
            return False, status or f"{key}=true"

    return True, status or "listed"


def rank_models(
    models: list[dict[str, Any]],
    role: str,
    policy: dict[str, Any],
) -> list[dict[str, Any]]:
    """Return free models first, then explicitly authorized paid models by task cost."""
    roles = policy.get("roles", {})
    role_policy = roles.get(role, {}) if isinstance(roles, dict) else {}
    if not isinstance(role_policy, dict):
        role_policy = {}

    allowed_ids = set(role_policy.get("allowed_model_ids") or [])
    allowed_paid_ids = set(role_policy.get("allowed_paid_model_ids") or [])
    preferred_ids = list(role_policy.get("preferred_model_ids") or [])
    preferred_rank = {model_id: index for index, model_id in enumerate(preferred_ids)}

    paid_enabled = (
        bool(policy.get("paid_fallback_enabled", False))
        and bool(role_policy.get("allow_paid_fallback", False))
    )
    max_estimated_cost = _number(role_policy.get("max_estimated_cost_usd"))
    estimates = role_policy.get("estimated_tokens", {})
    if not isinstance(estimates, dict):
        estimates = {}

    min_context = _number(role_policy.get("min_context_tokens")) or 0
    min_output = _number(role_policy.get("min_output_tokens")) or 0

    free_candidates: list[tuple[int, dict[str, Any]]] = []
    paid_candidates: list[tuple[float, int, dict[str, Any]]] = []

    for index, model in enumerate(models):
        local_model_id = model.get("id") or model.get("modelID")
        provider_id = model.get("providerID") or model.get("provider_id")
        if not isinstance(local_model_id, str) or not local_model_id:
            continue
        if provider_id is not None and (
            not isinstance(provider_id, str) or not provider_id or provider_id.strip() != provider_id
        ):
            continue
        model_id = f"{provider_id}/{local_model_id}" if provider_id else local_model_id
        available, model_status = _model_availability(model)
        if not available:
            continue
        if allowed_ids and model_id not in allowed_ids:
            continue

        context_length, max_output_tokens = _context_limits(model)
        if context_length is not None and context_length < min_context:
            continue
        if max_output_tokens is not None and max_output_tokens < min_output:
            continue

        prices = extract_model_prices(model)
        if any(
            prices[key] is None
            for key in ("input", "output", "cache_read", "cache_write")
        ):
            continue

        is_free = all(
            prices[key] == 0
            for key in ("input", "output", "cache_read", "cache_write")
        )
        capabilities = model.get("capabilities", {})
        if not isinstance(capabilities, dict):
            capabilities = {}
        legacy_modalities = model.get("modalities", {})
        if not isinstance(legacy_modalities, dict):
            legacy_modalities = {}
        candidate = {
            "model_id": model_id,
            "model_local_id": local_model_id,
            "provider_id": provider_id,
            "name": model.get("name", model_id),
            "model_status": model_status,
            "availability": "available",
            "pricing_class": "free" if is_free else "paid",
            "prices_per_million_tokens": prices,
            "context_length": context_length,
            "max_output_tokens": max_output_tokens,
            "input_modalities": list(
                capabilities.get("input") or legacy_modalities.get("input") or []
            ),
            "output_modalities": list(
                capabilities.get("output") or legacy_modalities.get("output") or []
            ),
            "capabilities": capabilities,
            "model_type": model.get("type", "chat"),
            "family": model.get("family"),
            "variants": model.get("variants", []),
            "estimated_cost_usd": (
                0.0 if is_free else _estimate_cost(prices, estimates)
            ),
            "catalog_index": index,
        }

        if is_free:
            free_candidates.append(
                (preferred_rank.get(model_id, len(preferred_rank)), candidate)
            )
            continue

        if (
            not paid_enabled
            or model_id not in allowed_paid_ids
            or max_estimated_cost is None
        ):
            continue
        estimate = candidate["estimated_cost_usd"]
        if estimate is None or estimate > max_estimated_cost:
            continue
        paid_candidates.append(
            (estimate, preferred_rank.get(model_id, len(preferred_rank)), candidate)
        )

    free_candidates.sort(key=lambda item: (item[0], item[1]["catalog_index"]))
    paid_candidates.sort(
        key=lambda item: (item[0], item[1], item[2]["catalog_index"])
    )
    return [item[1] for item in free_candidates] + [
        item[2] for item in paid_candidates
    ]
