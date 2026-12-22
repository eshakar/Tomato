# A/B experiments

An experiment splits the requests for one prompt between two to four of its versions. Each variant is an existing, immutable prompt version, so an experiment changes which instructions the model gets and nothing else: routing, limits, guardrails and billing are the same as for any request.

## How a request gets a variant

A request takes part when it names a prompt without a version (`"tomato": {"prompt": "support-reply"}`) and that prompt has a running experiment. An explicit `version` is never overridden, and an eval run's own team is never in an experiment.

- **The unit** is the caller's team. With `"session"` in the `tomato` options (an opaque ID of 8 to 128 letters, digits or `_ . : -`), it is that session within the team. An email address or a sentence is refused.
- **Assignment** hashes the unit with the experiment's own random salt (HMAC-SHA256) into 10,000 buckets, split by the weights. The same unit always gets the same variant, two experiments split units independently, and the weights are kept to within about 1.5 points over 20,000 sessions ([tests](../python-tomato/tests/test_experiments.py)).
- **Pseudonymous:** the session is never stored or logged. Traces keep a 16-character pseudonym from the same salted hash, to count distinct units. Without the salt, which never leaves the database, a pseudonym cannot be traced back to a session.
- **The response** says `X-Tomato-Experiment: <experiment>=<variant>` beside `X-Tomato-Prompt: <name>@<version>`.

```python
client.chat.completions.create(
    model="auto", messages=[...], **use_prompt("support-reply", session="c8f2-41aa-session")
)
```

## The cache is split by variant

A variant's answers are cached under a scope that includes the experiment and the variant. Answers stored outside the experiment are never reused inside it, and one variant never answers another's question, so cache hits do not mix one variant's latency and cost into another's. Within a variant, the cache works as usual. Entries made outside experiments keep their scope, so starting an experiment does not empty the cache.

## Outcomes

- **Automatic:** errors, refusals by the platform, model refusals, answers cut off at the output limit, structured answers that stayed invalid, and finish reasons. These come from traces.
- **Reported by the caller:** `POST /v1/tomato/feedback` with the team's key and `{"request_id": "req_…", "outcome": "success" | "failure", "score": 0.0–1.0 (optional)}`. Only a request of the same team that an experiment assigned, in the last 30 days, can be reported on; any other ID gets 404 `request_not_found`. No text is accepted. A later report on the same request replaces the earlier one. A request's record takes a few seconds to arrive, so a report sent at once may need a retry. Reports have their own allowance at the key's rate, so they never use up chat requests.

## Starting, reading, rolling back

All under `/api/admin/teams/{team_id}/prompts/{name}/experiments`, and audited.

| Route | What it does |
|---|---|
| `POST ""` | Starts now: `{"name": "next-step", "variants": [{"name": "control", "version": 1, "weight": 50}, {"name": "next-step", "version": 2, "weight": 50}], "note": "…"}`. The first variant is the control. The prompt needs an active version, one experiment runs per prompt at a time, and a name is never reused |
| `GET ""`, `GET /{id}` | Experiments, newest first |
| `GET /{id}/report` | Per variant: exposures (requests and distinct units), ok, failed, refused and cancelled, error rate with a 95% Wilson interval, p50 and p95 latency, cache hits, finish reasons, spend from the ledger and cost per request and per reported success, reported success rate and mean score, and each variant against the control (Newcombe's 95% interval for the difference) |
| `POST /{id}/rollback` | Ends it now. Every gateway is told, and requests go back to the prompt's active version |

The split is fixed when an experiment starts: changing weights would move units between variants. A new split is a new experiment. To keep a winner, promote its version through the prompt registry as usual, then roll back.

## Demonstration

```powershell
powershell -ExecutionPolicy Bypass -File scripts\ab-demo.ps1 -BaseUrl http://127.0.0.1:8080
```

It makes a demo team and a prompt with two versions, caches version 1's answers outside any experiment, starts a 50/50 experiment, and sends 3 questions from each of 40 made-up sessions. It then reports a made-up outcome for every answer, prints the report, rolls back and checks that every session is back on version 1. It exits with an error if a session changed variant, if a control answer came from outside the experiment, or if anything is still in the experiment after the rollback. The demo team is deactivated at the end. Outcomes come from a fixed seed (control about 70%, the candidate about 85%), so the comparison shows the report working, not a real result.

## Limits

- There is no console screen yet. Experiments are started, read and rolled back through the admin API or the demo.
- Rollback is manual. Nothing rolls back on its own when a variant's error rate rises.
- Exposures and the variant of each charge come from traces. A trace lost in an outage is missing from the report, with its cost. Traces are kept for `TOMATO_TRACE_RETENTION_DAYS` (30 by default), and so are reports.
- The report gives intervals, not a decision. Fewer than 30 reports in a variant are flagged as too few to compare. Looking at the report repeatedly and stopping when it looks good overstates the difference.
- The salt makes pseudonyms one-way only for those who cannot read the database. Someone with the salt and a guessable session ID could recompute a pseudonym.
