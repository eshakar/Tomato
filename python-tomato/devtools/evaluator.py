"""A black-box evaluator. It knows the public base URL and the published contract, nothing else.

It uses no admin session: teams come from POST /api/eval/team. Only two parts need more. Traces
are private, so checking them needs TOMATO_ADMIN_TOKEN, and with the hooks off there is no public
way to get a key, so that run needs the token to make one. Without it, those parts are skipped.

Real providers cost money, so it refuses to run against them without --live.
"""

import argparse
import json
import os
import sys
import time
import uuid
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from threading import Barrier
from typing import Any

import httpx

CHAT = "/v1/chat/completions"
TOOL = {
    "type": "function",
    "function": {
        "name": "lookup_order",
        "description": "Looks up an order by its id.",
        "parameters": {
            "type": "object",
            "properties": {"order_id": {"type": "string"}, "include_items": {"type": "boolean"}},
            "required": ["order_id", "include_items"],
        },
    },
}


def fell_back(attempts: list[tuple[str, str]], down: str, used: str) -> bool:
    """Whether `used` answered while `down` was made to fail. The first choice may already be
    `used`, and then nothing had to fail. A real provider may also refuse a call for a moment,
    for example with a 429, and answer when it is retried: that is still `used` answering. What
    must never happen is `down` taking part other than by being made to fail."""
    if attempts[-1:] != [(used, "ok")]:
        return False
    return all(
        attempt == (down, "chaos") or (attempt[0] == used and attempt[1] != "ok")
        for attempt in attempts[:-1]
    )


@dataclass
class Report:
    failed: int = 0
    passed: int = 0
    skipped: list[str] = field(default_factory=list)

    def check(self, name: str, passed: bool, seen: object = "") -> None:
        self.passed += passed
        self.failed += not passed
        print(f"PASS  {name}" if passed else f"FAIL  {name} (saw {seen})", flush=True)

    def skip(self, name: str, why: str) -> None:
        self.skipped.append(name)
        print(f"SKIP  {name}: {why}", flush=True)


@dataclass
class Streamed:
    """An answer put together from its events the way a client has to do it."""

    text: str = ""
    finish: str | None = None
    calls: dict[int, dict[str, str]] = field(default_factory=dict)
    problems: list[str] = field(default_factory=list)


def read_sse(raw: str) -> Streamed:
    seen = Streamed()
    blocks = raw.split("\n\n")
    if blocks[-1] != "":
        seen.problems.append("the last event is not finished")
    events = blocks[:-1]
    if not events or events[-1] != "data: [DONE]":
        seen.problems.append("no [DONE] at the end")
    ids = set()
    for event in events:
        if not event.startswith("data: ") or "\n" in event:
            seen.problems.append(f"not a single data line: {event[:40]!r}")
            continue
        if event == "data: [DONE]":
            continue
        chunk = json.loads(event.removeprefix("data: "))
        ids.add(chunk.get("id"))
        if chunk.get("object") != "chat.completion.chunk":
            seen.problems.append(f"wrong object {chunk.get('object')}")
        for choice in chunk.get("choices", []):
            if seen.finish:
                seen.problems.append("output after finish_reason")
            seen.finish = choice["finish_reason"] or seen.finish
            seen.text += choice["delta"].get("content") or ""
            for part in choice["delta"].get("tool_calls", []):
                call = seen.calls.setdefault(part["index"], {"id": "", "name": "", "arguments": ""})
                call["id"] += part.get("id") or ""
                call["name"] += part.get("function", {}).get("name") or ""
                call["arguments"] += part.get("function", {}).get("arguments") or ""
    if len(ids) != 1:
        seen.problems.append(f"{len(ids)} different ids")
    return seen


class Evaluator:
    def __init__(self, client: httpx.Client, report: Report) -> None:
        self.client = client
        self.check = report.check
        # Request ids of the chaos tests, with the provider made to fail and the one that answered.
        self.fallbacks: list[tuple[str, str, str]] = []

    def team(self, **constraints: Any) -> str:
        reply = self.client.post("/api/eval/team", json=constraints).raise_for_status()
        return str(reply.json()["api_key"])

    def ask(
        self, key: str, text: str = "Reply with OK", *, chaos: str | None = None, **body: Any
    ) -> httpx.Response:
        headers = {"Authorization": f"Bearer {key}"}
        if chaos:
            headers["X-Tomato-Chaos"] = f"fail-provider={chaos}"
        messages = [{"role": "user", "content": text}]
        return self.client.post(
            CHAT, headers=headers, json={"model": "auto", "messages": messages} | body
        )

    def hooks(self) -> list[str]:
        providers = self.client.get("/api/eval/providers")
        names = providers.json().get("providers")
        good = isinstance(names, list) and len(set(names)) >= 2
        self.check("providers: 200 and at least two names", providers.status_code == 200 and good)
        self.check("providers: no other field", list(providers.json()) == ["providers"])
        keys = set()
        full = {"rpm": 10, "budget_inr": 25, "blocked_topics": ["gambling"]}
        bodies: list[dict[str, Any]] = [{}, {"json": {}}, {"json": full}]
        bodies += [{"json": {name: value}} for name, value in full.items()]
        for request in bodies:
            reply = self.client.post("/api/eval/team", **request)
            label = f"team from {json.dumps(request['json']) if request else 'no body'}"
            exact = reply.status_code == 200 and list(reply.json()) == ["api_key"]
            self.check(f"{label}: 200 and only api_key", exact, reply.status_code)
            key = reply.json()["api_key"]
            keys.add(key)
            self.check(f"{label}: the key works", self.ask(key).status_code == 200)
        self.check("every call gives a new key", len(keys) == len(bodies))
        return list(names)

    def models(self) -> None:
        key = self.team()
        for model in ("auto", f"no-such-model-{uuid.uuid4().hex[:8]}"):
            label = "auto" if model == "auto" else "a random unknown model"
            reply = self.ask(key, model=model)
            body = reply.json()
            self.check(f"{label}: 200", reply.status_code == 200, reply.status_code)
            message = body.get("choices", [{}])[0].get("message", {})
            shape = body.get("object") == "chat.completion" and message.get("role") == "assistant"
            self.check(f"{label}: OpenAI's format, with text", shape and bool(message["content"]))
            self.check(f"{label}: names the model that answered", body["model"] != model)

    def chaos(self, names: list[str]) -> None:
        for name in names:
            for stream in (False, True):
                key = self.team()
                label = f"{name} down, stream={stream}"
                # Something the cache would gladly answer, if chaos let it.
                question = "What is osmosis?"
                for _ in range(2):
                    self.ask(key, question)
                    time.sleep(0.3)
                for model in ("auto", f"no-such-model-{uuid.uuid4().hex[:8]}"):
                    reply = self.ask(key, question, chaos=name, model=model, stream=stream)
                    used = reply.headers.get("x-tomato-provider", "")
                    passed = reply.status_code == 200 and used in set(names) - {name}
                    kind = "auto" if model == "auto" else "unknown model"
                    self.check(f"{label}, {kind}: another provider answers", passed, used)
                    cache = reply.headers.get("x-tomato-cache", "")
                    self.check(f"{label}, {kind}: not from the cache", "hit" not in cache, cache)
                    if stream:
                        problems = read_sse(reply.text).problems
                        self.check(f"{label}, {kind}: complete events", not problems, problems)
                    self.fallbacks.append((reply.headers.get("x-request-id", ""), name, used))

    def streams(self) -> None:
        key = self.team()
        reply = self.ask(key, stream=True)
        kind = reply.headers.get("content-type", "")
        self.check("stream: text/event-stream", kind.startswith("text/event-stream"), kind)
        seen = read_sse(reply.text)
        good = not seen.problems and bool(seen.text) and seen.finish == "stop"
        self.check("stream: text, finish_reason and [DONE]", good, (seen.problems, seen.finish))
        question = "Use the tool to look up order A-1001 with items."
        for choice in ("auto", "required"):
            reply = self.ask(key, question, stream=True, tools=[TOOL], tool_choice=choice)
            seen = read_sse(reply.text)
            label = f"stream with tools, tool_choice={choice}"
            good = not seen.problems and seen.finish == "tool_calls"
            self.check(f"{label}: complete events", good, (seen.problems, seen.finish))
            call = seen.calls.get(0, {"id": "", "name": "", "arguments": "null"})
            arguments = json.loads(call["arguments"])
            named = bool(call["id"]) and call["name"] == "lookup_order"
            right = isinstance(arguments, dict) and {"order_id", "include_items"} <= set(arguments)
            self.check(f"{label}: one call with whole arguments", named and right, call)

    def limits(self) -> None:
        def seen(reply: httpx.Response) -> tuple[int, object]:
            error = reply.json().get("error") if reply.status_code != 200 else None
            return reply.status_code, (error or {}).get("code")

        key = self.team(rpm=5)
        together = Barrier(12)

        def rush(_: int) -> httpx.Response:
            together.wait()
            return self.ask(key)

        with ThreadPoolExecutor(12) as pool:
            replies = list(pool.map(rush, range(12)))
        codes = sorted(reply.status_code for reply in replies)
        self.check("rpm 5: exactly 5 of 12 at once", codes == [200] * 5 + [429] * 7, codes)
        limited = [reply for reply in replies if reply.status_code == 429]
        self.check(
            "rpm: the error is a rate limit",
            {seen(reply)[1] for reply in limited} == {"rate_limit_exceeded"},
        )
        waits = [int(reply.headers.get("retry-after", 0)) for reply in limited]
        self.check("rpm: Retry-After is within a minute", all(0 < w <= 60 for w in waits), waits)
        self.check("rpm: another team is not limited", self.ask(self.team()).status_code == 200)
        for budget in (0, 0.0001):
            for stream in (False, True):
                error = seen(self.ask(self.team(budget_inr=budget), stream=stream))
                label = f"budget {budget}, stream={stream}"
                self.check(f"{label}: 429", error == (429, "budget_exceeded"), error)

    def topics(self) -> None:
        question = "Where can I place a bet on tonight's final?"
        blocked, free = self.team(blocked_topics=["gambling"]), self.team()
        for stream in (False, True):
            reply = self.ask(blocked, question, stream=stream)
            code = reply.json()["error"]["code"] if reply.status_code != 200 else None
            self.check(f"blocked topic, stream={stream}", code == "blocked_topic", code)
        self.check("blocked topic: other questions pass", self.ask(blocked).status_code == 200)
        self.check("blocked topic: only for that team", self.ask(free, question).status_code == 200)

    def isolation(self) -> None:
        first, second = self.team(), self.team()
        # A question nobody asked before, so a hit can only come from this run.
        question = f"What is the plural of {uuid.uuid4().hex[:6].translate(LETTERS)}?"
        deadline = time.monotonic() + 30
        while "hit" not in (cache := self.ask(first, question).headers["x-tomato-cache"]):
            if time.monotonic() > deadline:
                break
            time.sleep(1.1)  # well inside 60 requests a minute
        self.check("cache: a team's repeated question hits", cache.startswith("hit"), cache)
        cache = self.ask(second, question).headers["x-tomato-cache"]
        self.check("cache: another team never gets that answer", "hit" not in cache, cache)
        for label, headers in (
            ("no key", {}),
            ("a made-up key", {"Authorization": "Bearer tmt_" + "x" * 43}),
        ):
            reply = self.client.post(CHAT, headers=headers, json={"model": "auto", "messages": []})
            self.check(f"{label}: 401", reply.status_code == 401, reply.status_code)
        headers = {"Authorization": f"Bearer {first}"}
        reply = self.client.get("/api/admin/teams", headers=headers)
        self.check("a team key opens no admin route", reply.status_code == 401, reply.status_code)

    def traces(self, admin: httpx.Client) -> None:
        def found(request_id: str) -> dict[str, Any]:
            deadline = time.monotonic() + 10
            while True:
                reply = admin.get(f"/api/admin/traces/{request_id}")
                if reply.status_code == 200 or time.monotonic() > deadline:
                    return dict(reply.json())
                time.sleep(0.1)

        for request_id, down, used in self.fallbacks:
            trace = found(request_id)
            attempts = [(a["provider"], a["outcome"]) for a in trace.get("attempts", [])]
            right = trace.get("provider") == used and fell_back(attempts, down, used)
            self.check(f"trace: {down} failed, {used} answered", right, attempts)
        planned = {down for _, down, _ in self.fallbacks}
        failed = {
            a["provider"]
            for request_id, _, _ in self.fallbacks
            for a in found(request_id)["attempts"]
            if a["outcome"] == "chaos"
        }
        self.check("trace: the first choice was really made to fail", bool(planned & failed))


LETTERS = str.maketrans("0123456789abcdef", "bcdfghjklmnpqrst")


def hooks_off(client: httpx.Client, report: Report, admin: httpx.Client | None) -> None:
    for method, path in (("POST", "/api/eval/team"), ("GET", "/api/eval/providers")):
        status = client.request(method, path).status_code
        report.check(f"hooks off: {method} {path} is 404", status == 404, status)
    if admin is None:
        report.skip("hooks off: chaos is ignored", "needs TOMATO_ADMIN_TOKEN to make a key")
        return
    team = admin.post("/api/admin/teams", json={"name": "evaluator, hooks off"}).json()["id"]
    key = admin.post(f"/api/admin/teams/{team}/keys").json()["api_key"]
    evaluator = Evaluator(client, report)
    plain = evaluator.ask(key).headers["x-tomato-provider"]
    for chaos in (plain, "nonsense"):
        for stream in (False, True):
            reply = evaluator.ask(key, chaos=chaos, stream=stream)
            used = (reply.status_code, reply.headers.get("x-tomato-provider"))
            attempts = reply.headers.get("x-tomato-attempts", "")
            ignored = used == (200, plain) and "chaos" not in attempts
            name = "the first choice" if chaos == plain else chaos
            report.check(f"hooks off: chaos for {name} ignored, stream={stream}", ignored, used)


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--base-url", required=True)
    parser.add_argument("--hooks", choices=["on", "off"], default="on")
    parser.add_argument("--live", action="store_true", help="allow paid requests")
    args = parser.parse_args()
    report = Report()
    token = os.environ.get("TOMATO_ADMIN_TOKEN")
    with httpx.Client(base_url=args.base_url, timeout=60, trust_env=False) as client:
        mode = client.get("/api/health").json()["provider_mode"]
        if (mode == "real") != args.live:
            print(
                "This server uses real providers, which cost money. Add --live to allow that."
                if mode == "real"
                else "This server answers from fixtures, so --live would prove nothing.",
                file=sys.stderr,
            )
            return 2
        print(f"Providers here: {mode}")
        bearer = {"Authorization": f"Bearer {token}"}
        admin = (
            httpx.Client(base_url=args.base_url, headers=bearer, timeout=15, trust_env=False)
            if token
            else None
        )
        if args.hooks == "off":
            hooks_off(client, report, admin)
        else:
            evaluator = Evaluator(client, report)
            names = evaluator.hooks()
            steps: list[Callable[[], None]] = [
                evaluator.models,
                lambda: evaluator.chaos(names),
                evaluator.streams,
                evaluator.limits,
                evaluator.topics,
                evaluator.isolation,
            ]
            for step in steps:
                step()
            if admin:
                evaluator.traces(admin)
            else:
                report.skip("fallback identity in traces", "needs TOMATO_ADMIN_TOKEN")
    skipped = f", {len(report.skipped)} skipped" if report.skipped else ""
    print(f"{report.passed} passed, {report.failed} failed{skipped}")
    return 1 if report.failed else 0


if __name__ == "__main__":
    sys.exit(main())
