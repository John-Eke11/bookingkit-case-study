# Spreeblick forward planning

A FastAPI backend that plans next summer's pricing and channel mix for a small Berlin tour
operator, from last summer's actuals. It reads a seeded Supabase Postgres schema, decides
what to propose with a deterministic rules engine, uses models only to write and to check
prose, and applies approved changes behind an audit log.

The point of interest is the division of labour: **nothing a model says changes a number.**

## How a plan is produced

Two LangGraph graphs, either side of a deterministic rules engine.

```
engine/pipeline.build()      SQL + rules  ->  candidates, each already guardrail-checked
graphs/insights.py     read->check->ground ->  one grounded reading per (experience, metric)
graphs/recommend.py    plan->check->review ->  which candidates to propose, and why
engine/persist.finish()                   ->  plans, plan_insights, plan_items
```

```
insights:  read ──> check ──> ground ──> END    recommend:  plan ──> check ──> review ──> END
             ^        │          │                          ^        │          │
             └────────┴──────────┘ bounded retry            └────────┴──────────┘ rework
```

**No edge is chosen by a model.** Every branch is a comparison on graph state: did the
grounder pass, are retries left, did the deterministic checks find anything. Asking a model
"what next?" on each hop buys latency, spend and nondeterminism, and makes a bad run
impossible to explain — you cannot tell whether the data was wrong or the router had an off
day.

`check` is a node, not a tool the planner may call. The checks are free and reproducible,
so running them is not a decision worth delegating, and a model that can choose whether to
be checked is not checked. The reviewer only ever sees a plan that already survived them.

Each failure has one response, decided by its class rather than by a catch-all:

| Failure | Response |
|---|---|
| API error | stop. botocore already retried it (`standard` mode, 3 attempts, explicit timeouts), so this is the only retry layer |
| response does not fit the schema | re-read, told only that the format was wrong |
| a figure the reader lists is not in the bundle | re-read, naming the figure, with no model call |
| grounder or reviewer rejects the output | re-read or rework, with the offending phrase and the reason |
| a rework round fails | end `unresolved` with the last plan and its known problems |
| the first plan fails | raise; there is nothing to record |

Every status the recommend graph ends on is one `plan_runs.review_status` accepts, and
`run()` refuses any other rather than letting the database reject it.

Judges see the artifact, not the author's account of it. The grounder gets the source
values and the narrative, without the reader's reasoning or its list of figures. The
reviewer gets the plan without the planner's `reasoning` scratchpad. A rework round shows
the planner its previous plan alongside the problems, because the problems alone name text
it can no longer see.

### Layout

| Path | Holds |
|---|---|
| `engine/` | everything deterministic: rules, guardrails, precedence, the checks, persistence |
| `graphs/` | the two graphs, the Pydantic boundaries, the role-to-model bindings, telemetry |
| `prompts/` | one markdown file per role |
| `eval/` | labelled cases and their runners, which call the same graph bindings |

Telemetry is a callback (`graphs/telemetry.py`), so no node imports the recorder and no
business logic knows it is being measured. It never raises: cost telemetry must not fail
the thing it measures.

Every figure in a proposal is computed in SQL and checked against the operator's own limits
before any model sees it. A model selects among pre-validated candidates and explains the
choice; it cannot invent an action, alter a payload, or adjust a price. Those three are
checked deterministically on the way back out.

### The four layers of the rules engine

| Layer | What it does |
|---|---|
| 0 | Gate: compare this year's slot set against the baseline month's, so last year's numbers are only used where the shape still matches |
| 1 | Season baseline: apply the operator's own season map, month-wide and non-discretionary |
| 2 | Four performance rules: `quiet`, `underpriced`, `unexposed`, `dependent` |
| 3 | Precedence: `unexposed` > `dependent` > `underpriced` > `quiet` |

Caution is direction-aware scaling, not a separate rule set: a `conservative` experience has
its `min_*` thresholds multiplied by k and its `max_*` divided by it, so both move toward
caution rather than both moving up.

## Model routing

Two models across four roles. The light model writes, the strong one verifies, at both
stages.

| Role | Model | Calls per plan | Why |
|---|---|---|---|
| Reader | `qwen.qwen3-32b-v1:0` | 16 | strict JSON out, cheap and fast enough to fan out 8-wide |
| Grounder | `zai.glm-5` | 16+ | numeric and semantic comparison; must catch advice |
| Planner | `qwen.qwen3-32b-v1:0` | 1-2 | selection over a bounded candidate list |
| Reviewer | `zai.glm-5` | 1-2 | judging whether the planner's output is sound |

Models were chosen by measuring them, not by reputation. Bedrock, `us-east-1`, bound
through `ChatBedrockConverse` with `method="json_schema"` — not the library default, but the
only path all four roles share: Qwen3-32B returns `None` under `function_calling` because it
has no tool-calling support, and `json_mode` leaves the schema unenforced at the provider.

A reader's reading is only kept if the grounder passes it, with bounded retries that feed
the grounder's own reason back as feedback. Ungrounded readings are dropped, not shown.

Three findings worth recording, because they are the kind that benchmarks do not show:

- **Kimi K3 rejects the `temperature` field**, so every call is sampled. Six identical
  production-sized calls returned 4 valid JSON and 2 unparseable, all at
  `stopReason=end_turn`. It is not usable where output must parse.
- **DeepSeek V3.2 on Bedrock cannot do thinking and structured output together.** With
  `reasoning_effort: high` it returns a reasoning block and no text block at all, at 4k
  through 32k budgets. Every DeepSeek figure that beats GLM-5 is V3.2-*Thinking*, which is
  the configuration that cannot return an answer here.
- **An open mapping comes back empty.** Under strict `json_schema`, a `dict[str, float]`
  field yields `{}` and the figures are silently lost. A list of named values survives.
- **A free-text classification cannot be evaluated.** Left unconstrained, GLM-5 labelled the
  same defect `false_negative`, `insufficient_justification` and `logic_mismatch` across
  three runs. Every classification is a `Literal`.

## Evaluation

Component evals for what can be specified up front:

- `eval/grounding.json` — 28 labelled cases, including the ones that matter: "nearly half"
  against 0.31 fails, "about a third" against 0.34 passes, a correct figure that was never
  in the bundle fails, and advice fails.
- `eval/reviewer.json` — 9 labelled plans, two of them taken from bad drops seen in live
  runs, and one hedged plan that must pass. The ship gate requires catching every bad one.

```bash
python eval/run.py            # grounder: 28/28
python eval/run_reviewer.py   # reviewer: 9/9
python -m eval.gate            # both, 5 repeats, against eval/thresholds.json
pytest                        # all tests; -m "not db" for those that need nothing
```

The runners call the same `graphs/llm.py` bindings with the same schema and the same
payload transforms the graphs use. They did not always: the grounder eval once scored a
reasoning-first schema production never sent, and the reviewer eval once showed the judge
the planner's scratchpad. An eval that tests a neighbouring configuration measures nothing.

**Prompt edits are measured, not reviewed.** A rewrite of the grounder prompt made for
clarity dropped it from 28/28 to 25-26/28. The adopted version keeps the original wording
and changes only what was wrong (a rule about a removed feature, a missing injection line,
the reasoning instruction placed after the output format): 27, 27 and 28 over three runs.

**Known limit: a coherently argued bad drop.** The live miss was "high fill, so the quota cap
is not needed" on a candidate flagged for an 87% commissioned share. Replayed inside a real
plan, the reviewer caught it 5/5 when the plan's summary still described the cap, and
about 3 in 10 when the summary agreed with the drop. Telling the reviewer to treat the
summary as a claim (1/5), moving the summary after the items (2/5), dropping the summary
(2/5), and scoping the review to one experience (2/10) did not move it. A narrow yes/no
judge on the drop alone reached 5/10. None was adopted. The reliable guardrail for a drop
is the operator, so the approval UI should show dropped candidates with a way to restore
them.

### The eval gate

`python -m eval.gate` runs both evals five times, decides each case by majority, and
compares the voted results with `eval/thresholds.json`. A model at temperature 0 still
varies between calls; on the 2026-12-06 baseline the reviewer scored anywhere from 7 to 9 of
9 on identical input, so a single run can neither pass nor fail a change honestly.

| | accuracy | bad cases let through | sound cases rejected |
|---|---|---|---|
| grounder | at least 96% (27/28) | 0 | at most 1 |
| reviewer | at least 77% (7/9) | 0 outside `known_weak` | 0 |

`known_weak` names the three reviewer cases that pass only about half the time today
(`two-actions-against-each-other` 4/9, `drop-dependent-because-fill-is-high` 4/9,
`drop-justified-by-a-restatement` 7/9). They are reported on every run and count toward
accuracy, so losing all three fails the gate, but one bad draw does not. Every other case
must pass. Taking a case off the list raises the bar; adding one needs a measured reason.

The gate was checked against a deliberate regression: with the advice and invented-dimension
rules deleted from the grounder prompt it scored 24/28 and failed, naming the four cases
it waved through.

Where it runs:

- **pre-push hook** (`.githooks/pre-push`, enable with `git config core.hooksPath .githooks`):
  unit tests on every push, and the gate when prompts, graphs, evals, the engine or config
  changed. A failing gate blocks the push.
- **GitHub Actions** (`.github/workflows/ci.yml`): unit tests, then the gate, on every push.
  Needs `AWS_ACCESS_KEY_ID` and `AWS_SECRET_ACCESS_KEY` repository secrets.
- **Render** deploys `main` only after those checks pass (Auto-Deploy: *After CI checks
  pass*), so a change below threshold is never served.
- **Smoke check** (`.github/workflows/smoke.yml`, `scripts/smoke.py`): after CI passes on
  `main`, polls `/health` until the deployed commit matches, then reads the dashboard,
  goals and history once. It polls with a timeout rather than sleeping, because the free
  instance sleeps and a deploy takes minutes.

### Test layers

| Layer | Where | Needs |
|---|---|---|
| Unit: rules, guardrails, review checks, graph routing with the model stubbed | `test_engine`, `test_guardrails`, `test_review`, `test_graphs` | nothing |
| HTTP contract: status codes and error codes the frontend parses | `test_api` | partly the database |
| Database integration: fixture findings, perturbations, write round-trips | `test_fixture`, `test_perturbation`, `test_write_roundtrip` | the database, rolled back |
| Model behaviour | `eval/gate.py` | Bedrock |
| Deployed service | `scripts/smoke.py` | the live URL |

Guardrails are tested at, just inside and just outside each limit. That found a real
defect: the max-move check compared an unrounded float, so a move exactly at the limit
(EUR 10.00 to 10.10 against 1%) computed as 1.0000000000000009% and was refused with a
message showing two equal numbers. The move is now compared at the two decimals it is
reported in.

Revert restores only future dates, and "future" comes from `writes._now()` rather than the
database clock, so the round-trip tests pin it before the 2027 season. Without that they
would have started failing in June 2027, when every seeded date became past.

### Deterministic checks run before the model reviewer

Free, reproducible, and they cover the failures a model will not reliably notice:
completeness, invented selections, altered payloads, invented numerals, dropping a
non-discretionary candidate, a selection with no reasoning, and **a reasoning that cites no
figure at all**.

That last pair exists because every other check asked whether what the planner wrote was
*supported*, and none asked whether something was *missing* — which is how six runs passed
with a required date exclusion absent from all of them.

## The write path

Nothing is written until an operator decides.

```
POST /api/decisions       approve | edit | reject, recorded whether or not applied
POST /api/apply-plan      each item applied independently; refusals reported, not fatal
POST /api/revert-action   available at any time, future dates only
GET  /api/audit-log
```

Each write tool re-runs the guardrails against the values actually being written, so
neither an approval nor an operator edit bypasses a limit. `payload_before` is read inside
the transaction rather than taken from what the plan was generated against: if the
configuration moved under a plan, the item is refused and says so. The audit row is written
in the same transaction as the change, so there is no applied change without its log row.

A rejection requires one of seven fixed reason codes, because free text cannot be counted
and the reject-reason distribution per rule is how thresholds get tuned. `plan_items` is
simultaneously the control record and the training set.

Revert restores future dates only. Bookings already taken at a changed price stand, and the
response reports what was left alone rather than pretending otherwise.

Each action type is one command class in `engine/writes.py` holding both halves of the
change: `from_item` resolves the payload, `apply` writes it with its audit row, and `undo`
reverses it. `undo` works only from what `apply` recorded in that audit row: a quota change
logs the ids of the rows it inserted and its revert deletes exactly those, and a time move
logs which departure it moved. Apply and revert both dispatch through one registry,
`ACTIONS`, so a new action type is one class rather than three edits in three places.

This layout came from three bugs the earlier split had hidden, each now covered by a test
in `tests/test_write_roundtrip.py`: reverting a quota change on dates that already had one
violated a NOT NULL constraint; reverting one quota change deleted another change's rows on
the same dates; and reverting a time move rewrote every departure on the item, not the one
that moved. The round-trip tests apply and revert against the live schema inside a
transaction that is rolled back, so they leave nothing behind.

## Running it

```bash
python -m venv .venv && .venv/bin/pip install -r requirements.txt
cp .env.example .env        # DATABASE_URL, AWS credentials, ALLOWED_ORIGINS
uvicorn main:app --reload
```

`ALLOWED_ORIGINS` fails closed: unset means no browser origin is allowed. `/docs` has the
full surface.

## Operating it

Guardrails on spend and quality, all enforced in code and configured by environment:

| Guardrail | Default | What happens |
|---|---|---|
| `SPREEBLICK_MAX_PLAN_RUNS_PER_DAY` | 20 | runs started in the last 24 hours, all months together. Past it, `generate-plan` answers 429 `rate_limited` with `Retry-After`. Joining a run already in flight is free and never refused. `0` stops generation, which is the switch to pull if spend needs to stop without a deploy |
| `SPREEBLICK_MAX_RETRIES_PER_PLAN` | 8 | insight retries shared by all 16 bundles of one run. A bundle that wants a retry after it is spent stops ungrounded |
| `SPREEBLICK_MIN_GROUNDED_SHARE` | 0.75 | a run with fewer grounded insights, or one that ran out of retries, is saved with `quality.degraded = true` and its reasons |
| one live apply per plan item | | `apply-plan` takes a lock per plan, and a partial unique index on `audit_log` refuses a second live apply of an item; a duplicate is reported as `already_applied` |

Every run records `versions`: a 12-character hash of each role's prompt and each role's
model. A change in quality can be traced to the prompt or model change behind it.

Every model call, failed ones included, is a `model_calls` row; a failure carries its
error, such as `ClientError:ThrottlingException`. The evals do not write to it, so it
describes production only. `GET /api/ops/metrics?days=7` summarises runs by status with
their degraded count and grounded share, calls by role with error rate and p50/p95
latency, errors by kind, and the day's use of the run cap.

Schema changes live in `migrations/` and are applied with `psql -f`.

### Runbook

- **Runs are degraded.** `quality.reasons` says which: too few grounded insights, or the
  retry budget ran out. Compare `versions` with the last good run. A changed prompt hash
  points at the prompt (run `python -m eval.gate`); a changed model, or none, points at
  the model. `model_calls.error` shows whether calls failed or were merely rejected.
- **Calls are throttled or failing.** `/api/ops/metrics` `errors` groups them by kind.
  Throttling is a Bedrock quota ceiling, so retrying immediately does not help; lower
  `SPREEBLICK_MAX_PLAN_RUNS_PER_DAY` until it clears.
- **Spend needs to stop now.** Set `SPREEBLICK_MAX_PLAN_RUNS_PER_DAY=0` on Render. Reads,
  decisions, apply and revert keep working; only new runs are refused.
- **A bad change was applied.** `POST /api/revert-action` with the audit row from
  `GET /api/audit-log`. Future dates are restored; past ones stand and are reported.
- **A deploy is bad.** The smoke workflow fails when the new commit does not serve. Revert
  the commit on `main`, or roll back to the previous deploy from the Render dashboard.

## Measured cost and latency

Per plan: 16 reader calls plus retries, 16 grounder calls plus retries, 1-2 planner, 1-2
reviewer. Roughly 8-10 cents. End to end **95 seconds** through the API path, down from
127-147 on the hand-rolled client, dominated by the 16-way insight fan-out rather than by
the planner.

Field order carries a measurable cost. The grounder states its verdict first, which is
3.2x fewer output tokens than reasoning-first and changed exactly one case in 28.

Field order also decides correctness, and not always in the same direction. `reasoning`
comes first on the whole plan, so deliberation conditions the answer rather than
rationalising it. But on an individual item the `candidate_id` comes **first**: with
reasoning ahead of it, Qwen wrote prose and then attached an id to it, and in three runs it
cited another candidate's prices once and placed the same candidate in both `selected` and
`dropped` once. At item level the id is the subject the prose is about, so it has to be
committed before the prose. Both orderings are asserted in `tests/test_graphs.py`, because
field order is a design decision and not cosmetics.

## What is not here

No authentication — the service is unauthenticated by design for the demo and should not be
treated as deployable as-is. The `analyze` workflow's grounder and eval exist but the
endpoint is not mounted. Operator notes are seeded but unread: they drove date exclusions,
and neither candidate model honoured them reliably enough to ship, so they were removed
rather than left half-working. Bringing them back needs a check for omission rather than
support.
