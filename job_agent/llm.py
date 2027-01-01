"""Model clients: Claude through your Claude Code login, or through an Anthropic API key.

Both give the app the same two calls: `json` (an answer matching a JSON Schema, for
pipeline steps) and `complete` (one agent turn with tools, for harness.AgentRun, in the
OpenAI-style message format the harness keeps).

- ClaudeCode runs the Claude Code CLI in headless mode (`claude -p`), signed in as you,
  so it uses your Claude plan (Pro or Max) with no API key. Each request is a fresh,
  unsaved session with Claude Code's own tools turned off.
- AnthropicAPI uses the Anthropic SDK with an API key (ANTHROPIC_API_KEY) or an
  `ant auth login` profile, billed per token, with the spending cap enforced here.

Each task gets a model and effort that fit it (TASKS): Haiku for bulk title ranking,
Sonnet for reading and extraction, Opus for what employers see and what decides whether
you apply. CLAUDE_MODEL forces one model everywhere; CLAUDE_MODEL_LIGHT, _STANDARD and
_BEST swap a tier.
"""

import json
import os
import re
import shutil
import signal
import subprocess
import threading
import time
import uuid
from contextlib import contextmanager

from . import trace

DEFAULT_API_MODEL = "claude-opus-5-5"
# Full IDs: Claude Code's short names (haiku, sonnet) still point at older models.
TIERS = {"light": "claude-haiku-5-5", "standard": "claude-sonnet-5-5", "best": "claude-opus-5-5"}
# Task (the JSON schema name, or the agent) -> (tier, effort).
TASKS = {
    "match_scores": ("light", "low"),          # ~60 job titles per call; the fit check reads postings later
    "posting_facts": ("light", "low"),         # a pasted link's title, company and place
    "resume_markdown": ("standard", "low"),    # a PDF's text to Markdown, wording kept
    "resume_merge": ("standard", "medium"),    # which lines of several resume versions say the same thing
    "resume_facts": ("standard", "low"),       # contact, education, work authorization: used in every form
    "research": ("standard", "medium"),        # agent: reads company pages, keeps quoted facts
    "assistant": ("standard", "medium"),       # the chat (pick per chat); the writing is done by Opus steps
    "fit": ("best", "medium"),                 # decides whether you apply at all
    "tailored_resume": ("best", "medium"),     # what recruiters read; must not invent (high wrote the same page, slower)
    "cover_letter": ("best", "high"),
    "form_answers": ("best", "high"),          # answers and essays sent to employers: careful with repeated blocks
    "explore": ("best", "high"),               # agent: fills unfamiliar forms on live sites
    "discover": ("standard", "low"),           # web searches on job sites; code reads what's found
    "people": ("standard", "medium"),          # agent: finds people to contact; code checks each one
    "web_search": ("standard", "low"),         # one search through Claude's web search, results as given
    "outreach": ("best", "medium"),            # emails and LinkedIn notes to people at the company
    "first_read": ("standard", "medium"),      # a hiring manager's read: a different model from the writer's
    "ats_keywords": ("standard", "low"),       # a posting's search keywords, for `job-agent ats` (prepare gets them with the fit check)
    "prescreen": ("light", "low"),
    "audit": ("standard", "medium"),          # a second model reads every answer before an unattended send
    "triage": ("light", "low"),              # a short dossier and the posting: sets aside clear misses cheaply             # the local model's quick first look, before the full fit check
}
DEFAULT_TASK = ("standard", "medium")
# Per million tokens (input, output), for the spending cap. Cache reads cost a tenth of input.
PRICES = {"claude-fable-5-1": (10, 50), "claude-opus-5-5": (4, 20), "claude-opus-5": (5, 25),
          "claude-sonnet-5-5": (2, 10), "claude-haiku-5-5": (0.1, 0.5)}


# Prompt caching (API key only; Claude Code caches by itself). A cached prefix costs a tenth
# of fresh input to read back, and a quarter more to write once.
CACHE = {"type": "ephemeral"}
# Server-side refusal fallbacks ("default" routing) are offered on these models.
FALLBACK_MODELS = {"claude-fable-5-1", "claude-opus-5-5", "claude-opus-5", "claude-sonnet-5-5"}
TRANSIENT = re.compile(r"overloaded|\b5\d\d\b|timed? ?out|took more than|connection|network|"
                       r"temporar|ECONNRESET|socket|try again", re.I)


def usage_of(usage: dict) -> dict:
    """Tokens in and out of one request; input counts cached reads and writes too."""
    return {"input": sum(usage.get(k) or 0 for k in ("input_tokens", "cache_read_input_tokens",
                                                       "cache_creation_input_tokens")),
            "output": usage.get("output_tokens") or 0}


class SpendCapReached(RuntimeError):
    pass


# Your Claude plan's usage limit (Claude Code says e.g. "Claude AI usage limit reached" or
# "You've hit your limit · resets 3pm"): it ends only when the plan's window resets.
USAGE_LIMIT = re.compile(r"usage limit|hit your (usage |session |weekly )?limit|limit reached|limit will reset|"
                         r"resets? (at |in )?\d|rate[_ ]limit|\b429\b|too many requests", re.I)


class UsageLimit(RuntimeError):
    """Claude can't take more requests for now: the work waits and continues later, it hasn't failed."""


class Model:
    """What every client shares: model choice per task, call counting and the JSON contract."""

    model = ""  # Set: this one model for every task (CLAUDE_MODEL).
    spend_cap_usd = float("inf")

    def __init__(self, model: str = "", tiers: dict | None = None):
        self.model = model
        self.tiers = {**TIERS, **{k: v for k, v in (tiers or {}).items() if v}}
        self.spent_usd = 0.0
        self.calls = 0
        self._counting = threading.Lock()  # Match scoring calls the model from two threads.
        self._local = threading.local()

    @property
    def last_usage(self) -> dict:
        """Tokens and cost of this thread's latest request (match scoring runs on two threads)."""
        return getattr(self._local, "usage", {})

    @last_usage.setter
    def last_usage(self, value: dict) -> None:
        self._local.usage = value

    def choose(self, task: str) -> tuple[str, str]:
        """(model, effort) for a task."""
        tier, effort = TASKS.get(task, DEFAULT_TASK)
        return self.model or self.tiers[tier], effort

    def plan(self) -> dict[str, tuple[str, str]]:
        """Every task's (model, effort), for the dashboard."""
        return {task: self.choose(task) for task in TASKS}

    def count(self, cost_usd: float) -> None:
        with self._counting:
            self.calls += 1
            self.spent_usd += cost_usd

    def check_budget(self) -> None:
        if self.spent_usd >= self.spend_cap_usd:
            raise SpendCapReached(
                f"Spending cap of ${self.spend_cap_usd:.2f} reached (spent ${self.spent_usd:.4f}).")

    local = None        # An Ollama client (client() sets it) for the tasks in local_tasks.
    local_tasks: tuple = ()

    def json(self, system: str, user: str, schema: dict, name: str = "answer") -> dict:
        """A JSON object matching `schema`, asked again once if the reply doesn't fit. Tasks set to
        run locally go to the local model first; if it's down or its reply doesn't fit, to Claude."""
        if self.local is not None and name in self.local_tasks:
            try:
                return self.local.json(system, user, schema, name)
            except Exception as problem:  # noqa: BLE001 - Claude answers instead; the trace says why.
                trace.check("Local model answered", False, f"{str(problem)[:200]}; asked Claude instead.")
                if name == "prescreen":
                    raise  # Only a local pre-check is worth having: without one, the full check runs.
        error = ""
        for attempt in range(2):
            prompt = user if not attempt else (
                f"{user}\n\nYour previous reply was not valid ({error}). Reply with the corrected JSON object.")
            try:
                value = self._json(system, prompt, schema, name)
                check(value, schema)
                return value
            except ValueError as problem:
                error = str(problem)
                trace.check("Reply has the expected shape", False,
                            f"{error}; " + ("asked again." if not attempt else "gave up."))
        raise ValueError(f"Model did not return valid JSON: {error}")

    def _json(self, system: str, user: str, schema: dict, name: str) -> dict:
        raise NotImplementedError

    def complete(self, messages: list[dict], tools: list[dict], task: str = "agent") -> dict:
        raise NotImplementedError

    def web_json(self, system: str, user: str, schema: dict, task: str, domains: list[str],
                 max_searches: int) -> dict:
        """Like json(), but Claude may run web searches first (limited to `domains`, if any)."""
        raise NotImplementedError


# ----- Claude Code (your Claude plan) -------------------------------------------

class ClaudeCode(Model):
    # Agent turns: the reply is a short thought plus the tool calls to make. Sonnet, told only that
    # its own tools were off, tried calling the listed tools directly in 5 of 6 first turns, got
    # "No such tool available" and gave up (people searches finding no one); worded as below, 12 of 12
    # listed them. Opus did either way.
    TURN_PROMPT = """

You work by replying with JSON, never by calling functions: this session has no function calling,
and calling anything directly fails with "No such tool available" (that error never means a tool
below is missing or broken). Reply with a JSON object: "thought" (a sentence or two on what you're
doing, shown to the user) and "tool_calls" (the tools to run now, each a "name" from the list below
and its "arguments" object, in order). The app runs each one you list and sends back its result in
the next message. When the work is done, list the finishing tool.

Tools you can list in tool_calls:
"""

    def __init__(self, model: str = "", tiers: dict | None = None):
        super().__init__(model, tiers)
        self.executable = shutil.which("claude")
        if not self.executable:
            raise RuntimeError("Claude Code isn't installed: see https://code.claude.com/docs/en/setup")
        # A quiet folder, so no project's CLAUDE.md or settings shape the answers.
        from . import config

        self.workdir = config.DATA_DIR / "claude-code"
        self.workdir.mkdir(parents=True, exist_ok=True)

    def run(self, system: str, prompt: str, schema: dict, task: str, tools: tuple[str, ...] = (),
            turn: bool = False) -> dict:
        """One headless request; recorded in the job's trace (trace.py) when one is open."""
        model, effort = self.choose(task)
        for attempt in range(2):
            try:
                with recorded(self, task, model, effort, system, prompt, turn) as done:
                    value = self._run(system, prompt, schema, model, effort, tools)
                    done.update(text=json.dumps(value, ensure_ascii=False))
                return value
            except RuntimeError as error:
                if USAGE_LIMIT.search(str(error)) and not isinstance(error, UsageLimit):
                    raise UsageLimit(str(error)) from None
                # A momentary failure (overloaded, network, timeout) gets one more try; a usage
                # limit or a sign-in problem won't fix itself in seconds, so those go straight back.
                if attempt or not TRANSIENT.search(str(error)):
                    raise
                time.sleep(8)
        raise AssertionError("unreachable")

    def _run(self, system: str, prompt: str, schema: dict, model: str, effort: str, tools: tuple[str, ...]) -> dict:
        allowed = ",".join(tools)  # Claude Code's own tools: none, except web search for discovery.
        command = [self.executable, "-p", "--output-format", "json", "--tools", allowed,
                   *(["--allowedTools", allowed] if tools else []),
                   "--no-session-persistence", "--strict-mcp-config", "--disable-slash-commands",
                   "--system-prompt", system, "--json-schema", json.dumps(schema),
                   "--model", model, "--effort", effort]
        # An API key in the environment would take precedence over your Claude login.
        env = {k: v for k, v in os.environ.items() if k not in ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN")}
        # Its own process group, so a timeout kills Claude Code and anything it started: a child
        # left holding the output pipe would otherwise keep this call waiting forever.
        proc = subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                text=True, cwd=self.workdir, env=env, start_new_session=True)
        try:
            stdout, stderr = proc.communicate(prompt, timeout=600)
        except subprocess.TimeoutExpired:
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            try:
                proc.communicate(timeout=10)
            except subprocess.TimeoutExpired:
                pass
            raise RuntimeError("Claude Code took more than 10 minutes to answer.") from None
        done = subprocess.CompletedProcess(command, proc.returncode, stdout, stderr)
        try:
            reply = json.loads(done.stdout)
        except json.JSONDecodeError:
            detail = (done.stderr or done.stdout).strip()[-400:]
            raise RuntimeError(f"Claude Code failed (exit {done.returncode}): {detail}") from None
        # Your plan pays, so this is a notional cost: shown, never capped.
        self.count(float(reply.get("total_cost_usd") or 0))
        self.last_usage = {**usage_of(reply.get("usage") or {}), "cost_usd": float(reply.get("total_cost_usd") or 0),
                           "plan": True}
        if reply.get("is_error") or reply.get("subtype") != "success":
            message = str(reply.get("result") or reply.get("subtype"))[:400]
            if re.search(r"log ?in|auth|credential", message, re.I):
                message += " (Run `claude` in a terminal and sign in with your Claude account.)"
            raise RuntimeError(f"Claude Code: {message}")
        if "structured_output" not in reply:
            return parse_json(str(reply.get("result") or ""))
        return reply["structured_output"]

    def _json(self, system: str, user: str, schema: dict, name: str) -> dict:
        return self.run(system, user, schema, name)

    def web_json(self, system: str, user: str, schema: dict, task: str, domains: list[str],
                 max_searches: int) -> dict:
        prompt = f"{user}\n\nUse the WebSearch tool, at most {max_searches} times" + (
            f", always with allowed_domains set to {json.dumps(domains)} (site: in the query is ignored)."
            if domains else ".")
        value = self.run(system, prompt, schema, task, tools=("WebSearch",))
        check(value, schema)
        return value

    def complete(self, messages: list[dict], tools: list[dict], task: str = "agent") -> dict:
        names = [t["function"]["name"] for t in tools]
        schema = {"type": "object", "additionalProperties": False, "required": ["thought", "tool_calls"],
                  "properties": {
                      "thought": {"type": "string"},
                      "tool_calls": {"type": "array", "items": {
                          "type": "object", "required": ["name", "arguments"], "additionalProperties": False,
                          "properties": {"name": {"type": "string", "enum": names},
                                         "arguments": {"type": "object"}}}}}}
        system = messages[0]["content"] + self.TURN_PROMPT + "\n".join(
            json.dumps({"name": t["function"]["name"], "description": t["function"]["description"],
                        "arguments": t["function"]["parameters"]}, ensure_ascii=False) for t in tools)
        reply = self.run(system, transcript(messages[1:]), schema, task, turn=True)
        return {"content": reply.get("thought") or None,
                "tool_calls": [{"id": f"call_{uuid.uuid4().hex[:12]}", "type": "function",
                                "function": {"name": c["name"],
                                             "arguments": json.dumps(c.get("arguments") or {})}}
                               for c in reply.get("tool_calls") or []]}


def transcript(messages: list[dict]) -> str:
    """The conversation so far, written out for a fresh headless session."""
    parts = []
    for m in messages:
        if m["role"] == "user":
            parts.append(f"## User\n{m['content']}")
        elif m["role"] == "assistant":
            calls = "\n".join(f"- {c['function']['name']}({c['function']['arguments']})  [{c['id']}]"
                              for c in m.get("tool_calls") or [])
            parts.append(f"## You\n{m.get('content') or ''}\n{calls}".strip())
        elif m["role"] == "tool":
            parts.append(f"## Result of {m.get('name')} [{m['tool_call_id']}]\n{m['content']}")
    parts.append("## Next\nDecide your next tool calls.")
    return "\n\n".join(parts)


# ----- Anthropic API (API key) --------------------------------------------------

class AnthropicAPI(Model):
    # Agent runs keep Claude's thinking blocks and let the API clear old tool results
    # (server-side context editing) rather than edit the history, which would invalidate them.
    prunes_context = True
    AGENT_BETAS = ["context-management-2025-06-27", "thinking-binding-controls-2026-08-01"]
    THINKING = {"type": "adaptive", "block_binding": {"prefix_mismatch_behavior": "drop_block"}}

    def __init__(self, model: str = "", spend_cap_usd: float = 1.0, tiers: dict | None = None):
        super().__init__(model, tiers)
        import anthropic

        self.spend_cap_usd = spend_cap_usd
        self.client = anthropic.Anthropic(max_retries=4)

    def cost(self, usage, model: str) -> float:
        price_in, price_out = PRICES.get(model, PRICES[DEFAULT_API_MODEL])
        fresh = (usage.input_tokens or 0) + (getattr(usage, "cache_creation_input_tokens", 0) or 0) * 1.25
        cached = (getattr(usage, "cache_read_input_tokens", 0) or 0) * 0.1
        searches = getattr(getattr(usage, "server_tool_use", None), "web_search_requests", 0) or 0
        return ((fresh + cached) * price_in + (usage.output_tokens or 0) * price_out) / 1e6 + searches * 0.01

    def finished(self, response, model: str) -> None:
        cost = self.cost(response.usage, model)
        self.count(cost)
        self.last_usage = {**usage_of(response.usage.model_dump()), "cost_usd": cost}
        if response.stop_reason == "refusal":
            raise RuntimeError("Claude declined this request.")
        if response.stop_reason == "max_tokens":
            raise RuntimeError("Claude's answer was cut off at the output limit.")

    def _json(self, system: str, user: str, schema: dict, name: str) -> dict:
        self.check_budget()
        model, effort = self.choose(name)
        with recorded(self, name, model, effort, system, user) as done:
            done.update(text=self._api_json(system, user, schema, model, effort))
        return parse_json(done["text"])

    def _api_json(self, system: str, user: str, schema: dict, model: str, effort: str) -> str:
        response = self.client.beta.messages.create(
            model=model, max_tokens=16000, system=cached(system),
            messages=[{"role": "user", "content": user}],
            output_config={"format": {"type": "json_schema", "schema": schema}, "effort": effort},
            # If a safety check declines, the API retries on a suitable model itself.
            **({"betas": ["server-side-fallback-2026-07-01"], "fallbacks": "default"}
               if model in FALLBACK_MODELS else {}))
        self.finished(response, model)
        return next((b.text for b in response.content if b.type == "text"), "")

    def web_json(self, system: str, user: str, schema: dict, task: str, domains: list[str],
                 max_searches: int) -> dict:
        self.check_budget()
        model, effort = self.choose(task)
        with recorded(self, task, model, effort, system, user) as done:
            done.update(text=self._api_web(system, user, schema, model, effort, domains, max_searches))
        value = parse_json(done["text"])
        check(value, schema)
        return value

    def _api_web(self, system, user, schema, model, effort, domains, max_searches) -> str:
        messages = [{"role": "user", "content": user}]
        for _ in range(4):  # A long run of searches can pause; sending it back continues it.
            response = self.client.messages.create(
                model=model, max_tokens=16000, system=system, messages=messages, cache_control=CACHE,
                output_config={"format": {"type": "json_schema", "schema": schema}, "effort": effort},
                tools=[{"type": "web_search_20260209", "name": "web_search", "max_uses": max_searches,
                        **({"allowed_domains": domains} if domains else {})}])
            if response.stop_reason != "pause_turn":
                break
            self.count(self.cost(response.usage, model))
            messages = [*messages, {"role": "assistant", "content": response.content}]
        self.finished(response, model)
        return next((b.text for b in reversed(response.content) if b.type == "text"), "")

    def complete(self, messages: list[dict], tools: list[dict], task: str = "agent") -> dict:
        self.check_budget()
        model, effort = self.choose(task)  # One task per agent run, so one model per conversation.
        with recorded(self, task, model, effort, turn=True) as done:
            response = self._api_turn(messages, tools, model, effort)
            done.update(text=json.dumps([b.model_dump(exclude_none=True) for b in response.content
                                         if b.type in ("text", "tool_use")], ensure_ascii=False))
        text = "".join(b.text for b in response.content if b.type == "text").strip()
        return {"content": text or None,
                "tool_calls": [{"id": b.id, "type": "function",
                                "function": {"name": b.name, "arguments": json.dumps(b.input)}}
                               for b in response.content if b.type == "tool_use"],
                # Replayed exactly as received, thinking blocks included.
                "provider_content": [b.model_dump(exclude_none=True) for b in response.content]}

    def _api_turn(self, messages: list[dict], tools: list[dict], model: str, effort: str):
        response = self.client.beta.messages.create(
            model=model, max_tokens=16000, system=messages[0]["content"], output_config={"effort": effort},
            cache_control=CACHE,  # Each turn resends the conversation so far: read it from the cache.
            messages=to_anthropic(messages[1:]), thinking=self.THINKING, betas=self.AGENT_BETAS,
            context_management={"edits": [{"type": "clear_tool_uses_20250919"}]},
            tools=[{"name": t["function"]["name"], "description": t["function"]["description"],
                    "input_schema": t["function"]["parameters"]} for t in tools])
        self.finished(response, model)
        return response



def cached(system: str) -> list[dict]:
    """Standing instructions marked for caching: the same text starts every request of a step."""
    return [{"type": "text", "text": system, "cache_control": CACHE}]


@contextmanager
def recorded(client, task: str, model: str, effort: str, system: str = "", prompt: str = "", turn: bool = False):
    """Time one request and write it to the open trace (with its reply, or the error)."""
    done, started = {}, time.time()
    try:
        yield done
    except Exception as error:
        trace.model_call(task, model, effort, time.time() - started, system, prompt, error=str(error), turn=turn)
        raise
    trace.model_call(task, model, effort, time.time() - started, system, prompt, done.get("text", ""),
                     getattr(client, "last_usage", {}), turn=turn)



def to_anthropic(messages: list[dict]) -> list[dict]:
    """The harness's messages as Messages API turns; consecutive tool results share one user turn."""
    out: list[dict] = []
    for m in messages:
        if m["role"] == "assistant":
            out.append({"role": "assistant", "content": m["provider_content"]})
        elif m["role"] == "tool":
            block = {"type": "tool_result", "tool_use_id": m["tool_call_id"], "content": m["content"]}
            if out and out[-1]["role"] == "user" and isinstance(out[-1]["content"], list):
                out[-1]["content"].append(block)
            else:
                out.append({"role": "user", "content": [block]})
        else:
            out.append({"role": "user", "content": [{"type": "text", "text": m["content"]}]})
    return out


def has_api_credentials() -> bool:
    """An API key, or a profile from `ant auth login` (which the SDK reads by itself)."""
    return bool(os.environ.get("ANTHROPIC_API_KEY") or os.environ.get("ANTHROPIC_AUTH_TOKEN")
                or os.environ.get("ANTHROPIC_PROFILE") or os.path.isdir(os.path.expanduser("~/.config/anthropic")))


# ----- A local model (Ollama) -------------------------------------------------------

class Ollama:
    """A model on this Mac through Ollama, for short structured steps (config.DEFAULT_LOCAL_TASKS).
    Free and unlimited, so it spares your Claude plan; slower and less careful, so Claude keeps
    everything an employer reads. Replies are held to the JSON Schema by Ollama itself."""

    def __init__(self, model: str, url: str = "http://127.0.0.1:11434", timeout: float = 180):
        self.model, self.url, self.timeout = model, url.rstrip("/"), timeout
        self.calls = 0
        self.last_usage: dict = {}
        self._one = threading.Lock()  # One at a time: 16 GB holds one model, not parallel contexts.

    def unload(self) -> list[str]:
        """Take every model out of memory now (keep_alive 0), e.g. while Claude's limit pauses the
        run: the local steps are useless without Claude, and the model holds 4-8 GB of a 16 GB Mac."""
        import httpx

        try:
            loaded = [m["name"] for m in httpx.get(f"{self.url}/api/ps", timeout=5).json().get("models", [])]
            for name in loaded:
                httpx.post(f"{self.url}/api/generate", json={"model": name, "keep_alive": 0}, timeout=30)
            return loaded
        except Exception:  # noqa: BLE001 - Ollama not running: nothing to unload.
            return []

    def available(self) -> bool:
        import httpx

        try:
            names = [m["name"] for m in httpx.get(f"{self.url}/api/tags", timeout=3).json().get("models", [])]
        except (httpx.HTTPError, ValueError):
            return False
        return any(n == self.model or n.split(":")[0] == self.model for n in names)

    def json(self, system: str, user: str, schema: dict, name: str = "answer") -> dict:
        import httpx

        error = ""
        for attempt in range(2):
            prompt = user if not attempt else f"{user}\n\nYour previous reply was not valid ({error}). Reply again."
            body = {"model": self.model, "stream": False, "think": False, "format": schema,
                    "keep_alive": "2m", "options": {"temperature": 0, "num_ctx": 8192},
                    "messages": [{"role": "system", "content": system}, {"role": "user", "content": prompt}]}
            with self._one, recorded(self, name, f"local:{self.model}", "-", system, prompt) as done:
                reply = httpx.post(f"{self.url}/api/chat", json=body, timeout=self.timeout)
                reply.raise_for_status()
                data = reply.json()
                text = data.get("message", {}).get("content", "")
                self.calls += 1
                self.last_usage = {"input": data.get("prompt_eval_count", 0), "output": data.get("eval_count", 0),
                                   "cost_usd": 0.0, "local": True}
                done.update(text=text)
            try:
                value = parse_json(text)
                check(value, schema)
                return value
            except ValueError as problem:
                error = str(problem)
        raise ValueError(f"Local model did not return valid JSON: {error}")


def with_local(model: "Model", settings) -> "Model":
    """Give a Claude client the local model, when one is set and Ollama has it."""
    if model is not None and getattr(settings, "local_model", ""):
        local = Ollama(settings.local_model, settings.local_url)
        if local.available():
            model.local, model.local_tasks = local, tuple(settings.local_tasks)
    return model


def client(settings):
    """The model for this run, or None if none is set up.

    auto: Claude Code when it's installed (your plan, no key), else the Anthropic API
    when credentials are present."""
    backend = settings.backend
    if backend == "off":
        return None
    if backend == "claude-code" or (backend == "auto" and shutil.which("claude")):
        return with_local(ClaudeCode(settings.model, settings.tier_models), settings)
    if backend == "anthropic" or (backend == "auto" and has_api_credentials()):
        return with_local(AnthropicAPI(settings.model, settings.spend_cap_usd, settings.tier_models), settings)
    return None


NOT_SET_UP = ("No Claude connection: install Claude Code and sign in with your Claude account "
              "(https://code.claude.com/docs/en/setup), or set ANTHROPIC_API_KEY in .env.")


def parse_json(text: str):
    text = text.strip()
    fenced = re.search(r"```(?:json)?\s*(.*?)```", text, re.S)
    if fenced:
        text = fenced.group(1).strip()
    start = text.find("{")
    if start > 0:
        text = text[start:]
    try:
        return json.JSONDecoder().raw_decode(text)[0]
    except json.JSONDecodeError as error:
        raise ValueError(f"not JSON ({error})") from None


def check(value, schema: dict) -> None:
    """A model's JSON reply against its schema (the harness's checker; extra keys allowed)."""
    from .harness import argument_problems

    problems = argument_problems(schema, value, "the reply", strict=False)
    if problems:
        raise ValueError("; ".join(problems[:3]))
