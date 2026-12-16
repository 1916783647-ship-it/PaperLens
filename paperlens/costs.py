"""Optional local price schedule. Return unknown if the server omits required counters."""

from decimal import Decimal, InvalidOperation


def estimate(prices, provider, model, usage):
    rates = prices.get(provider, {}).get(model)
    if not rates or not isinstance(usage, dict):
        return None
    inp = usage.get("input_tokens", usage.get("prompt_tokens"))
    out = usage.get("output_tokens", usage.get("completion_tokens"))
    details = usage.get("input_tokens_details") or usage.get("prompt_tokens_details") or {}
    cached = usage.get("prompt_cache_hit_tokens", details.get("cached_tokens"))
    if type(inp) is not int or type(out) is not int or inp < 0 or out < 0:
        return None
    if cached is None and rates.get("cached_input") != rates.get("input") and "cached_input" in rates:
        return None
    cached = 0 if cached is None else cached
    if type(cached) is not int or not 0 <= cached <= inp:
        return None
    try:
        standard, discount, output = [
            Decimal(str(x))
            for x in (rates["input"], rates.get("cached_input", rates["input"]), rates["output"])
        ]
        if (
            not all(x.is_finite() and x >= 0 for x in (standard, discount, output))
            or not rates["currency"]
        ):
            return None
        amount = ((inp - cached) * standard + cached * discount + out * output) / 1_000_000
        return dict(
            amount=str(amount), currency=rates["currency"], basis="local_tariff_per_million_tokens"
        )
    except (KeyError, InvalidOperation, ValueError):
        return None
