"""
Thin wrapper around the Anthropic Messages API that logs tokens, latency and cost for every call.


Design notes (talk about these in client meetings):
- One choke point for all model calls means one place to add timeouts, retries, budgets, redaction and audit logging.
- Prices are read from the environment, never hard-coded, because they change.
- The anthropic package is imported lazily so unit tests can run with a fake client and no API key.
"""

# Enables lazy evaluation of type annotations; supports syntax such as `str | None`
from __future__ import annotations


# Used to serialize each LLM call record as a JSON line in the log file
import json

# Used to read model names and token prices from environment variables
import os

# Used to measure how long each LLM API call takes
import time

# dataclass: automatically creates __init__, __repr__, etc. for LLMResult
# field: lets us configure a dataclass field, such as hiding `raw` from repr
from dataclasses import dataclass, field

# Path provides cross-platform file-path handling for the JSONL log file
from pathlib import Path

# Any means "any type"; used for the injected client and the raw API response
from typing import Any



@dataclass
class LLMResult:
    # The extracted text content returned by the model
    text: str

    # Number of prompt/input tokens billed for this call
    input_tokens: int

    # Number of completion/output tokens billed for this call
    output_tokens: int

    # Wall-clock time taken by the API request, in seconds
    latency_s: float

    # Estimated USD cost for this individual call
    cost_usd: float

    # The complete original Anthropic response object
    # default=None means it is optional
    # repr=False prevents potentially huge response objects from appearing in debug output
    raw: Any = field(default=None, repr=False)



class LLM:
    def __init__(
        self,
        # Optional model override; if omitted, falls back to an environment variable
        model: str | None = None,

        # Optional pre-built/fake Anthropic client; mainly useful for tests
        client: Any = None,

        # Optional JSONL audit-log location; passing None disables logging
        log_path: str | Path | None = "llm_calls.jsonl",

        # Optional input-token price per million tokens; overrides the environment value
        price_in_per_mtok: float | None = None,

        # Optional output-token price per million tokens; overrides the environment value
        price_out_per_mtok: float | None = None,

        # Maximum time to wait for an Anthropic API response
        timeout_s: float = 60.0,
    ) -> None:
        # Use the explicitly supplied model if provided;
        # otherwise read ANTHROPIC_MODEL from the environment;
        # otherwise use the default model name
        self.model = model or os.getenv("ANTHROPIC_MODEL", "claude-sonnet-5-5")

        # Convert the log path to a Path object for consistent file handling;
        # if log_path is None, keep it None so logging is disabled
        self.log_path = Path(log_path) if log_path else None

        # Use an explicitly supplied input price if provided;
        # otherwise read PRICE_IN_PER_MTOK from the environment;
        # otherwise default to 0 so cost calculations do not crash
        self.price_in = price_in_per_mtok if price_in_per_mtok is not None else float(os.getenv("PRICE_IN_PER_MTOK", "0"))

        # Same fallback logic for the output-token price
        self.price_out = price_out_per_mtok if price_out_per_mtok is not None else float(os.getenv("PRICE_OUT_PER_MTOK", "0"))

        # Store the request timeout for later use when creating the real client
        self.timeout_s = timeout_s

        # Store the injected client; it may be None until _get_client() is called
        self._client = client

        # Running totals across every complete() call made by this LLM instance
        self.total_cost_usd = 0.0
        self.total_input_tokens = 0
        self.total_output_tokens = 0


    def _get_client(self) -> Any:
        # If no client was injected, create one now
        if self._client is None:
            # Lazy import: the anthropic package is only imported when actually needed
            # This lets unit tests use a fake client without installing/configuring Anthropic
            from anthropic import Anthropic  # lazy import

            # Create the real Anthropic client
            # It automatically reads ANTHROPIC_API_KEY from the environment
            self._client = Anthropic(timeout=self.timeout_s)  # reads ANTHROPIC_API_KEY from the environment

        # Return either the injected test client or the real Anthropic client
        return self._client


    def complete(
        self,
        # Chat history in Anthropic Messages API format
        messages: list[dict],

        # Optional system prompt, such as "You are a precise data extraction engine."
        system: str | None = None,

        # Maximum number of output tokens the model may generate
        max_tokens: int = 1024,

        # Optional tool definitions for tool-calling / function-calling
        tools: list[dict] | None = None,

        # Optional label written into the audit log, such as "extract"
        tag: str = "",
    ) -> LLMResult:
        # Build the base request arguments required by the Anthropic Messages API
        kwargs: dict[str, Any] = {"model": self.model, "max_tokens": max_tokens, "messages": messages}

        # Only include the system prompt if one was supplied
        if system:
            kwargs["system"] = system

        # Only include tools if tool definitions were supplied
        if tools:
            kwargs["tools"] = tools


        # Start a high-resolution timer immediately before the API request
        start = time.perf_counter()

        # Send the request to Anthropic; this is the single choke point for all model calls
        resp = self._get_client().messages.create(**kwargs)

        # Stop the timer and calculate elapsed seconds
        latency = time.perf_counter() - start


        # Build the response text by joining every content block that is a text block
        # getattr(..., "text", "") safely handles blocks that do not have a text attribute
        # getattr(..., "type", "") safely handles blocks that do not have a type attribute
        text = "".join(getattr(b, "text", "") for b in resp.content if getattr(b, "type", "") == "text")

        # Read input-token usage safely; use 0 if the attribute is missing or falsy
        in_tok = getattr(resp.usage, "input_tokens", 0) or 0

        # Read output-token usage safely; use 0 if the attribute is missing or falsy
        out_tok = getattr(resp.usage, "output_tokens", 0) or 0

        # Calculate cost:
        # input tokens * input price + output tokens * output price
        # then divide by 1,000,000 because prices are per million tokens
        cost = (in_tok * self.price_in + out_tok * self.price_out) / 1_000_000


        # Add this call's usage to the instance-wide running totals
        self.total_cost_usd += cost
        self.total_input_tokens += in_tok
        self.total_output_tokens += out_tok

        # Package the useful response data into a typed LLMResult object
        # The full raw response is retained for debugging but hidden from repr
        result = LLMResult(text=text, input_tokens=in_tok, output_tokens=out_tok, latency_s=latency, cost_usd=cost, raw=resp)

        # Write one audit-log record for this call, if logging is enabled
        self._log(tag, result)

        # Return the structured result to the caller
        return result


    def _log(self, tag: str, r: LLMResult) -> None:
        # If no log path was configured, silently skip logging
        if not self.log_path:
            return

        # Build one flat JSON-serializable record for this API call
        row = {
            # Human-readable UTC-style timestamp for when the call completed
            "ts": time.strftime("%Y-%m-%dT%H:%M:%S"),

            # Caller-supplied label, useful for distinguishing extraction, summarization, etc.
            "tag": tag,

            # Model used for this call
            "model": self.model,

            # Token usage for this call
            "input_tokens": r.input_tokens,
            "output_tokens": r.output_tokens,

            # Latency rounded to milliseconds for readable logs
            "latency_s": round(r.latency_s, 3),

            # Cost rounded to six decimal places for readable logs
            "cost_usd": round(r.cost_usd, 6),
        }

        # Open the log file in append mode
        # encoding="utf-8" ensures consistent text handling across systems
        with self.log_path.open("a", encoding="utf-8") as f:
            # Write the record as one JSON object followed by a newline
            # This creates JSONL: one valid JSON object per line
            f.write(json.dumps(row) + "\n")