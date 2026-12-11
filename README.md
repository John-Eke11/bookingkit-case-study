# Spreeblick forward planning

A FastAPI backend that helps a small Berlin tour operator plan next summer's prices and
sales channels, based on last summer's bookings.

Rules written in code decide what to propose. Language models only write and check the
explanations. Nothing changes until the operator approves it. Every change is logged, and
can be undone through the API or by deleting the plan.

**Every number in a proposed change comes from code, not a model.** Numbers the models quote
in their explanations are checked against the data.

## Project structure

```
main.py                     FastAPI app, error handling, /health

core/                       settings, database connection and locks, error types

api/                        HTTP endpoints, one file per screen
  dashboard.py  goals.py  history.py  experiences.py  profile.py
  plan.py                   start a plan and check on it
  apply.py                  apply approved changes and undo them
  feedback.py               decisions, ratings and the audit log
  manage.py                 an experience's details, prices and seats per channel
  schedule.py               appointment series and single appointments
  changelog.py              each planned appointment's changes and the bookings after each
  interest.py               interest in the coming-soon features
  ops.py                    operating metrics

metrics/sales.py            fill rate, revenue and RevPAS per slot and per experience
rules/                      decides what to propose, no models
workflows/                  the two LangGraph workflows: insights and recommend
llm/                        model calls on Bedrock, output schemas, call logging
prompts/                    one prompt file per role
guardrails/                 hard limits, and code checks on the planner's answer
actions/                    the changes the system can make, each with apply and undo
storage/plan_runs.py        tracks each plan run and saves the result

evals/                      model evals and the CI gate
tests/                      unit and database tests, same folders as the code
scripts/                    eval-gate trigger, seed reset, feedback export
```

## How a plan is made

1. **Rules** (`rules/`) read last year's sales and produce candidate changes. Each one is
   checked against the operator's limits before any model sees it.
2. **Insights** (`workflows/insights.py`): one model writes a short insight for each
   experience and metric, and a second model checks it against the real figures.
3. **Recommend** (`workflows/recommend.py`): one model picks which candidates to propose and
   explains why. Code checks the answer, then a second model reviews it.
4. The plan is saved (`storage/plan_runs.py`) and waits for the operator.

A plan covers one month of 2027, one plan per month, and can only start once every active
experience that ran that month last year has a goal. Goals are net revenue per available
seat. The planner weighs its proposals against each goal and writes a short goal note per
experience; the note never says whether the goal will be reached.

```
GET  /api/plan-months     each month that can be planned, and what's missing
POST /api/generate-plan   start a plan; 409 plan_exists or goals_missing when it can't
GET  /api/plan-run        how far a running plan has got
GET  /api/plan            one plan: analysis, proposals and each experience's goal
```

```
insights:   read ──> check ──> ground ──> done      recommend:  plan ──> check ──> review ──> done
              ^        │          │                               ^        │          │
              └────────┴──────────┘ retry                         └────────┴──────────┘ rework
```

Key design choices:

- **Code decides every step, never a model.** Each branch is a simple check: did it pass,
  are retries left, did the code checks find a problem.
- **Models can't change the numbers.** The planner only chooses from the candidates it's
  given. Code confirms it didn't invent a change, alter one, quote a figure that isn't in
  the data, or give a reason without citing a figure.
- **Written to the user.** Insights and plans say "you" and "your", in plain words. Code
  sends back any text that says "the operator" or uses an internal field or rule name.
- **Checkers judge the output, not the reasoning.** The checking models see the result
  without the writer's working notes.
- **Every failure has one clear response.** A rejected insight or plan goes back to its
  writer with its previous version and the problem to fix. An insight that still fails is
  dropped rather than shown.

### The rules

In the order they run:

| Layer | What it does |
|---|---|
| 0 | Only compare slots that exist in both years |
| 2 | Four rules: `quiet`, `underpriced`, `unexposed`, `dependent` |
| 3 | If several rules fire on one slot, keep one: `unexposed` > `dependent` > `underpriced` > `quiet` |
| 1 | Apply the operator's season price list to the slots no rule changed, unless the month already uses it or mixes price lists |

Each experience has a caution level (conservative, balanced, aggressive) that makes the
rules stricter or looser. It never loosens a hard limit.

## Models

| Role | Model | Job |
|---|---|---|
| Reader | Qwen3 32B | writes each insight |
| Grounder | GLM-5 | checks each insight against the data |
| Planner | Qwen3 32B | picks the proposals and explains them |
| Reviewer | GLM-5 | reviews the plan |

All run on Amazon Bedrock (`us-east-1`). The cheaper model writes and the stronger one
checks.

## Cost and speed

A plan reads 4 metrics for each experience, one per rule, so the 4 experiences give 16
insights. Each insight is written by the reader and checked by the grounder, then the
planner and reviewer run once each: about 34 model calls when nothing needs a retry. The
count grows with the number of experiences, and each retry adds a call or two (at most 8
retries per plan).

A plan for 4 experiences costs about 5–6 cents and takes about two minutes (100–130 seconds).
About 36 seconds of that is the rules and their data queries, 45–60 seconds the insights,
which run eight at a time, and the rest the planner and reviewer.

## Testing

### Model evals

- `evals/datasets/grounding.json`: 30 labelled insights the grounder must judge correctly.
- `evals/datasets/reviewer.json`: 10 labelled plans the reviewer must judge correctly.

```bash
python -m evals.grounder_eval   # grounder
python -m evals.reviewer_eval   # reviewer
python -m evals.gate            # both, 5 times, against evals/thresholds.json
pytest                          # all tests; -m "not db" skips database tests
```

The evals call the models through the same client and prompts as the app; their calls aren't
logged with the app's. `python -m scripts.export_feedback`
turns edits, rejections and thumbs-downs into eval candidates; someone reviews each one
before it joins an eval set.

Prompt changes are measured before they're kept. A clearer-sounding rewrite of the grounder
prompt scored worse, so only the wrong parts of the original were fixed.

### The eval gate

Models give slightly different answers each time, so the gate runs each eval five times and
takes the majority answer for each case.

| | Accuracy | Bad cases missed | Good cases rejected |
|---|---|---|---|
| Grounder | at least 29 of 30 | 0 | at most 1 |
| Reviewer | at least 8 of 10 | 0 | 0 |

Three reviewer cases are known to be weak (listed in `evals/thresholds.json`). They count
toward accuracy but not toward bad cases missed or good cases rejected.

The gate only runs when a change can affect the models' answers (the list is in
`scripts/model_changed.sh`); other changes run the tests only. It runs before every push
(`.githooks/pre-push`; turn on with `git config core.hooksPath .githooks`) and in GitHub
Actions. Render only deploys `main` after CI passes.

### Tests

Rules, guardrails and workflow logic are tested with the models stubbed. Database tests run
inside a transaction that's rolled back, so they leave no data behind.

## The business profile

```
GET   /api/profile        the business's details, its channels and the season of each month
PATCH /api/profile        edit details, switch channels on or off, set the season bands
```

An edit is all-or-nothing, and every failing field is named. Switching a channel off stops
plans moving seats to it.

## Managing an experience

```
GET   /api/experiences                     experiences by status: active, inactive or all
POST  /api/experiences                     add an experience with its prices and seats
PATCH /api/experiences/{id}/status         make an experience inactive, or active again
GET   /api/experiences/manage              details, price lists by season, and seats per channel
PATCH /api/experiences/manage              edit details, prices and seats per channel
```

- Experiences can't be deleted, only made inactive. Inactive experiences leave plans and
  goals; their past bookings stay.
- Prices can't go below the floor price, and seats per channel can't exceed capacity.
- Edits are logged as the user's own. A saved proposal that assumed the old prices or seats
  is refused when applied.

## Appointments

```
GET    /api/experiences/series     an experience's appointment series, described in words
POST   /api/experiences/series     add a series (once, daily, weekdays, every other week, nth weekday)
PATCH  /api/series/{id}            change a series from a date on
DELETE /api/series/{id}?from_date  delete a series from a date on
PATCH  /api/appointments/{id}      change one appointment's price list, start time or seats
DELETE /api/appointments/{id}      delete one appointment
```

Only future 2027 appointments can be changed. Booked appointments are never deleted or
moved.

## Approving and applying changes

```
GET    /api/plans           every saved plan, with how many proposals are decided and applied
DELETE /api/plans/{id}      undo the plan's applied changes, then erase it, its feedback and its audit log entries
POST   /api/decisions       approve, edit or reject each proposal
POST   /api/insights/rating thumbs up, or thumbs down with a reason
POST   /api/apply-plan      apply approved proposals; each succeeds or fails on its own
POST   /api/revert-action   undo a change (future dates only)
GET    /api/audit-log       decisions, ratings and changes, newest first, with filters
```

- An edit or rejection needs a reason; an approval doesn't.
- Every change is checked against the limits again when it's applied, and refused if the
  setup changed since the plan was made. Each change and its audit log entry are saved
  together.
- Undo only touches future dates and only restores what is still as the change left it.
- Each planned appointment has a change log, with the bookings made after each change.

## Features coming soon

The dashboard previews Analyze (AI insights on the dashboard) and Luke, the co-pilot.
Opening either is counted, and messages to Luke are kept, to decide what to build first.

```
POST /api/interest   {feature: analyze|luke, message?}   an open, or a message to Luke
GET  /api/interest   opens per feature, and every message to Luke
```

## Running it

```bash
python -m venv .venv && .venv/bin/pip install -r requirements.txt
cp .env.example .env        # DATABASE_URL, AWS credentials, ALLOWED_ORIGINS
uvicorn main:app --reload
```

`ALLOWED_ORIGINS` lists the frontend addresses allowed to call the API. The full API is at
`/docs`. To put the account back to its starting data:

```bash
.venv/bin/python -m scripts.reset_seed restore --yes
```

## Limits and monitoring

| Setting | Default | What it does |
|---|---|---|
| `SPREEBLICK_MAX_PLAN_RUNS_PER_DAY` | 20 | Plan runs allowed per 24 hours, then 429. 0 stops all runs. |
| `SPREEBLICK_MAX_RETRIES_PER_PLAN` | 8 | Insight retries shared across one plan run. |
| `SPREEBLICK_MIN_GROUNDED_SHARE` | 0.75 | Below this share of checked insights, the plan is flagged as lower confidence. |

Every model call is logged with tokens, time and errors. `GET /api/ops/metrics?days=7` shows
runs, error rates and response times.
