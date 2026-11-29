"""Usage is observed provider metadata; unreported token usage stays unknown."""
import os
import time
from decimal import Decimal, InvalidOperation
from langchain_core.callbacks import UsageMetadataCallbackHandler, BaseCallbackHandler
from .errors import PublicAgentError


def _parse_int_env(name: str, default: int, low: int, high: int) -> int:
    raw = os.getenv(name)
    if raw is None or not raw.strip():
        return default
    try:
        value = int(raw.strip())
    except ValueError:
        return default
    return max(low, min(high, value))


def _parse_price_env(name: str) -> Decimal | None:
    raw = os.getenv(name)
    if raw is None or not raw.strip():
        return None
    try:
        value = Decimal(raw.strip())
    except InvalidOperation:
        return None
    if not value.is_finite() or value < 0:
        return None
    return value


class Calls(BaseCallbackHandler):
    raise_error = True

    def __init__(self):
        self.count = 0
        self.reported = 0
        self.limit = _parse_int_env("LLM_MAX_CALLS_PER_REQUEST", 8, 1, 40)

    def on_chat_model_start(self, *args, **kwargs):
        if self.count >= self.limit:
            raise PublicAgentError("本次请求达到模型调用次数上限")
        self.count += 1

    def on_llm_end(self, response, **kwargs):
        if any(
            getattr(g, "message", None) is not None and getattr(g.message, "usage_metadata", None)
            for group in response.generations
            for g in group
        ):
            self.reported += 1


class UsageMeter:
    def __init__(self):
        self.started = time.monotonic()
        self.tokens = UsageMetadataCallbackHandler()
        self.calls = Calls()
        self.tools = 0
        self.route = "supervisor"

    def event(self):
        usage = self.tokens.usage_metadata
        known = (bool(usage) and self.calls.reported == self.calls.count) or self.calls.count == 0
        inputs = sum(v.get("input_tokens", 0) for v in usage.values()) if known else None
        outputs = sum(v.get("output_tokens", 0) for v in usage.values()) if known else None
        # User-supplied rates, no baked-in pricing claims. Cache discounts are not inferred.
        input_price = _parse_price_env("LLM_INPUT_PRICE_PER_MILLION")
        output_price = _parse_price_env("LLM_OUTPUT_PRICE_PER_MILLION")
        cost = None
        if self.calls.count == 0:
            cost = "0"
        elif known and input_price is not None and output_price is not None:
            cost = str((Decimal(inputs) * input_price + Decimal(outputs) * output_price) / Decimal(1000000))
        return {
            "type": "usage",
            "route": self.route,
            "model_calls": self.calls.count,
            "tool_calls": self.tools,
            "input_tokens": inputs,
            "output_tokens": outputs,
            "provider_usage": usage,
            "usage_complete": known,
            "reported_calls": self.calls.reported,
            "input_price_per_million": os.getenv("LLM_INPUT_PRICE_PER_MILLION"),
            "output_price_per_million": os.getenv("LLM_OUTPUT_PRICE_PER_MILLION"),
            "estimated_cost": cost,
            "currency": os.getenv("LLM_PRICE_CURRENCY") or "unspecified",
            "pricing": "configured-estimate"
            if cost is not None and self.calls.count
            else "no-model-call"
            if not self.calls.count
            else "unknown",
            "elapsed_ms": round((time.monotonic() - self.started) * 1000),
        }
