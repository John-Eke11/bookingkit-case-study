# Spreeblick forward planning

A FastAPI backend that plans next summer's pricing and channel mix for a small Berlin tour
operator, from last summer's actuals. It reads a seeded Supabase Postgres schema, decides
what to propose with a deterministic rules engine, uses models only to write and to check
prose, and applies approved changes behind an audit log.

The point of interest is the division of labour: **nothing a model says changes a number.**

## How a plan is produced

```
pipeline.build()    SQL + rules engine   ->  candidates, each already guardrail-checked
insights.build()    reader -> grounder   ->  one grounded reading per (experience, metric)
planner.run()       planner -> review    ->  which candidates to propose, and why
persist.finish()                         ->  plans, plan_insights, plan_items
```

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

Models were chosen by measuring them, not by reputation. Bedrock, `us-east-1`.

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
- **A reasoning model returns two content blocks.** Select the text block by searching for
  it, never by index.

## Evaluation

Component evals for what can be specified up front:

- `eval/grounding.json` — 28 labelled cases, including the ones that matter: "nearly half"
  against 0.31 fails, "about a third" against 0.34 passes, a correct figure that was never
  in the bundle fails, and advice fails.
- `eval/reviewer.json` — 5 labelled plans. The ship gate requires catching every bad one.

```bash
python eval/run.py            # grounder
python eval/run_reviewer.py   # reviewer
pytest                        # 96 tests, no models
```

Known soft spot: `drop-justified-by-a-restatement` is caught in about 5 of 6 runs even at
`temperature: 0`. It asks whether a cited figure is a *consequence* of the finding it is
being used against, which is the one check no deterministic rule can replace.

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

## Running it

```bash
python -m venv .venv && .venv/bin/pip install -r requirements.txt
cp .env.example .env        # DATABASE_URL, AWS credentials, ALLOWED_ORIGINS
uvicorn main:app --reload
```

`ALLOWED_ORIGINS` fails closed: unset means no browser origin is allowed. `/docs` has the
full surface.

## Measured cost and latency

Per plan: ~104 reader calls and ~104 grounder calls across retries, 1-2 planner, 1-2
reviewer. Roughly 8-10 cents. End to end 127-147 seconds, dominated by the 16-way insight
fan-out rather than by the planner.

## What is not here

No authentication — the service is unauthenticated by design for the demo and should not be
treated as deployable as-is. No CI. The `analyze` workflow's grounder and eval exist but the
endpoint is not mounted. Operator notes are seeded but unread: they drove date exclusions,
and neither candidate model honoured them reliably enough to ship, so they were removed
rather than left half-working. Bringing them back needs a check for omission rather than
support.
