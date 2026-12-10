"""Rate-limit-safe router over free LLM providers.

FORKPROOF never needs a model: the gates decide. But when keys are present,
this router lets weak and free models drive the verify-and-repair loop
without hitting QPM or TPM limits. Every provider gets a thread-safe token
bucket for requests per minute and (where it matters) tokens per minute,
plus an optional daily budget. On 429, 503, or a timeout, the model is put
on a short cooldown and the caller fails over to another provider.

Keys come from the environment only, never from code:
  GROQ_API_KEY, NVIDIA_API_KEY, GEMINI_API_KEY,
  CLOUDFLARE_API_TOKEN + CLOUDFLARE_ACCOUNT_ID
"""
from __future__ import annotations

import json
import os
import re
import threading
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from typing import Dict, List, Optional, Tuple

UA = "forkproof/0.1 (+https://github.com/forkproof)"


@dataclass
class Limits:
    rpm: float = 20.0           # requests per minute
    tpm: Optional[float] = None  # tokens per minute (counted when known)
    concurrency: int = 2
    daily_requests: Optional[int] = None
    daily_units: Optional[float] = None  # e.g. Cloudflare neurons per day


class TokenBucket:
    """Classic token bucket. One unit is one request, or one token for TPM."""

    def __init__(self, rate_per_min: float, burst: Optional[float] = None):
        self.rate = rate_per_min / 60.0
        self.capacity = burst if burst is not None else max(1.0, rate_per_min)
        self.tokens = self.capacity
        self.updated = time.monotonic()
        self.lock = threading.Lock()

    def take(self, n: float, max_wait: float = 45.0) -> bool:
        deadline = time.monotonic() + max_wait
        while True:
            with self.lock:
                now = time.monotonic()
                self.tokens = min(self.capacity, self.tokens + (now - self.updated) * self.rate)
                self.updated = now
                if self.tokens >= n:
                    self.tokens -= n
                    return True
                need = (n - self.tokens) / self.rate if self.rate > 0 else max_wait
            if time.monotonic() + min(need, 0.25) > deadline:
                return False
            time.sleep(min(need, 0.25))


@dataclass
class Provider:
    name: str
    base_url: str
    key: str
    limits: Limits
    extra_headers: Dict[str, str] = field(default_factory=dict)
    req_bucket: TokenBucket = field(init=False)
    tok_bucket: Optional[TokenBucket] = field(init=False)
    sem: threading.Semaphore = field(init=False)
    used_requests: int = 0
    used_units: float = 0.0
    cooldown_until: float = 0.0
    lock: threading.Lock = field(default_factory=threading.Lock, init=False)

    def __post_init__(self):
        self.req_bucket = TokenBucket(self.limits.rpm)
        self.tok_bucket = TokenBucket(self.limits.tpm) if self.limits.tpm else None
        self.sem = threading.Semaphore(self.limits.concurrency)

    def available(self) -> bool:
        with self.lock:
            if time.monotonic() < self.cooldown_until:
                return False
            if self.limits.daily_requests and self.used_requests >= self.limits.daily_requests:
                return False
            if self.limits.daily_units and self.used_units >= self.limits.daily_units:
                return False
            return True

    def cool(self, seconds: float) -> None:
        with self.lock:
            self.cooldown_until = max(self.cooldown_until, time.monotonic() + seconds)


class ProviderError(Exception):
    def __init__(self, message: str, retryable: bool, retry_after: float = 0.0):
        super().__init__(message)
        self.retryable = retryable
        self.retry_after = retry_after


def _dur_to_seconds(text: str) -> float:
    total = 0.0
    for num, unit in re.findall(r"([\d.]+)\s*(ms|s|m|h)", text):
        total += float(num) * {"ms": 0.001, "s": 1, "m": 60, "h": 3600}[unit]
    return total or 1.0


def build_providers(select: Optional[List[str]] = None) -> Dict[str, Provider]:
    out: Dict[str, Provider] = {}
    groq = os.environ.get("GROQ_API_KEY")
    if groq:
        # Free-tier ceiling on Groq for these models is 8,000 TPM; serializing
        # requests (concurrency=1) with a 5,000 TPM budget prevents burst 429s.
        out["groq"] = Provider("groq", "https://api.groq.com/openai/v1", groq,
                               Limits(rpm=18, tpm=5000, concurrency=1))
    nvidia = os.environ.get("NVIDIA_API_KEY")
    if nvidia:
        out["nvidia"] = Provider("nvidia", "https://integrate.api.nvidia.com/v1", nvidia,
                                 Limits(rpm=15, concurrency=2))
    gem = os.environ.get("GEMINI_API_KEY")
    if gem:
        out["gemini"] = Provider("gemini", "https://generativelanguage.googleapis.com/v1beta/openai", gem,
                                 Limits(rpm=8, concurrency=1))
    cf_tok, cf_acc = os.environ.get("CLOUDFLARE_API_TOKEN"), os.environ.get("CLOUDFLARE_ACCOUNT_ID")
    if cf_tok and cf_acc:
        out["cloudflare"] = Provider("cloudflare", f"https://api.cloudflare.com/client/v4/accounts/{cf_acc}/ai/v1", cf_tok,
                                     Limits(rpm=40, concurrency=2, daily_units=9000))
    if select:
        out = {k: v for k, v in out.items() if k in select}
    return out


# Models proven to work by the live probe, fast and good enough for SQL repair.
DEFAULT_MODELS: List[Tuple[str, str, str]] = [
    # (provider, model, short label)
    ("groq", "openai/gpt-oss-20b", "gpt-oss-20b"),
    ("groq", "openai/gpt-oss-120b", "gpt-oss-120b"),
    ("groq", "qwen/qwen3.8-27b", "qwen3-27b"),
    ("cloudflare", "@cf/meta/llama-3.3-70b-instruct-fp8-fast", "llama-3.3-70b"),
    ("cloudflare", "@cf/qwen/qwen2.5-coder-32b-instruct", "qwen2.5-coder-32b"),
    ("cloudflare", "@cf/mistralai/mistral-small-3.1-24b-instruct", "mistral-small-24b"),
    ("cloudflare", "@cf/ibm-granite/granite-4.0-h-micro", "granite-4-micro"),
    ("gemini", "gemini-flash-lite-latest", "gemini-flash-lite"),
    ("nvidia", "poolside/laguna-xs-2.1", "laguna-xs"),
    ("nvidia", "nvidia/nemotron-3-ultra-550b-a55b", "nemotron-ultra-550b"),
]


def est_tokens(messages: List[Dict[str, str]], max_tokens: int) -> int:
    chars = sum(len(m.get("content", "")) for m in messages)
    return int(chars / 3.5) + max_tokens


class Router:
    """Holds every configured provider and runs rate-limited chat calls."""

    def __init__(self, providers: Optional[Dict[str, Provider]] = None):
        self.providers = providers if providers is not None else build_providers()

    def has(self, provider: str) -> bool:
        return provider in self.providers and self.providers[provider].available()

    def available_models(self, models: Optional[List[Tuple[str, str, str]]] = None) -> List[Tuple[str, str, str]]:
        models = models or DEFAULT_MODELS
        return [m for m in models if m[0] in self.providers]

    def chat(self, provider: str, model: str, messages: List[Dict[str, str]], temperature: float = 0.0,
             max_tokens: int = 500, max_wait: float = 60.0, extra_body: Optional[Dict[str, object]] = None) -> Dict[str, object]:
        p = self.providers.get(provider)
        if p is None:
            raise ProviderError(f"provider {provider} not configured", retryable=False)
        if not p.available():
            raise ProviderError(f"{provider} on cooldown or over daily budget", retryable=True, retry_after=2.0)
        want = est_tokens(messages, max_tokens)
        if not p.req_bucket.take(1, max_wait):
            raise ProviderError(f"{provider} request budget not free within {max_wait:.0f}s", retryable=True, retry_after=5.0)
        if p.tok_bucket and not p.tok_bucket.take(min(want, p.limits.tpm or want), max_wait):
            raise ProviderError(f"{provider} token budget not free within {max_wait:.0f}s", retryable=True, retry_after=5.0)
        payload = {"model": model, "messages": messages, "temperature": temperature, "max_tokens": max_tokens}
        if "gpt-oss" in model:
            # Reasoning models: keep reasoning short so the answer fits the budget.
            payload["reasoning_effort"] = "low"
        if extra_body:
            payload.update(extra_body)
        body = json.dumps(payload).encode()
        headers = {"Authorization": "Bearer " + p.key, "User-Agent": UA, "Content-Type": "application/json", **p.extra_headers}
        req = urllib.request.Request(p.base_url + "/chat/completions", data=body, headers=headers, method="POST")
        started = time.perf_counter()
        with p.sem:
            try:
                with urllib.request.urlopen(req, timeout=max_wait) as resp:
                    data = json.loads(resp.read())
                    rh = {k.lower(): v for k, v in resp.headers.items()}
            except urllib.error.HTTPError as e:
                detail = e.read().decode("utf-8", "replace")[:300]
                ra = e.headers.get("Retry-After") if e.headers else None
                retry_after = float(ra) if ra and ra.isdigit() else (8.0 if e.code in (429, 503) else 0.0)
                if e.code in (429, 503):
                    if "daily free allocation" in detail.lower():
                        with p.lock:
                            p.used_units = p.limits.daily_units or 1e9
                        raise ProviderError(f"HTTP {e.code}: {detail}", retryable=False)
                    p.cool(max(retry_after, 8.0))
                raise ProviderError(f"HTTP {e.code}: {detail}", retryable=e.code in (429, 500, 502, 503, 504), retry_after=retry_after)
            except (urllib.error.URLError, TimeoutError, OSError) as e:
                p.cool(5.0)
                raise ProviderError(f"network: {e}", retryable=True, retry_after=5.0)
        usage = data.get("usage") or {}
        with p.lock:
            p.used_requests += 1
            neurons = rh.get("cf-ai-neurons")
            if neurons:
                try:
                    p.used_units += float(neurons)
                except ValueError:
                    pass
            # Self-correct Groq's TPM bucket from the headers it returns.
            rem = rh.get("x-ratelimit-remaining-tokens")
            if rem and p.tok_bucket:
                try:
                    p.tok_bucket.tokens = min(p.tok_bucket.capacity, float(rem.rstrip("s") or 0))
                except ValueError:
                    pass
        text = ""
        if data.get("choices"):
            msg = data["choices"][0].get("message", {}) or {}
            text = msg.get("content") or ""
            if not text:
                # Some reasoning models leave content empty and put the answer
                # in a reasoning field; take it so a ```sql block can be found.
                text = msg.get("reasoning") or msg.get("reasoning_content") or ""
        return {"text": text, "usage": usage, "latency_ms": (time.perf_counter() - started) * 1000,
                "provider": provider, "model": model, "neurons": rh.get("cf-ai-neurons")}

    def chat_with_retry(self, provider: str, model: str, messages: List[Dict[str, str]], attempts: int = 3,
                        **kw) -> Dict[str, object]:
        last = None
        for i in range(attempts):
            try:
                return self.chat(provider, model, messages, **kw)
            except ProviderError as e:
                last = e
                if not e.retryable:
                    raise
                time.sleep(min(e.retry_after or (1.5 ** i), 10.0))
        raise last if last else ProviderError("exhausted retries", retryable=False)

    def budget_report(self) -> List[Dict[str, object]]:
        rows = []
        for name, p in self.providers.items():
            rows.append({"provider": name, "requests_used": p.used_requests,
                         "units_used": round(p.used_units, 1) if p.used_units else None,
                         "daily_units": p.limits.daily_units, "rpm": p.limits.rpm, "tpm": p.limits.tpm,
                         "cooling": max(0.0, round(p.cooldown_until - time.monotonic(), 1))})
        return rows
