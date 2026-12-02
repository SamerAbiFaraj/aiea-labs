"""
Thin, provider-neutral wrapper for model calls that logs tokens, latency and cost for every call.


Design notes (talk about these in client meetings):
- One choke point for all model calls means one place to add timeouts, retries, budgets, redaction and audit logging.
  It is also the one place that knows which provider you use, so switching provider is a config change, not a rewrite.
- Prices are read from the environment, never hard-coded, because they change.
- Provider SDKs are imported lazily so unit tests can run with a fake client and no API key.


Choosing a provider (set these in labs/.env):

    LLM_PROVIDER = anthropic | openai | gemini | openai_compatible     (default: anthropic)
    LLM_MODEL    = the model id from your provider's model list           (anthropic falls back to ANTHROPIC_MODEL)

    anthropic          -> ANTHROPIC_API_KEY
    openai             -> OPENAI_API_KEY
    gemini             -> GEMINI_API_KEY        (Google's OpenAI-compatible endpoint)
    openai_compatible  -> LLM_BASE_URL (+ LLM_API_KEY if the service needs one)
                          e.g. OpenRouter, Groq, Together, Mistral, or Ollama on your own machine

One message format for every provider:
The labs write messages in the Anthropic Messages format (text, image, tool_use and tool_result
blocks), because that is the format the lessons teach. For the other providers this module
translates the request into their format and translates the reply back, so `LLMResult.raw`
always has the same shape: `.content` (a list of text / tool_use blocks), `.stop_reason`
("end_turn" | "tool_use" | "max_tokens") and `.usage`. Lab code never needs to know which
provider answered.
"""

# Enables lazy evaluation of type annotations; supports syntax such as `str | None`
from __future__ import annotations


# Used to serialize each LLM call record as a JSON line, and tool arguments for OpenAI-style APIs
import json

# Used to read the provider, model names, keys and token prices from environment variables
import os

# Used to measure how long each LLM API call takes
import time

# Used to make up a tool-call id if a provider does not return one
import uuid

# dataclass: automatically creates __init__, __repr__, etc.
# field: lets us configure a dataclass field, such as hiding `raw` from repr
from dataclasses import dataclass, field

# Path provides cross-platform file-path handling for the JSONL log file
from pathlib import Path

# Any means "any type"; used for the injected client and the raw API response
from typing import Any


# ---------------------------------------------------------------------------------------------
# Provider configuration
# ---------------------------------------------------------------------------------------------

# Every provider this wrapper knows how to talk to
PROVIDERS = ("anthropic", "openai", "gemini", "openai_compatible")

# Which environment variable holds the API key for each provider
KEY_ENV = {
    "anthropic": "ANTHROPIC_API_KEY",
    "openai": "OPENAI_API_KEY",
    "gemini": "GEMINI_API_KEY",
    "openai_compatible": "LLM_API_KEY",
}

# Google's OpenAI-compatible endpoint for Gemini models
GEMINI_BASE_URL = "https://generativelanguage.googleapis.com/v1beta/openai/"

# The default model when the provider is Anthropic and no model is configured
DEFAULT_ANTHROPIC_MODEL = "claude-sonnet-5-5"


def provider_from_env() -> str:
    """Return the configured provider, checked against the supported list."""
    provider = (os.getenv("LLM_PROVIDER") or "anthropic").strip().lower()
    if provider not in PROVIDERS:
        raise ValueError(f"LLM_PROVIDER={provider!r} is not supported; use one of: {', '.join(PROVIDERS)}")
    return provider


def resolve_model(provider: str, model: str | None = None) -> str:
    """Pick the model id: explicit argument, then LLM_MODEL, then (Anthropic only) ANTHROPIC_MODEL / default."""
    chosen = model or os.getenv("LLM_MODEL")
    if chosen:
        return chosen
    if provider == "anthropic":
        return os.getenv("ANTHROPIC_MODEL", DEFAULT_ANTHROPIC_MODEL)
    # We do not guess a model id for other providers: ids change often and a wrong guess fails later and confusingly
    raise ValueError(
        f"LLM_MODEL is not set. With LLM_PROVIDER={provider}, set LLM_MODEL in labs/.env to a model id "
        "from your provider's model list (choose one that supports tool calling and, for Week 2, images)."
    )


# ---------------------------------------------------------------------------------------------
# The one response shape every provider is translated into
# ---------------------------------------------------------------------------------------------

@dataclass
class TextBlock:
    text: str
    type: str = "text"


@dataclass
class ToolUseBlock:
    id: str
    name: str
    input: dict
    type: str = "tool_use"


@dataclass
class Usage:
    input_tokens: int = 0
    output_tokens: int = 0


@dataclass
class NormalizedResponse:
    """A non-Anthropic reply, reshaped to look like an Anthropic Messages response."""

    content: list
    stop_reason: str
    usage: Usage
    model: str = ""
    # The provider's own response object, kept for debugging
    provider_raw: Any = field(default=None, repr=False)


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

    # The response in Anthropic Messages shape (.content, .stop_reason, .usage), whatever the provider.
    # For Anthropic it is the SDK's own response object; for the others it is a NormalizedResponse.
    # repr=False prevents potentially huge response objects from appearing in debug output
    raw: Any = field(default=None, repr=False)


# ---------------------------------------------------------------------------------------------
# Translation: Anthropic-format request -> OpenAI Chat Completions format (used by openai,
# gemini and openai_compatible), and the reply back again
# ---------------------------------------------------------------------------------------------

def _as_dict(block: Any) -> dict:
    """Accept a plain dict or an SDK block object."""
    if isinstance(block, dict):
        return block
    if hasattr(block, "model_dump"):
        return block.model_dump(exclude_none=True)
    return dict(vars(block))


def _tool_result_text(block: dict) -> str:
    """A tool_result's content may be a string or a list of text blocks; OpenAI wants a string."""
    content = block.get("content", "")
    if isinstance(content, list):
        content = "".join(_as_dict(c).get("text", "") for c in content)
    text = content if isinstance(content, str) else json.dumps(content)
    return f"ERROR: {text}" if block.get("is_error") else text


def to_openai_messages(messages: list[dict], system: str | None = None,
                       tool_call_extras: dict[str, dict] | None = None) -> list[dict]:
    """Translate Anthropic-format messages into OpenAI Chat Completions messages.

    - system prompt          -> a leading {"role": "system"} message
    - image block (base64)   -> an image_url part with a data: URL
    - assistant tool_use     -> an assistant message with tool_calls
    - user tool_result       -> one {"role": "tool"} message per result, placed straight after the call
    - thinking blocks        -> dropped (they are Anthropic-only)
    """
    extras = tool_call_extras or {}
    out: list[dict] = []
    if system:
        out.append({"role": "system", "content": system})

    for msg in messages:
        role, content = msg["role"], msg["content"]

        # Plain string content is the same in both formats
        if isinstance(content, str):
            out.append({"role": role, "content": content})
            continue

        if role == "assistant":
            texts: list[str] = []
            calls: list[dict] = []
            for raw_block in content:
                b = _as_dict(raw_block)
                kind = b.get("type")
                if kind == "text":
                    texts.append(b.get("text", ""))
                elif kind == "tool_use":
                    call = {
                        "id": b["id"],
                        "type": "function",
                        "function": {"name": b["name"], "arguments": json.dumps(b.get("input") or {})},
                    }
                    # Some providers attach extra data to a tool call that must be sent back unchanged
                    # (Gemini's thought signatures, for example); we kept it when the call arrived.
                    call.update(extras.get(b["id"], {}))
                    calls.append(call)
                # thinking / redacted_thinking: Anthropic-only, nothing to send
            assistant: dict[str, Any] = {"role": "assistant", "content": "".join(texts) or None}
            if calls:
                assistant["tool_calls"] = calls
            out.append(assistant)
            continue

        # User message made of blocks
        parts: list[dict] = []
        for raw_block in content:
            b = _as_dict(raw_block)
            kind = b.get("type")
            if kind == "tool_result":
                out.append({"role": "tool", "tool_call_id": b["tool_use_id"], "content": _tool_result_text(b)})
            elif kind == "text":
                parts.append({"type": "text", "text": b.get("text", "")})
            elif kind == "image":
                source = b.get("source", {})
                if source.get("type") == "base64":
                    url = f"data:{source['media_type']};base64,{source['data']}"
                elif source.get("type") == "url":
                    url = source["url"]
                else:
                    raise ValueError(f"unsupported image source {source.get('type')!r}")
                parts.append({"type": "image_url", "image_url": {"url": url}})
            else:
                raise ValueError(f"content block type {kind!r} has no equivalent outside Anthropic")
        if parts:
            out.append({"role": role, "content": parts})
    return out


def to_openai_tools(tools: list[dict]) -> list[dict]:
    """Anthropic tool specs use `input_schema`; OpenAI-style APIs wrap the same JSON Schema as a function."""
    return [
        {
            "type": "function",
            "function": {
                "name": t["name"],
                "description": t.get("description", ""),
                "parameters": t.get("input_schema", {"type": "object", "properties": {}}),
            },
        }
        for t in tools
    ]


def _get(obj: Any, name: str, default: Any = None) -> Any:
    """Read an attribute from an SDK object or a key from a dict."""
    if isinstance(obj, dict):
        return obj.get(name, default)
    return getattr(obj, name, default)


def from_openai_response(resp: Any) -> tuple[NormalizedResponse, dict[str, dict]]:
    """Translate an OpenAI Chat Completions reply into the Anthropic shape.

    Returns the normalized response plus any extra per-tool-call data the provider sent,
    keyed by tool-call id, which must be echoed back on the next request.
    """
    choice = _get(resp, "choices")[0]
    message = _get(choice, "message")
    blocks: list = []
    extras: dict[str, dict] = {}

    text = _get(message, "content") or ""
    if text:
        blocks.append(TextBlock(text=text))

    for call in _get(message, "tool_calls") or []:
        fn = _get(call, "function")
        call_id = _get(call, "id") or f"call_{uuid.uuid4().hex[:12]}"
        arguments = _get(fn, "arguments") or "{}"
        try:
            args = json.loads(arguments) if isinstance(arguments, str) else dict(arguments)
        except json.JSONDecodeError:
            # Keep the bad arguments so the tool fails with a readable error the model can fix
            args = {"_unparseable_arguments": arguments}
        blocks.append(ToolUseBlock(id=call_id, name=_get(fn, "name"), input=args))

        dumped = _as_dict(call)
        extra = {k: v for k, v in dumped.items() if k not in ("id", "type", "function", "index") and v is not None}
        if extra:
            extras[call_id] = extra

    finish = _get(choice, "finish_reason")
    if any(isinstance(b, ToolUseBlock) for b in blocks):
        stop_reason = "tool_use"  # some providers say "stop" even when they called a tool
    elif finish == "length":
        stop_reason = "max_tokens"
    else:
        stop_reason = "end_turn"

    usage = _get(resp, "usage")
    normalized = NormalizedResponse(
        content=blocks,
        stop_reason=stop_reason,
        usage=Usage(
            input_tokens=(_get(usage, "prompt_tokens", 0) or 0) if usage is not None else 0,
            output_tokens=(_get(usage, "completion_tokens", 0) or 0) if usage is not None else 0,
        ),
        model=_get(resp, "model", "") or "",
        provider_raw=resp,
    )
    return normalized, extras


# ---------------------------------------------------------------------------------------------
# The wrapper
# ---------------------------------------------------------------------------------------------

class LLM:
    def __init__(
        self,
        # Optional model override; if omitted, falls back to LLM_MODEL (or ANTHROPIC_MODEL for Anthropic)
        model: str | None = None,

        # Optional pre-built/fake client; mainly useful for tests
        client: Any = None,

        # Optional JSONL audit-log location; passing None disables logging
        log_path: str | Path | None = "llm_calls.jsonl",

        # Optional input-token price per million tokens; overrides the environment value
        price_in_per_mtok: float | None = None,

        # Optional output-token price per million tokens; overrides the environment value
        price_out_per_mtok: float | None = None,

        # Maximum time to wait for an API response
        timeout_s: float = 60.0,

        # Optional provider override; if omitted, read LLM_PROVIDER (default "anthropic")
        provider: str | None = None,
    ) -> None:
        # Which API we talk to; validated so a typo fails here, not at the first call
        self.provider = provider.strip().lower() if provider else provider_from_env()
        if self.provider not in PROVIDERS:
            raise ValueError(f"provider {self.provider!r} is not supported; use one of: {', '.join(PROVIDERS)}")

        # The model id to request
        self.model = resolve_model(self.provider, model)

        # Convert the log path to a Path object; None disables logging
        self.log_path = Path(log_path) if log_path else None

        # Prices: explicit argument, else environment, else 0 (log tokens only)
        self.price_in = price_in_per_mtok if price_in_per_mtok is not None else float(os.getenv("PRICE_IN_PER_MTOK", "0"))
        self.price_out = price_out_per_mtok if price_out_per_mtok is not None else float(os.getenv("PRICE_OUT_PER_MTOK", "0"))

        # Store the request timeout for later use when creating the real client
        self.timeout_s = timeout_s

        # Store the injected client; it may be None until _get_client() is called
        self._client = client

        # Extra per-tool-call data some providers require back on the next turn (see to_openai_messages)
        self._tool_call_extras: dict[str, dict] = {}

        # Running totals across every complete() call made by this LLM instance
        self.total_cost_usd = 0.0
        self.total_input_tokens = 0
        self.total_output_tokens = 0


    def _require_key(self) -> str | None:
        """Return the provider's API key, or fail with a message that names the variable to set."""
        name = KEY_ENV[self.provider]
        key = (os.getenv(name) or "").strip()
        if not key and self.provider != "openai_compatible":
            raise RuntimeError(f"{name} is not set. Add it to labs/.env (LLM_PROVIDER={self.provider}).")
        return key or None


    def _get_client(self) -> Any:
        # If a client was injected (tests), use it
        if self._client is not None:
            return self._client

        # Lazy imports: only the chosen provider's SDK is needed
        if self.provider == "anthropic":
            key = self._require_key()
            from anthropic import Anthropic  # lazy import

            self._client = Anthropic(api_key=key, timeout=self.timeout_s)
            return self._client

        try:
            from openai import OpenAI  # lazy import; used for openai, gemini and openai_compatible
        except ImportError as e:
            raise RuntimeError("The `openai` package is needed for this provider: pip install -r requirements.txt") from e

        if self.provider == "openai":
            self._client = OpenAI(api_key=self._require_key(), timeout=self.timeout_s)
        elif self.provider == "gemini":
            self._client = OpenAI(api_key=self._require_key(), base_url=GEMINI_BASE_URL, timeout=self.timeout_s)
        else:
            base_url = (os.getenv("LLM_BASE_URL") or "").strip()
            if not base_url:
                raise RuntimeError(
                    "LLM_BASE_URL is not set. With LLM_PROVIDER=openai_compatible, set it to your service's "
                    "OpenAI-compatible URL, e.g. http://localhost:11434/v1 for Ollama.")
            # Local servers such as Ollama ignore the key, but the SDK requires a non-empty string
            self._client = OpenAI(api_key=self._require_key() or "not-needed", base_url=base_url, timeout=self.timeout_s)
        return self._client


    def _send(self, messages: list[dict], system: str | None, max_tokens: int, tools: list[dict] | None) -> Any:
        """Make the provider call and return a response in Anthropic Messages shape."""
        client = self._get_client()

        if self.provider == "anthropic":
            kwargs: dict[str, Any] = {"model": self.model, "max_tokens": max_tokens, "messages": messages}
            if system:
                kwargs["system"] = system
            if tools:
                kwargs["tools"] = tools
            return client.messages.create(**kwargs)

        kwargs = {
            "model": self.model,
            "messages": to_openai_messages(messages, system, self._tool_call_extras),
        }
        # OpenAI's current models take max_completion_tokens; most compatible services still use max_tokens
        kwargs["max_completion_tokens" if self.provider == "openai" else "max_tokens"] = max_tokens
        if tools:
            kwargs["tools"] = to_openai_tools(tools)
        resp = client.chat.completions.create(**kwargs)
        normalized, extras = from_openai_response(resp)
        self._tool_call_extras.update(extras)
        return normalized


    def complete(
        self,
        # Chat history in Anthropic Messages format (translated for other providers)
        messages: list[dict],

        # Optional system prompt, such as "You are a precise data extraction engine."
        system: str | None = None,

        # Maximum number of output tokens the model may generate
        max_tokens: int = 1024,

        # Optional tool definitions (Anthropic format: name, description, input_schema)
        tools: list[dict] | None = None,

        # Optional label written into the audit log, such as "extract"
        tag: str = "",
    ) -> LLMResult:
        # Time only the provider call: the single choke point for all model calls
        start = time.perf_counter()
        resp = self._send(messages, system, max_tokens, tools)
        latency = time.perf_counter() - start

        # Join every text block; tool_use blocks carry no text
        text = "".join(getattr(b, "text", "") for b in resp.content if getattr(b, "type", "") == "text")

        # Read token usage safely; use 0 if missing
        in_tok = getattr(resp.usage, "input_tokens", 0) or 0
        out_tok = getattr(resp.usage, "output_tokens", 0) or 0

        # Cost = tokens x price per million tokens
        cost = (in_tok * self.price_in + out_tok * self.price_out) / 1_000_000

        # Add this call's usage to the instance-wide running totals
        self.total_cost_usd += cost
        self.total_input_tokens += in_tok
        self.total_output_tokens += out_tok

        result = LLMResult(text=text, input_tokens=in_tok, output_tokens=out_tok, latency_s=latency, cost_usd=cost, raw=resp)

        # Write one audit-log record for this call, if logging is enabled
        self._log(tag, result)
        return result


    def _log(self, tag: str, r: LLMResult) -> None:
        # If no log path was configured, silently skip logging
        if not self.log_path:
            return

        # One flat JSON-serializable record per API call
        row = {
            "ts": time.strftime("%Y-%m-%dT%H:%M:%S"),
            "tag": tag,
            "provider": self.provider,
            "model": self.model,
            "input_tokens": r.input_tokens,
            "output_tokens": r.output_tokens,
            "latency_s": round(r.latency_s, 3),
            "cost_usd": round(r.cost_usd, 6),
        }

        # Append as JSONL: one valid JSON object per line
        with self.log_path.open("a", encoding="utf-8") as f:
            f.write(json.dumps(row) + "\n")
