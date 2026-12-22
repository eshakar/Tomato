"""Eval runs: scoring, four-cell comparisons, and what happens when a worker or provider stops."""

import asyncio
import contextlib
import csv
import io
import json
import os
import subprocess
import sys
import time
import uuid
from collections import Counter
from collections.abc import AsyncIterator, Awaitable, Callable
from dataclasses import dataclass
from decimal import Decimal
from typing import Any

import httpx
import pytest
from sqlalchemy.ext.asyncio import AsyncEngine, async_sessionmaker, create_async_engine
from starlette.responses import JSONResponse, Response

from apps.control.evals import EXAMPLES, DatasetCreate
from apps.eval_worker.runner import Case, Job, Outcome, Runner, WrongModeError
from shared.catalog import load_catalog
from shared.config import EvalWorkerSettings
from shared.evals import read_label
from shared.prompts import PromptContent
from tests.conftest import BACKEND, USAGE, Gateway, Upstream, answer, real_mode
from tests.platforms import Platform, eventually

OSS20, LITE = "openai/gpt-oss-20b", "gemini-3.5-flash-lite"
LABELS = ["yes", "no"]
CASES = [
    {"id": "a", "variables": {"q": "alpha"}, "expected": "yes"},
    {"id": "b", "variables": {"q": "beta"}, "expected": "yes"},
    {"id": "c", "variables": {"q": "gamma"}, "expected": "no"},
    {"id": "d", "variables": {"q": "delta"}, "expected": "no"},
]
Start = Callable[..., Awaitable[Platform]]


# Scoring


@pytest.mark.parametrize(
    ("reply", "label"),
    [
        ("yes", "yes"),
        (' "Yes." \n', "yes"),
        ("**NO**", "no"),
        ("yes, because", None),
        ("yes no", None),
        ("", None),
    ],
)
def test_only_a_label_by_itself_counts(reply: str, label: str | None) -> None:
    assert read_label(reply, LABELS) == label


def test_the_example_is_complete() -> None:
    example = json.loads(EXAMPLES.read_text(encoding="utf-8"))
    dataset = DatasetCreate.model_validate(example["dataset"])
    counts = Counter(case.expected for case in dataset.cases)
    assert len(dataset.cases) >= 20
    assert set(counts) == set(dataset.labels) == {"eligible", "denied", "ambiguous", "escalate"}
    assert len(example["versions"]) == 2
    for version in example["versions"]:
        content = PromptContent.model_validate({k: v for k, v in version.items() if k != "note"})
        system = content.render(dataset.cases[0].variables)[0]["content"]
        assert "Answer with exactly one of: eligible, denied, ambiguous, escalate." in system


def test_datasets_must_be_consistent() -> None:
    good = {"name": "d", "labels": LABELS, "cases": CASES}
    DatasetCreate.model_validate(good)
    changes: list[dict[str, Any]] = [
        {"labels": ["yes", "Yes"]},
        {"cases": [CASES[0], CASES[0]]},
        {"cases": [CASES[0] | {"expected": "maybe"}]},
        {"cases": []},
    ]
    for change in changes:
        with pytest.raises(ValueError, match=r"labels|id|expected|at least"):
            DatasetCreate.model_validate(good | change)


# One reply at a time


def reading(headers: dict[str, str] | None = None, **changes: Any) -> Outcome:
    job = Job(uuid.uuid4(), "lease", "key", "p", LABELS, 100, "real")
    case = Case(2, OSS20, "a", "yes", {})
    choice = {"message": {"content": "yes"}, "finish_reason": "stop"} | changes.pop("choice", {})
    body = {"model": OSS20, "choices": [choice], "usage": USAGE} | changes
    right = {"x-tomato-provider-mode": "real", "x-tomato-prompt": "p@2", "x-tomato-cache": "bypass"}
    outcome = Outcome()
    runner = Runner.__new__(Runner)
    runner._read(
        job, case, httpx.Response(200, json=body, headers=right | (headers or {})), outcome
    )
    return outcome


def test_an_answer_counts_only_if_it_is_the_one_being_measured() -> None:
    assert (reading().status, reading().actual) == ("answered", "yes")
    for outcome, code in (
        (reading(model=LITE), "wrong_model"),
        (reading({"x-tomato-prompt": "p@1"}), "wrong_prompt_version"),
        (reading({"x-tomato-cache": "hit; similarity=1"}), "answer_was_cached"),
        (reading(choice={"finish_reason": "length"}), "incomplete_reply"),
        (reading(choices=[]), "invalid_response"),
        (reading(choices="?"), "invalid_response"),
    ):
        assert (outcome.status, outcome.actual, outcome.error_code) == ("failed", None, code)
    with pytest.raises(WrongModeError):
        reading({"x-tomato-provider-mode": "fixture"})
    leaked = reading(choice={"message": {"content": "write to me@example.com"}})
    assert (leaked.status, leaked.actual) == ("answered", None)
    assert "example.com" not in str(leaked.reply)


# Whole runs


class Counting(httpx.AsyncBaseTransport):
    """Passes requests on to the gateway, and counts how many are in progress."""

    def __init__(self, inner: httpx.AsyncBaseTransport) -> None:
        self._inner = inner
        self.now = self.most = self.total = 0

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        self.now += 1
        self.total += 1
        self.most = max(self.most, self.now)
        try:
            return await self._inner.handle_async_request(request)
        finally:
            self.now -= 1


@dataclass
class Lab:
    platform: Platform
    team: str
    engine: AsyncEngine
    calls: Counting

    def runner(self, **settings: Any) -> Runner:
        chosen: dict[str, Any] = {
            "eval_gateway_url": "http://gateway",
            "eval_poll_seconds": 0.1,
            "eval_retry_base_seconds": 0.01,
        }
        client = httpx.AsyncClient(transport=self.calls, base_url="http://gateway", timeout=30)
        sessions = async_sessionmaker(self.engine, expire_on_commit=False)
        return Runner(sessions, client, EvalWorkerSettings(**(chosen | settings)))

    async def start(self, status: int = 201, path: str = "evals", **body: Any) -> dict[str, Any]:
        plan = {
            "prompt": "judge",
            "prompt_versions": [1, 2],
            "models": [OSS20, LITE],
            "dataset": "letters",
            "provider_mode": "real",
            "budget_inr": 100,
        }
        plan = {k: v for k, v in (plan | body).items() if v is not None}
        reply = await self.platform.admin.post(f"{self.team}/{path}", json=plan)
        assert reply.status_code == status, reply.text
        return dict(reply.json())

    async def get(self, path: str) -> Any:
        reply = await self.platform.admin.get(f"{self.team}/evals/{path}")
        assert reply.status_code == 200, reply.text
        return reply.json()

    async def done(self, run: str) -> int:
        return int((await self.get(run))["cases_done"])


@contextlib.asynccontextmanager
async def open_lab(platform: Platform) -> AsyncIterator[Lab]:
    team, _ = await platform.team()
    engine = create_async_engine(platform.database)
    transport = platform.gateway._transport
    try:
        yield Lab(platform, team, engine, Counting(transport))
    finally:
        await engine.dispose()


@pytest.fixture
async def lab(start_platform: Start, upstream: Upstream) -> AsyncIterator[Lab]:
    """Real mode against a scripted provider, with a small prompt and dataset."""
    env = real_mode(upstream) | {
        "TOMATO_BREAKER_FAILURE_THRESHOLD": "1000",
        "TOMATO_RETRY_BASE_SECONDS": "0.001",
        "TOMATO_DEPENDENCY_TIMEOUT_SECONDS": "8",
    }
    async with open_lab(await start_platform(**env)) as made:
        admin = made.platform.admin
        await admin.post(f"{made.team}/prompts", json={"name": "judge"})
        for number in (1, 2):
            messages = [
                {"role": "system", "content": f"version {number}"},
                {"role": "user", "content": "{{q}}"},
            ]
            body = {"messages": messages, "variables": {"q": {}}}
            saved = await admin.post(f"{made.team}/prompts/judge/versions", json=body)
            assert saved.status_code == 201, saved.text
        body = {"name": "letters", "labels": LABELS, "cases": CASES}
        saved = await admin.post(f"{made.team}/datasets", json=body)
        assert saved.status_code == 201, saved.text
        yield made


def script(upstream: Upstream, reply: Callable[[int, str, str], Response]) -> None:
    """Answers by prompt version, model and question."""

    def respond() -> Response:
        request = upstream.requests[-1]
        system, question = (message["content"] for message in request["messages"])
        return reply(int(system.split()[-1]), request["model"], question)

    upstream.reply = respond


RIGHT = {"alpha": "yes", "beta": "yes", "gamma": "no", "delta": "no"}


@pytest.mark.integration
async def test_known_answers_give_known_scores(lab: Lab, upstream: Upstream) -> None:
    def reply(version: int, model: str, question: str) -> Response:
        if version == 2:  # always right
            return answer(f" {RIGHT[question].upper()}. ")()
        if model == OSS20:  # always "yes": two of four
            return answer("yes")()
        # Right, wrong, not a label, and an answer that was cut off.
        texts = {"alpha": "yes", "beta": "no", "gamma": "no, I think", "delta": "no"}
        choice = {"message": {"content": texts[question]}, "finish_reason": "stop"}
        if question == "delta":
            choice["finish_reason"] = "length"
        return JSONResponse({"choices": [choice], "usage": USAGE})

    script(upstream, reply)
    run = await lab.start()
    assert (run["status"], run["provider_mode"]) == ("queued", "real")
    assert await lab.runner().work_once()
    seen = await lab.get(run["id"])
    assert (seen["status"], seen["cases_done"], seen["cases_total"]) == ("finished", 16, 16)
    cells = {(c["prompt_version"], c["model"]): c for c in seen["cells"]}
    assert list(cells) == [(1, OSS20), (1, LITE), (2, OSS20), (2, LITE)]
    names = ("accuracy", "coverage", "correct", "answered", "failed", "unknown_label")
    assert {cell: tuple(values[n] for n in names) for cell, values in cells.items()} == {
        (1, OSS20): (0.5, 1.0, 2, 4, 0, 0),
        (1, LITE): (0.25, 0.75, 1, 3, 1, 1),
        (2, OSS20): (1.0, 1.0, 4, 4, 0, 0),
        (2, LITE): (1.0, 1.0, 4, 4, 0, 0),
    }
    catalog = load_catalog()
    for (_, model), cell in cells.items():
        spec = catalog.find(model)
        assert spec is not None
        rates = catalog.rates(spec, (await lab.platform.sql("SELECT now()")).date())
        one = rates.cost_inr(1000, 50, cached=600, cache_write=300)
        assert Decimal(cell["cost_inr"]) == 4 * one
        assert (cell["input_tokens"], cell["output_tokens"]) == (4000, 200)
        assert 0 < cell["latency_ms_p50"] <= cell["latency_ms_p95"]
    assert Decimal(seen["cost_inr"]) == sum(Decimal(c["cost_inr"]) for c in seen["cells"])
    assert Decimal(seen["cost_inr"]) <= Decimal(seen["estimate"]["maximum_inr"])
    rows = await lab.get(f"{run['id']}/results")
    assert len(rows) == 16
    cut = next(r for r in rows if r["error_code"])
    assert (cut["case_id"], cut["status"], cut["correct"]) == ("d", "failed", False)
    assert cut["error_code"] == "incomplete_reply"
    assert all(len(r["request_ids"]) == 1 for r in rows)


@pytest.mark.integration
async def test_the_example_runs_as_labelled_fixtures(platform: Platform) -> None:
    async with open_lab(platform) as lab:
        added = [
            (await platform.admin.post(f"{lab.team}/examples/refunds")).json() for _ in range(2)
        ]
        assert added[0] == added[1]
        assert (added[0]["versions"], added[0]["dataset_version"]) == ([1, 2], 1)
        total = 4 * added[0]["cases"]
        run = await lab.start(
            prompt="refund-classifier",
            dataset="refund-requests",
            provider_mode="fixture",
            budget_inr=None,
        )
        runner = lab.runner(eval_concurrency=3)
        assert await runner.work_once()
        assert not await runner.work_once()
        assert (lab.calls.total, lab.calls.most) == (total, 3)
        seen = await lab.get(run["id"])
        assert (seen["status"], seen["provider_mode"]) == ("finished", "fixture")
        assert [(c["answered"], c["unknown_label"]) for c in seen["cells"]] == [(total // 4, 0)] * 4

        whole = await platform.admin.get(f"{lab.team}/evals/{run['id']}/export")
        assert whole.json()["run"]["provider_mode"] == "fixture"
        assert len(whole.json()["results"]) == total
        assert "eval-fixture-" in whole.headers["content-disposition"]
        table = await platform.admin.get(f"{lab.team}/evals/{run['id']}/export?format=csv")
        rows = list(csv.DictReader(io.StringIO(table.text)))
        assert (len(rows), {row["provider_mode"] for row in rows}) == (total, {"fixture"})

        # The temporary team is the only one that paid, and nobody can use it again.
        identity = seen["identity_team_id"]
        sql = platform.sql
        assert await sql("SELECT count(DISTINCT team_id) FROM usage_ledger") == 1
        query = "SELECT count(*) FROM api_keys WHERE team_id = $1 AND revoked_at IS NULL"
        assert await sql(query, uuid.UUID(identity)) == 0
        assert not await sql("SELECT active FROM teams WHERE id = $1", uuid.UUID(identity))
        assert not await sql("SELECT cache_enabled FROM teams WHERE id = $1", uuid.UUID(identity))
        assert await sql("SELECT count(*) FROM cache_entries") == 0


@pytest.mark.integration
async def test_another_model_never_stands_in(lab: Lab, upstream: Upstream) -> None:
    def reply(version: int, model: str, question: str) -> Response:
        return JSONResponse({}, 500) if model == OSS20 else answer(RIGHT[question])()

    script(upstream, reply)
    run = await lab.start()
    await lab.runner(eval_case_attempts=2).work_once()
    seen = await lab.get(run["id"])
    results = {
        (c["prompt_version"], c["model"]): (c["accuracy"], c["coverage"]) for c in seen["cells"]
    }
    assert results == {
        (1, OSS20): (0.0, 0.0),
        (1, LITE): (1.0, 1.0),
        (2, OSS20): (0.0, 0.0),
        (2, LITE): (1.0, 1.0),
    }
    assert Counter(request["model"] for request in upstream.requests)[LITE] == 8
    failed = [r for r in await lab.get(f"{run['id']}/results") if r["model"] == OSS20]
    assert {(r["status"], r["tries"], len(r["request_ids"])) for r in failed} == {("failed", 2, 2)}
    assert all(r["error_code"] for r in failed)


@pytest.mark.integration
async def test_trouble_that_passes_is_retried(lab: Lab, upstream: Upstream) -> None:
    seen: Counter[tuple[int, str, str]] = Counter()

    def reply(version: int, model: str, question: str) -> Response:
        seen[version, model, question] += 1
        # The gateway tries four times by itself, so this needs a second request.
        failing = question == "beta" and seen[version, model, question] <= 4
        return JSONResponse({}, 503) if failing else answer(RIGHT[question])()

    script(upstream, reply)
    run = await lab.start(models=[OSS20], prompt_versions=[1])
    await lab.runner().work_once()
    cell = (await lab.get(run["id"]))["cells"][0]
    assert (cell["accuracy"], cell["failed"]) == (1.0, 0)
    rows = {r["case_id"]: r["tries"] for r in await lab.get(f"{run['id']}/results")}
    assert rows == {"a": 1, "b": 2, "c": 1, "d": 1}


@pytest.mark.integration
async def test_a_run_cannot_spend_more_than_its_budget(lab: Lab, upstream: Upstream) -> None:
    upstream.reply = answer("yes")
    most = (
        await lab.start(status=200, path="evals/estimate", provider_mode=None, budget_inr=None)
    )["maximum_inr"]
    budget = (Decimal(most) / 8).quantize(Decimal("0.0001"))
    run = await lab.start(budget_inr=str(budget))
    await lab.runner(eval_concurrency=1).work_once()
    seen = await lab.get(run["id"])
    assert seen["status"] == "finished"
    assert Decimal(seen["cost_inr"]) <= budget
    codes = Counter(r["error_code"] for r in await lab.get(f"{run['id']}/results"))
    assert codes["budget_exceeded"] > 0
    assert min(cell["coverage"] for cell in seen["cells"]) < 1


@pytest.mark.integration
async def test_a_stopped_worker_hands_its_run_over(lab: Lab, upstream: Upstream) -> None:
    script(upstream, lambda version, model, question: answer(RIGHT[question])())
    run = await lab.start()

    async def some() -> bool:
        return await lab.done(run["id"]) >= 3

    first = asyncio.create_task(lab.runner(eval_concurrency=1).work_once())
    await eventually(some)
    first.cancel()
    with contextlib.suppress(asyncio.CancelledError):
        await first
    before = {tuple(r["request_ids"]) for r in await lab.get(f"{run['id']}/results")} - {()}
    halfway = await lab.get(run["id"])
    assert halfway["status"] == "running"
    assert all(cell["accuracy"] is None for cell in halfway["cells"])

    assert await lab.runner().work_once()  # at once: the lease was given back
    seen = await lab.get(run["id"])
    assert (seen["status"], [c["accuracy"] for c in seen["cells"]]) == ("finished", [1.0] * 4)
    after = {tuple(r["request_ids"]) for r in await lab.get(f"{run['id']}/results")}
    assert before < after, "finished cases keep their first result"
    assert seen["starts"] == 1, "a planned stop is not a crash"
    keys = "SELECT count(*) FROM api_keys WHERE team_id = $1"
    assert await lab.platform.sql(keys, uuid.UUID(seen["identity_team_id"])) == 2


@pytest.mark.integration
async def test_a_crashed_worker_is_replaced_and_cannot_write_any_more(
    lab: Lab, upstream: Upstream, monkeypatch: pytest.MonkeyPatch
) -> None:
    script(upstream, lambda version, model, question: answer(RIGHT[question])())
    run = await lab.start()
    crashed = lab.runner(eval_concurrency=1, eval_lease_seconds=1)
    held: list[Job] = []

    async def vanish(job: Job, *, planned: bool) -> None:
        held.append(job)

    async def some() -> bool:
        return await lab.done(run["id"]) >= 2

    monkeypatch.setattr(crashed, "_release", vanish)
    task = asyncio.create_task(crashed.work_once())
    await eventually(some)
    task.cancel()
    with contextlib.suppress(asyncio.CancelledError):
        await task

    second = lab.runner()
    assert not await second.work_once(), "the lease still belongs to the first worker"
    waiting = next(r for r in await lab.get(f"{run['id']}/results") if r["status"] == "pending")
    await asyncio.sleep(1.1)
    finished = asyncio.create_task(second.work_once())

    async def taken() -> bool:
        return bool((await lab.get(run["id"]))["starts"] == 2)

    await eventually(taken)
    late = Case(waiting["prompt_version"], waiting["model"], waiting["case_id"], "yes", {})
    wrong = Outcome(actual="from the dead worker", tries=1)
    await crashed._store(held[0], late, wrong)
    assert await finished
    seen = await lab.get(run["id"])
    assert (seen["status"], [c["accuracy"] for c in seen["cells"]]) == ("finished", [1.0] * 4)
    assert Decimal(seen["cost_inr"]) >= sum(Decimal(c["cost_inr"]) for c in seen["cells"])


@pytest.mark.integration
async def test_killing_the_worker_process(lab: Lab, upstream: Upstream, gateway: Gateway) -> None:
    def reply(version: int, model: str, question: str) -> Response:
        time.sleep(0.1)
        return answer(RIGHT[question])()

    script(upstream, reply)
    env = os.environ | {
        "TOMATO_EVAL_GATEWAY_URL": gateway.url,
        "TOMATO_EVAL_CONCURRENCY": "1",
        "TOMATO_EVAL_LEASE_SECONDS": "2",
        "TOMATO_EVAL_POLL_SECONDS": "0.2",
        "TOMATO_PORT": "8000",
    }

    def launch() -> subprocess.Popen[bytes]:
        # Without the health server, so tests that run side by side need no free port.
        code = (
            "import asyncio, httpx\n"
            "from apps.eval_worker.runner import Runner\n"
            "from shared.config import EvalWorkerSettings\n"
            "from shared.dependencies import Dependencies\n"
            "async def main():\n"
            "    settings = EvalWorkerSettings()\n"
            "    client = httpx.AsyncClient(base_url=settings.eval_gateway_url, trust_env=False)\n"
            "    await Runner(Dependencies(settings).sessions, client, settings).run_forever()\n"
            "asyncio.run(main())\n"
        )
        return subprocess.Popen([sys.executable, "-c", code], cwd=BACKEND, env=env)

    run = await lab.start()

    async def some() -> bool:
        return await lab.done(run["id"]) >= 2

    async def finished() -> bool:
        return bool((await lab.get(run["id"]))["status"] == "finished")

    first = launch()
    try:
        await eventually(some, limit=30)
    finally:
        first.kill()
        first.wait()
    assert 2 <= await lab.done(run["id"]) < 16
    second = launch()
    try:
        await eventually(finished, limit=40)
    finally:
        second.kill()
        second.wait()
    seen = await lab.get(run["id"])
    assert [cell["accuracy"] for cell in seen["cells"]] == [1.0] * 4
    assert seen["starts"] == 2
    # Only the call that was cut off may have been made twice.
    assert len(upstream.requests) in (16, 17)


@pytest.mark.integration
async def test_two_workers_never_share_a_run(lab: Lab, upstream: Upstream) -> None:
    script(upstream, lambda version, model, question: answer(RIGHT[question])())
    runs = [await lab.start(models=[LITE], prompt_versions=[1]) for _ in range(3)]
    worked = await asyncio.gather(*[lab.runner().work_once() for _ in range(3)])
    assert worked == [True] * 3
    assert lab.calls.total == 12
    assert [(await lab.get(run["id"]))["status"] for run in runs] == ["finished"] * 3


@pytest.mark.integration
async def test_cancelling(lab: Lab, upstream: Upstream) -> None:
    script(upstream, lambda version, model, question: answer(RIGHT[question])())
    admin = lab.platform.admin

    async def cancel(run: str) -> httpx.Response:
        return await admin.post(f"{lab.team}/evals/{run}/cancel")

    queued = await lab.start()
    for _ in range(2):
        assert (await cancel(queued["id"])).status_code == 200
    await lab.runner().work_once()
    assert lab.calls.total == 0
    seen = await lab.get(queued["id"])
    assert (seen["status"], seen["cells"][0]["skipped"]) == ("cancelled", 4)

    slow = await lab.start()

    async def some() -> bool:
        return await lab.done(slow["id"]) >= 1

    original = upstream.reply

    def drag() -> Response:
        time.sleep(0.15)
        return original()

    upstream.reply = drag
    task = asyncio.create_task(lab.runner(eval_concurrency=1).work_once())
    await eventually(some)
    assert (await cancel(slow["id"])).json()["cancel_requested"]
    assert await task
    seen = await lab.get(slow["id"])
    done = sum(cell["answered"] for cell in seen["cells"])
    assert (seen["status"], 1 <= done < 16) == ("cancelled", True)
    assert sum(cell["skipped"] for cell in seen["cells"]) == 16 - done
    assert all(cell["accuracy"] is None for cell in seen["cells"])

    ended = await lab.start(models=[LITE], prompt_versions=[1])
    upstream.reply = original
    await lab.runner().work_once()
    assert (await cancel(ended["id"])).status_code == 409


@pytest.mark.integration
async def test_repeating_a_request_starts_one_run(lab: Lab) -> None:
    plan = {
        "prompt": "judge",
        "prompt_versions": [1],
        "models": [OSS20],
        "dataset": "letters",
        "provider_mode": "real",
        "budget_inr": "5",
        "idempotency_key": "once",
    }

    async def send(**change: Any) -> httpx.Response:
        return await lab.platform.admin.post(f"{lab.team}/evals", json=plan | change)

    replies = await asyncio.gather(*[send() for _ in range(4)])
    assert sorted(r.status_code for r in replies) == [200, 200, 200, 201]
    assert len({r.json()["id"] for r in replies}) == 1
    assert (await send(models=[LITE])).status_code == 409
    assert (await send(budget_inr="6")).status_code == 409
    listed = await lab.platform.admin.get(f"{lab.team}/evals")
    assert len(listed.json()) == 1


@pytest.mark.integration
async def test_runs_that_are_refused(lab: Lab) -> None:
    """Paid calls need two deliberate choices: naming the mode, and a budget."""
    await lab.start(status=409, provider_mode="fixture")
    await lab.start(status=422, provider_mode=None)
    await lab.start(status=422, budget_inr=None)
    await lab.start(status=422, models=[OSS20, "unknown-model"])
    await lab.start(status=422, models=[OSS20, f"openai/{OSS20}"])
    await lab.start(status=422, prompt_versions=[1, 1])
    await lab.start(status=404, prompt_versions=[3])
    await lab.start(status=404, dataset="nothing")
    admin = lab.platform.admin
    odd = {"name": "odd", "labels": LABELS, "cases": [CASES[0] | {"variables": {}}]}
    assert (await admin.post(f"{lab.team}/datasets", json=odd)).status_code == 201
    refused = await lab.start(status=422, dataset="odd")
    assert "Case a does not fit version 1" in refused["detail"]
    alone = {"messages": [{"role": "system", "content": "{{q}}"}], "variables": {"q": {}}}
    await admin.post(f"{lab.team}/prompts/judge/versions", json=alone)
    assert "end with a user message" in (await lab.start(status=422, prompt_versions=[3]))["detail"]
    personal = odd | {"cases": [CASES[0] | {"variables": {"q": "a@example.com"}}]}
    assert (await admin.post(f"{lab.team}/datasets", json=personal)).status_code == 422
    assert (await admin.get(f"{lab.team}/evals")).json() == []


@pytest.mark.integration
async def test_datasets_get_versions_and_old_runs_keep_theirs(lab: Lab) -> None:
    run = await lab.start()
    body = {"name": "letters", "labels": LABELS, "cases": CASES[:1]}
    again = await lab.platform.admin.post(f"{lab.team}/datasets", json=body)
    assert again.json()["version"] == 2
    newest = (await lab.platform.admin.get(f"{lab.team}/datasets/letters")).json()
    first = (await lab.platform.admin.get(f"{lab.team}/datasets/letters?version=1")).json()
    assert (len(newest["cases"]), first["cases"]) == (1, CASES)
    seen = await lab.get(run["id"])
    assert (seen["dataset_version"], seen["cases_total"]) == (1, 16)


@pytest.mark.integration
async def test_runs_that_cannot_be_carried_out(lab: Lab, monkeypatch: pytest.MonkeyPatch) -> None:
    run = await lab.start()
    monkeypatch.setenv("TOMATO_PROVIDER_MODE", "fixture")
    await lab.runner().work_once()
    seen = await lab.get(run["id"])
    assert (seen["status"], seen["problem"]) == ("failed", "provider_mode_changed")
    monkeypatch.setenv("TOMATO_PROVIDER_MODE", "real")

    run = await lab.start()
    failing = lab.runner(eval_max_starts=2)

    async def broken(*_: Any) -> None:
        raise RuntimeError("no database")

    monkeypatch.setattr(failing, "_store", broken)
    for _ in range(2):
        with pytest.raises(ExceptionGroup):
            await failing.work_once()
    await failing.work_once()
    seen = await lab.get(run["id"])
    assert (seen["status"], seen["problem"]) == ("failed", "interrupted_too_often")
    assert lab.calls.now == 0


@pytest.mark.integration
async def test_teams_cannot_see_each_others_runs(lab: Lab) -> None:
    run = await lab.start()
    other, _ = await lab.platform.team()
    for path in ("", "/results", "/export"):
        reply = await lab.platform.admin.get(f"{other}/evals/{run['id']}{path}")
        assert reply.status_code == 404
