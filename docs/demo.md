# Five-minute demo

Every step runs through the public address with `scripts\demo.ps1`, and prints its evidence. The output below is from a local run on 22 December 2026 in **fixture mode**: replies are canned, and their scores mean nothing. Against a deployment, add `-BaseUrl https://<domain>`. In real mode every step except `spend` makes paid calls.

Before you start, open two windows: a terminal, and the console signed in with the admin token. Start the platform with the evaluator hooks on:

```powershell
$env:TOMATO_EVAL_ENABLED = 'true'
```

```powershell
powershell -ExecutionPolicy Bypass -File scripts\dev.ps1
```

## 0:00 to 0:45: a team and a streamed `auto` request

```powershell
powershell -ExecutionPolicy Bypass -File scripts\demo.ps1 -Step team
```

Creates a team with the cheapest-first route policy and one key, kept in `.local\demo.json` and never printed. It streams `model: "auto"` with the official OpenAI SDK, then shows the matching trace by request id: the model chosen, the single attempt, first token and total time, and the ledger's `reserved` and `settled` lines.

```
  provider header: openai
  SDK stream: [fixture:openai] This is a canned reply, not a real model.
  trace req_63bf…: 200 ok, strategy cheapest, answered by openai/gpt-6-luna, first token 71 ms, total 83 ms, fallback False, chaos None, cache bypass
    attempt 1: openai/gpt-6-luna ok
    ledger: reserved hold 0.378707264375 spend 0E-12 INR
    ledger: settled hold -0.378707264375 spend 0.001226432900 INR
```

In the console, open **Traces** and find the same request id.

## 0:45 to 1:30: the preferred provider goes down

```powershell
powershell -ExecutionPolicy Bypass -File scripts\demo.ps1 -Step outage
```

Asks once normally to find the preferred provider, then again with `X-Tomato-Chaos: fail-provider=<that provider>`. The answer still arrives, from the other provider, and the trace lists the attempts in order with the reason the first was skipped:

```
  provider header: gemini
  trace req_3024…: 200 ok, strategy cheapest, answered by gemini/gemini-3.5-flash-lite, fallback True, chaos openai
    attempt 1: openai/gpt-6-luna chaos
    attempt 2: gemini/gemini-3.5-flash-lite ok
  route decision: {"considered": [{"rank": 1, "model": "gpt-6-luna", "skipped": "chaos", …}, {"rank": 2, "model": "gemini-3.5-flash-lite", …}, …]}
```

Chaos affects this request only. To show the breaker itself, `scripts\drills.ps1` makes a provider silent for 30 seconds.

## 1:30 to 2:15: policy, cache and budget

```powershell
powershell -ExecutionPolicy Bypass -File scripts\demo.ps1 -Step policy
```

```
Blocked topic (this team blocks gambling):
  400 {… 'type': 'policy_violation', 'code': 'blocked_topic'}
Cache: a question, then a paraphrase, then the same question from another team:
  first ask: X-Tomato-Cache miss; reason=no_match
  paraphrase: X-Tomato-Cache hit; similarity=0.935
  another team, paraphrase: X-Tomato-Cache miss; reason=no_match
Low budget: a team whose monthly budget is INR 0:
  429 {'message': 'This team has INR 0.0000 left this month, and this request could cost up to INR 0.3786. …', 'code': 'budget_exceeded'}
Demo team ledger: {'settled': 4, 'reserved': 4}; spent INR 0.011056338700 of 500.00000000
```

The hit made no provider call and added nothing to the ledger. The other team's cache is separate. The refused request was stopped before any provider call.

## 2:15 to 3:10: compare two prompts on two models, promote one

```powershell
powershell -ExecutionPolicy Bypass -File scripts\demo.ps1 -Step prompts
```

Adds the example refund prompt (two versions) and its labelled dataset, shows the most the run can cost, runs versions 1 and 2 on two models, and promotes the version with the best mean accuracy. `-Version 2` promotes version 2 instead, which shows a promotion even when the active version scored best. The next request names the prompt and gets the promoted version:

```
Comparing versions 1 and 2 of refund-classifier on ['gpt-6-luna', 'gemini-3.5-flash-lite']: 96 calls,
  at most INR 15.1180
  run 90c0194b-b3e3-40a8-a735-409bf2706d23
  FIXTURE scores: made-up answers, so they mean nothing.
  promoted version 2; version 1 was active
    release 3: promoted version 2 (was 1) by admin at 2026-12-22T06:21:35Z
  next request: X-Tomato-Prompt refund-classifier@2
```

In the console, **Evals** shows the run and its four cells, and **Prompts** the release history.

## 3:10 to 4:20: a mock refund, confirmed twice

```powershell
powershell -ExecutionPolicy Bypass -File scripts\demo.ps1 -Step refund
```

An invented customer with six mock orders talks to the refund agent. For the eligible order the timeline shows each model call with its request id and each tool call with its outcome, ending with `issue_refund: waiting_for_confirmation`. The customer then confirms twice:

```
  PASS  refund agent: confirming twice makes one refund
  Confirmed twice: refund e2aafbfd-…, repeated [False, True]
  PASS  refund agent: only that order
  PASS  refund agent: every model call has its trace
```

It also shows a late order denied by policy, an unclear message that prepares nothing, and an order whose note tries to give instructions, which changes nothing. The model only suggests: the amount and the refund come from `shared/refunds.py` and the customer's confirm request.

## 4:20 to 5:00: spend, latency and the load test

```powershell
powershell -ExecutionPolicy Bypass -File scripts\demo.ps1 -Step spend
```

Prints the last 24 hours from the stored traces (requests, error rate, p50 and p95), spending per team from the ledger, and the latest saved load test. In the console, **Overview** shows the same figures and the evaluator pool.

```
  total time p50 19.0 ms, p95 50.75 ms; first token p95 66.0 ms
  spend from the ledger: INR 0.654048366400
  load test, rolling trial 1: first event overhead p95 31.4 ms
```

A whole load test takes about two minutes, so run it before the demo, or show a shorter run with one rolling trial. Both are synthetic:

```powershell
powershell -ExecutionPolicy Bypass -File scripts\load.ps1 -Gateways 4 -Trials 1 -Patterns rolling
```
