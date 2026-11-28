"""Model providers for the translator. All of them take the same ``LLMRequest``:

* ``system``: blocks of fixed text; a block with ``cache=True`` ends a prompt-cache breakpoint (the big
  rules + script + bible prefix is identical for every call of a run, so it is paid for once).
* ``user``: the per-call part (the scenes to translate, recent translations, memory).

Providers: ``AnthropicProvider`` (API key, Messages API over plain HTTPS, 1 h prompt caching),
``ClaudeCodeProvider`` (the ``claude`` command on this computer with the user's own login), and
``OpenAICompatProvider`` (any ``/v1/chat/completions`` endpoint). Keys are never logged or put into error
messages; they live in their own 0600 file (``save_api_key``).
"""
from __future__ import annotations

import json
import os
import shutil
import stat
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Optional, Protocol

from .. import paths
from ..errors import Cancelled, RPGPocketError
from ..jobs import CancelToken, check

DEFAULT_MODEL = "claude-opus-5-5"
ANTHROPIC_URL = "https://api.anthropic.com/v1/messages"
ANTHROPIC_VERSION = "2023-06-01"
FALLBACK_BETA = "server-side-fallback-2026-07-01"

# USD per million tokens for the default model (Opus 5.5): input, output, cache read, 1 h cache write.
PRICES = {"input": 4.00, "output": 20.00, "cache_read": 0.20, "cache_write": 8.00}


class ProviderError(RPGPocketError):
    """Plain-language failure of a model call. ``retryable`` = worth trying again later (rate limit, outage)."""

    def __init__(self, msg: str, retryable: bool = False, refusal: bool = False) -> None:
        super().__init__(msg)
        self.retryable = retryable
        self.refusal = refusal


@dataclass
class Usage:
    input_tokens: int = 0
    output_tokens: int = 0
    cache_read_tokens: int = 0
    cache_write_tokens: int = 0
    calls: int = 0
    reported_cost_usd: float = 0.0   # when the provider reports it (Claude Code)

    def add(self, other: "Usage") -> None:
        for k in ("input_tokens", "output_tokens", "cache_read_tokens", "cache_write_tokens", "calls",
                  "reported_cost_usd"):
            setattr(self, k, getattr(self, k) + getattr(other, k))

    def cost_usd(self, prices: dict = PRICES) -> float:
        if self.reported_cost_usd:
            return self.reported_cost_usd
        return (self.input_tokens * prices["input"] + self.output_tokens * prices["output"]
                + self.cache_read_tokens * prices["cache_read"]
                + self.cache_write_tokens * prices["cache_write"]) / 1e6

    def to_dict(self) -> dict:
        return dict(self.__dict__)

    @classmethod
    def from_dict(cls, d: dict) -> "Usage":
        u = cls()
        for k, v in (d or {}).items():
            if hasattr(u, k):
                setattr(u, k, v)
        return u


@dataclass
class SystemBlock:
    text: str
    cache: bool = False


@dataclass
class LLMRequest:
    system: list[SystemBlock]
    user: str
    schema: Optional[dict] = None   # JSON schema of the answer (the answer is always a JSON object)
    max_tokens: int = 32000
    purpose: str = ""


@dataclass
class LLMResponse:
    text: str
    usage: Usage
    data: Optional[dict] = None     # parsed JSON answer


class Provider(Protocol):
    name: str
    model: str

    def complete(self, req: LLMRequest, cancel: Optional[CancelToken] = None) -> LLMResponse: ...


def parse_json_answer(text: str) -> dict:
    """The JSON object in a reply (tolerates ```json fences and text around it)."""
    t = text.strip()
    if t.startswith("```"):
        t = t.split("\n", 1)[1] if "\n" in t else ""
        t = t.rsplit("```", 1)[0]
    try:
        v = json.loads(t)
        if isinstance(v, dict):
            return v
    except ValueError:
        pass
    start = t.find("{")
    while start != -1:
        depth, instr, esc = 0, False, False
        for i in range(start, len(t)):
            c = t[i]
            if instr:
                if esc:
                    esc = False
                elif c == "\\":
                    esc = True
                elif c == '"':
                    instr = False
            elif c == '"':
                instr = True
            elif c == "{":
                depth += 1
            elif c == "}":
                depth -= 1
                if depth == 0:
                    try:
                        v = json.loads(t[start:i + 1])
                        if isinstance(v, dict):
                            return v
                    except ValueError:
                        break
                    break
        start = t.find("{", start + 1)
    raise ProviderError("The translator's answer wasn't readable (no JSON in it).", retryable=True)


# ------------------------------------------------------------------------------------------ HTTP
HttpPost = Callable[[str, dict, bytes, float], tuple[int, bytes]]


def urllib_post(url: str, headers: dict, body: bytes, timeout: float) -> tuple[int, bytes]:
    req = urllib.request.Request(url, data=body, headers=headers, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.status, r.read()
    except urllib.error.HTTPError as e:
        return e.code, e.read()
    except (urllib.error.URLError, TimeoutError, OSError) as e:
        raise ProviderError("Couldn't reach the translation service. Check the internet connection.",
                            retryable=True) from e


def _http_error(status: int, body: bytes, service: str) -> ProviderError:
    try:
        msg = json.loads(body).get("error", {}).get("message", "")
    except (ValueError, AttributeError):
        msg = ""
    msg = msg[:200]
    if status in (401, 403):
        return ProviderError(f"{service} didn't accept the API key. Check it in the translation settings.")
    if status == 429:
        return ProviderError(f"{service} is busy or the usage limit was reached. Try again later.", retryable=True)
    if status >= 500 or status == 529:
        return ProviderError(f"{service} is having trouble right now. Try again later.", retryable=True)
    if status == 404:
        return ProviderError(f"{service} doesn't know that model or address. Check the translation settings.")
    return ProviderError(f"{service} refused the request ({status}). {msg}".strip())


def _with_retries(fn, cancel: Optional[CancelToken], attempts: int = 4, sleep=time.sleep):
    delay = 5.0
    for a in range(attempts):
        check(cancel)
        try:
            return fn()
        except ProviderError as e:
            if not e.retryable or a == attempts - 1:
                raise
        for _ in range(int(delay * 10)):
            check(cancel)
            sleep(0.1)
        delay *= 2


# ------------------------------------------------------------------------------------------ Anthropic
class AnthropicProvider:
    """Claude via the Messages API with the user's API key. Fixed prefix cached for 1 hour."""

    name = "anthropic"

    def __init__(self, api_key: str, model: str = DEFAULT_MODEL, effort: str = "high", fallbacks: bool = True,
                 http: HttpPost = urllib_post, url: str = ANTHROPIC_URL, timeout: float = 900.0,
                 sleep=time.sleep) -> None:
        self._key = api_key
        self.model = model
        self.effort = effort
        self.fallbacks = fallbacks
        self.http = http
        self.url = url
        self.timeout = timeout
        self.sleep = sleep

    def __repr__(self) -> str:
        return f"AnthropicProvider(model={self.model!r})"

    def build_body(self, req: LLMRequest, fallbacks: Optional[bool] = None) -> dict:
        system = []
        for b in req.system:
            block = {"type": "text", "text": b.text}
            if b.cache:
                block["cache_control"] = {"type": "ephemeral", "ttl": "1h"}
            system.append(block)
        body = {
            "model": self.model,
            "max_tokens": req.max_tokens,
            "system": system,
            "messages": [{"role": "user", "content": req.user}],
            "output_config": {"effort": self.effort},
        }
        if req.schema:
            body["output_config"]["format"] = {"type": "json_schema", "schema": req.schema}
        if self.fallbacks if fallbacks is None else fallbacks:
            body["fallbacks"] = "default"
        return body

    def headers(self, fallbacks: bool) -> dict:
        h = {"content-type": "application/json", "x-api-key": self._key, "anthropic-version": ANTHROPIC_VERSION}
        if fallbacks:
            h["anthropic-beta"] = FALLBACK_BETA
        return h

    def complete(self, req: LLMRequest, cancel: Optional[CancelToken] = None) -> LLMResponse:
        state = {"fallbacks": self.fallbacks}

        def once() -> LLMResponse:
            body = json.dumps(self.build_body(req, state["fallbacks"])).encode()
            status, raw = self.http(self.url, self.headers(state["fallbacks"]), body, self.timeout)
            if status == 400 and state["fallbacks"] and b"fallback" in raw:
                state["fallbacks"] = False   # account/region without server-side fallbacks: plain request
                body = json.dumps(self.build_body(req, False)).encode()
                status, raw = self.http(self.url, self.headers(False), body, self.timeout)
            if status != 200:
                raise _http_error(status, raw, "Anthropic")
            return self.parse_response(raw)

        return _with_retries(once, cancel, sleep=self.sleep)

    @staticmethod
    def parse_response(raw: bytes) -> LLMResponse:
        try:
            msg = json.loads(raw)
        except ValueError as e:
            raise ProviderError("Anthropic sent an unreadable answer.", retryable=True) from e
        u = msg.get("usage") or {}
        usage = Usage(u.get("input_tokens", 0) or 0, u.get("output_tokens", 0) or 0,
                      u.get("cache_read_input_tokens", 0) or 0, u.get("cache_creation_input_tokens", 0) or 0, 1)
        if msg.get("stop_reason") == "refusal":
            raise ProviderError("The model declined to translate this part.", refusal=True)
        text = "".join(b.get("text", "") for b in msg.get("content", []) if b.get("type") == "text")
        if msg.get("stop_reason") == "max_tokens":
            raise ProviderError("The answer was cut off (too long).", retryable=False)
        return LLMResponse(text, usage, parse_json_answer(text))


# ------------------------------------------------------------------------------------------ Claude Code
def find_claude() -> Optional[str]:
    """The ``claude`` command, if installed (PATH, then the usual install places)."""
    p = shutil.which("claude")
    if p:
        return p
    home = Path.home()
    for c in (home / ".local/bin/claude", home / ".claude/local/claude", home / ".npm-global/bin/claude",
              home / "AppData/Roaming/npm/claude.cmd"):
        if c.exists():
            return str(c)
    return None


Runner = Callable[[list, str, dict, str, Optional[CancelToken]], tuple[int, str, str]]


def subprocess_runner(argv: list, stdin: str, env: dict, cwd: str, cancel: Optional[CancelToken],
                      timeout: Optional[float] = None) -> tuple[int, str, str]:
    """Run one command; ``cancel`` or ``timeout`` (seconds) kill it (Cancelled / retryable ProviderError)."""
    flags = subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0
    proc = subprocess.Popen(argv, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                            env=env, cwd=cwd, text=True, encoding="utf-8", creationflags=flags)
    try:
        import threading
        out: dict = {}
        t = threading.Thread(target=lambda: out.update(zip(("o", "e"), proc.communicate(stdin))), daemon=True)
        t.start()
        start = time.monotonic()
        while t.is_alive():
            t.join(0.25)
            if cancel is not None and cancel.cancelled:
                proc.kill()
                t.join(5)
                raise Cancelled()
            if timeout and t.is_alive() and time.monotonic() - start > timeout:
                proc.kill()
                t.join(5)
                raise ProviderError("Claude Code took too long to answer.", retryable=True)
        return proc.returncode, out.get("o", ""), out.get("e", "")
    finally:
        if proc.poll() is None:
            proc.kill()


# Flags that keep everything per-machine and per-call out of the prompt in front of (or right after) our system
# prompt. Measured with claude 2.1.296: without them the user's MCP servers / claude.ai connectors (they load
# asynchronously, so the tool list differs from call to call), plugins, skills and SessionStart-hook output
# change the cached prefix, so EVERY call re-wrote the whole ~40k-token rules+script+bible prefix (1 h cache
# write, 2x input price) instead of reading it (0.1x). With them call 2+ reads the whole prefix and writes only
# ~0.5k tokens + our per-call text.
CLAUDE_ISOLATION_FLAGS = ["--setting-sources", "", "--strict-mcp-config", "--mcp-config", '{"mcpServers":{}}',
                          "--disable-slash-commands"]
# Calibrated per `claude -p` call (2.1.296): Claude Code's own fixed preamble (read from cache) and the small
# per-call part it writes besides our user message (date/cwd/env notes).
CLAUDE_BASE_TOKENS = 3000
CLAUDE_TAIL_TOKENS = 600


class ClaudeCodeProvider:
    """``claude -p`` with the user's own Claude login (no API key). The prefix goes in as the system prompt."""

    name = "claude-code"

    def __init__(self, model: str = "opus", executable: Optional[str] = None, effort: Optional[str] = None,
                 runner: Optional[Runner] = None, timeout: float = 1800.0, sleep=time.sleep) -> None:
        self.model = model
        self.executable = executable or find_claude()
        self.effort = effort
        self.timeout = timeout
        self.runner = runner or (lambda *a: subprocess_runner(*a, timeout=self.timeout))
        self.sleep = sleep
        self.isolate = True    # cleared once if this Claude Code is too old for CLAUDE_ISOLATION_FLAGS

    def __repr__(self) -> str:
        return f"ClaudeCodeProvider(model={self.model!r})"

    @property
    def available(self) -> bool:
        return bool(self.executable)

    def argv(self, system_file: str) -> list:
        a = [self.executable or "claude", "-p", "--model", self.model, "--output-format", "json",
             "--system-prompt-file", system_file, "--tools", "", "--no-session-persistence"]
        if self.isolate:
            a += CLAUDE_ISOLATION_FLAGS
        if self.effort:
            a += ["--effort", self.effort]
        return a

    @staticmethod
    def env() -> dict:
        e = dict(os.environ)
        for k in ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "CLAUDECODE"):
            e.pop(k, None)   # use the user's own login, never a key that happens to be in the environment
        return e

    def complete(self, req: LLMRequest, cancel: Optional[CancelToken] = None) -> LLMResponse:
        if not self.executable:
            raise ProviderError("Claude Code isn't installed on this computer.")
        system = "\n\n".join(b.text for b in req.system)
        user = req.user
        if req.schema:
            user += "\n\nAnswer with only a JSON object matching this schema:\n" + json.dumps(req.schema)

        def once() -> LLMResponse:
            with tempfile.TemporaryDirectory(prefix="rpgp-claude-") as td:
                sf = Path(td) / "system.txt"
                sf.write_text(system, encoding="utf-8")
                code, out, err = self.runner(self.argv(str(sf)), user, self.env(), td, cancel)
                if code != 0 and self.isolate and "unknown option" in (err + out).lower():
                    self.isolate = False   # older Claude Code: run without the extra flags (costs more)
                    code, out, err = self.runner(self.argv(str(sf)), user, self.env(), td, cancel)
            return self.parse_output(code, out, err)

        return _with_retries(once, cancel, sleep=self.sleep)

    @staticmethod
    def parse_output(code: int, out: str, err: str) -> LLMResponse:
        try:
            msg = json.loads(out)
        except ValueError:
            low = (out + err).lower()
            if "login" in low or "auth" in low:
                raise ProviderError("Claude Code isn't signed in. Open a terminal, run `claude` once and sign in.")
            raise ProviderError("Claude Code didn't answer properly.", retryable=code != 0)
        if isinstance(msg, list):   # some versions print the whole event list
            msg = next((m for m in reversed(msg) if isinstance(m, dict) and m.get("type") == "result"), {})
        u = msg.get("usage") or {}
        usage = Usage(u.get("input_tokens", 0) or 0, u.get("output_tokens", 0) or 0,
                      u.get("cache_read_input_tokens", 0) or 0, u.get("cache_creation_input_tokens", 0) or 0, 1,
                      float(msg.get("total_cost_usd") or 0.0))
        if msg.get("is_error"):
            text = str(msg.get("result", ""))
            low = text.lower()
            if "limit" in low:
                raise ProviderError("Your Claude usage limit was reached. Try again after it resets.")
            if "login" in low or "auth" in low or "api key" in low:
                raise ProviderError("Claude Code isn't signed in. Open a terminal, run `claude` once and sign in.")
            raise ProviderError("Claude Code reported an error: " + text[:200], retryable=True)
        text = str(msg.get("result", ""))
        data = msg.get("structured_output") if isinstance(msg.get("structured_output"), dict) else None
        return LLMResponse(text, usage, data or parse_json_answer(text))


# ------------------------------------------------------------------------------------------ OpenAI-compatible
class OpenAICompatProvider:
    """Any OpenAI-compatible chat endpoint (base URL, optional key, model name)."""

    name = "openai-compatible"

    def __init__(self, base_url: str, model: str, api_key: str = "", http: HttpPost = urllib_post,
                 timeout: float = 900.0, json_mode: bool = True) -> None:
        self.base_url = base_url.rstrip("/")
        self.model = model
        self._key = api_key
        self.http = http
        self.timeout = timeout
        self.json_mode = json_mode

    def __repr__(self) -> str:
        return f"OpenAICompatProvider(base_url={self.base_url!r}, model={self.model!r})"

    @property
    def url(self) -> str:
        b = self.base_url
        if b.endswith("/chat/completions"):
            return b
        return b + ("/chat/completions" if b.endswith("/v1") else "/v1/chat/completions")

    def build_body(self, req: LLMRequest) -> dict:
        user = req.user
        if req.schema:
            user += "\n\nAnswer with only a JSON object matching this schema:\n" + json.dumps(req.schema)
        body = {"model": self.model, "max_tokens": req.max_tokens,
                "messages": [{"role": "system", "content": "\n\n".join(b.text for b in req.system)},
                             {"role": "user", "content": user}]}
        if self.json_mode:
            body["response_format"] = {"type": "json_object"}
        return body

    def headers(self) -> dict:
        h = {"content-type": "application/json"}
        if self._key:
            h["authorization"] = f"Bearer {self._key}"
        return h

    def complete(self, req: LLMRequest, cancel: Optional[CancelToken] = None) -> LLMResponse:
        def once() -> LLMResponse:
            body = self.build_body(req)
            status, raw = self.http(self.url, self.headers(), json.dumps(body).encode(), self.timeout)
            if status == 400 and self.json_mode and b"response_format" in raw:
                self.json_mode = False
                body = self.build_body(req)
                status, raw = self.http(self.url, self.headers(), json.dumps(body).encode(), self.timeout)
            if status != 200:
                raise _http_error(status, raw, "The translation service")
            try:
                msg = json.loads(raw)
                text = msg["choices"][0]["message"]["content"] or ""
            except (ValueError, KeyError, IndexError, TypeError) as e:
                raise ProviderError("The translation service sent an unreadable answer.", retryable=True) from e
            u = msg.get("usage") or {}
            cached = ((u.get("prompt_tokens_details") or {}).get("cached_tokens") or 0)
            usage = Usage(max((u.get("prompt_tokens") or 0) - cached, 0), u.get("completion_tokens") or 0, cached, 0, 1)
            return LLMResponse(text, usage, parse_json_answer(text))

        return _with_retries(once, cancel)


# ------------------------------------------------------------------------------------------ settings + keys
def keys_file() -> Path:
    return paths.app_data_dir() / "translate-keys.json"


def _read_keys() -> dict:
    try:
        return json.loads(keys_file().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def _write_keys(data: dict) -> None:
    f = keys_file()
    f.parent.mkdir(parents=True, exist_ok=True)
    tmp = f.with_suffix(".tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        json.dump(data, fh)
    if sys.platform != "win32":
        os.chmod(tmp, stat.S_IRUSR | stat.S_IWUSR)
    os.replace(tmp, f)


def save_api_key(kind: str, key: str) -> None:
    """kind: "anthropic" | "openai-compatible". Stored 0600 in the app data dir, never in settings.json."""
    data = _read_keys()
    data[kind] = key.strip()
    _write_keys(data)


def load_api_key(kind: str) -> str:
    return _read_keys().get(kind, "")


def delete_api_key(kind: str) -> None:
    data = _read_keys()
    if data.pop(kind, None) is not None:
        _write_keys(data)


@dataclass
class ProviderConfig:
    """What the settings dialog stores (``Settings.extra["translate"]``); keys are kept separately."""
    kind: str = "claude-code"           # "anthropic" | "claude-code" | "openai-compatible"
    model: str = ""                     # "" = default for the kind
    base_url: str = ""                  # openai-compatible only
    effort: str = "high"

    @classmethod
    def from_settings(cls, settings) -> "ProviderConfig":
        d = (getattr(settings, "extra", None) or {}).get("translate") or {}
        c = cls()
        for k, v in d.items():
            if hasattr(c, k) and isinstance(v, str):
                setattr(c, k, v)
        return c

    def store(self, settings) -> None:
        settings.extra = dict(settings.extra or {})
        settings.extra["translate"] = dict(self.__dict__)


def make_provider(cfg: ProviderConfig) -> Provider:
    if cfg.kind == "anthropic":
        key = load_api_key("anthropic")
        if not key:
            raise ProviderError("Add your Anthropic API key in the translation settings first.")
        return AnthropicProvider(key, cfg.model or DEFAULT_MODEL, effort=cfg.effort or "high")
    if cfg.kind == "openai-compatible":
        if not cfg.base_url or not cfg.model:
            raise ProviderError("Enter the service address and model name in the translation settings first.")
        return OpenAICompatProvider(cfg.base_url, cfg.model, load_api_key("openai-compatible"))
    p = ClaudeCodeProvider(cfg.model or "opus", effort=cfg.effort or None)
    if not p.available:
        raise ProviderError("Claude Code isn't installed on this computer.")
    return p
