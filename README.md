# Spreeblick forward planning

A FastAPI backend that helps a small Berlin tour operator plan next summer's prices and
sales channels, based on last summer's bookings.

Rules written in code decide what to propose. Language models only write and check the
explanations. Nothing changes until the operator approves it, and every change is logged
and can be undone.

**No number in a proposal comes from a model.**

## Project structure

```
main.py                     FastAPI app, error handling, /health

core/                       shared setup
  config.py                 settings from environment variables
  db.py                     database connection, transactions, locks
  errors.py                 error types

api/                        HTTP endpoints, one file per screen
  dashboard.py  goals.py  history.py  experiences.py
  plan.py                   start a plan and check on it
  apply.py                  apply approved changes and undo them
  feedback.py               decisions and ratings, kept in order, and the audit log
  profile.py                the business's details, channels and season bands
  manage.py                 an experience's details, prices and seats per channel
  schedule.py               appointment series and single appointments
  changelog.py              each planned appointment's changes and the bookings after each
  ops.py                    operating metrics

metrics/
  sales.py                  fill rate, revenue and RevPAS per slot and per experience

rules/                      decides what to propose, no models
  comparable_slots.py       which slots can be compared with last year
  season.py                 the default price list for each season
  performance.py            the four performance rules
  precedence.py             one change per slot
  caution.py  rollup.py     risk level, and grouping slot findings per experience
  reallocation.py           which channel an unexposed finding moves seats to
  candidates.py             runs all of the above

workflows/                  the two LangGraph workflows
  insights.py               writes and checks one insight per metric
  insight_bundles.py        the figures each insight is based on
  recommend.py              picks which proposals to make, then reviews them
  planner_context.py        what the planner is allowed to see and cite

llm/                        calling the language models
  client.py                 one call per role on Bedrock
  prompts.py                loads prompts and records their versions
  schemas.py                the output format each model must follow
  telemetry.py              logs tokens, time and errors per call

prompts/                    one prompt file per role

guardrails/
  hard_limits.py            limits every change must stay within
  output_checks.py          code checks on the planner's answer

actions/                    the changes the system can make
  price_list.py  quota.py  move_time.py
  base.py  registry.py  revert.py

storage/
  plan_runs.py              tracks each plan run and saves the result

evals/                      model tests and the CI gate
tests/                      unit and database tests, same folders as the code
scripts/model_changed.sh    decides whether a change needs the eval gate
scripts/reset_seed.py       puts the account back to its starting data
scripts/export_feedback.py  writes her edits, rejections and thumbs-downs as eval candidates
scripts/seed/               the starting data it restores
```

## How a plan is made

1. **Rules** (`rules/`) read last year's sales and produce candidate changes. Each one is
   checked against the operator's limits before any model sees it.
2. **Insights** (`workflows/insights.py`): one model writes a short insight for each
   experience and metric, and a second model checks it against the real figures.
3. **Recommend** (`workflows/recommend.py`): one model picks which candidates to propose and
   explains why. Code checks the answer, then a second model reviews it.
4. The plan is saved (`storage/plan_runs.py`) and waits for the operator.

A plan is made for one month of 2027, once per month, and only when every active experience
that ran that month last year has a goal for it. Goals are net revenue per available seat.
The planner sees each goal beside what the experience made per available seat in the same
month last year, weighs its proposals against it, and writes a short goal note per
experience: the goal against last year, and which proposals work on it. The note never
says whether the goal will be reached. Each plan keeps the goals it was made against.

```
GET  /api/plan-months     each month that can be planned: its plan, experiences still
                          without a goal, and whether a new plan can be started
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
  the data, skip a required change, or give a reason without citing a figure.
- **Written to the operator.** Insights and plans speak to her as "you" and "your", in
  plain words, whole-number percentages and euro prices. Code sends back any text that
  calls her "the operator" or "the owner" or uses an internal field or rule name, replaces
  em dashes with commas, and calls a candidate a "proposal".
- **Checkers judge the output, not the reasoning.** The checking models see the result
  without the writer's working notes.
- **Every failure has one clear response.** A rejected insight or plan goes back to its
  writer with its previous version and the problem to fix, a bad format is retried, and an
  API error stops the run. If an insight still
  isn't confirmed, it's dropped rather than shown.

### The rules

| Step | What it does |
|---|---|
| 0 | Only compare slots that exist in both years |
| 1 | Apply the operator's season price list |
| 2 | Four rules: `quiet`, `underpriced`, `unexposed`, `dependent` |
| 3 | If several rules fire on one slot, keep one: `unexposed` > `dependent` > `underpriced` > `quiet` |

Each experience has a caution level (conservative, balanced, aggressive) that makes the
rules stricter or looser. It never loosens a hard limit. `GET /api/experiences/settings`
shows, for each threshold, the standard value, the operator's own value and the value a
plan uses after caution. Caution never raises a minimum share above 100%, so at conservative
a rule needing a high fill still fires on a sold-out departure.

`unexposed` moves 20% of capacity, rounded up, off an experience's only channel onto the
cheapest channel that is active, fully integrated and not yet used by that experience. If no
channel qualifies, the finding is listed as blocked rather than proposed.

## The business profile

```
GET   /api/profile        the business's details, its channels and the season of each month
PATCH /api/profile        edit details, switch channels on or off, set the season bands
```

- An edit is all-or-nothing: every field is checked first, and every failing field is named.
- Currency, time zone and the selling-since date can't be changed.
- Switching a channel off stops plans proposing it. Its allocated seats stay where they are,
  and a saved proposal that moves seats to it is refused as out of date.
- Season bands are set for all twelve months at once and change the next plan for every
  experience.
- Each changed group (details, channels, seasons) gets one audit log entry.

## Models

| Role | Model | Calls per plan | Job |
|---|---|---|---|
| Reader | Qwen3 32B | 16 | writes each insight |
| Grounder | GLM-5 | 16+ | checks each insight against the data |
| Planner | Qwen3 32B | 1–2 | picks the proposals |
| Reviewer | GLM-5 | 1–2 | reviews the plan |

All run on Amazon Bedrock (`us-east-1`). The cheaper model writes and the stronger one
checks. Models were picked by testing them on this task.

Things learned while testing:

- Kimi K3 can't turn off random sampling, so its JSON output sometimes fails to parse.
- DeepSeek V3.2 on Bedrock can't think and return structured output at the same time.
- Structured output loses open-ended key/value fields, so the schemas use lists instead.
- Free-text labels can't be measured, so every label is a fixed list of options.

## Testing

### Model evals

`python -m scripts.export_feedback` writes her edits, rejections and thumbs-downs, with
what she judged and why, to `evals/candidates/feedback.json` (not in git). They are
candidates: someone reads each one and decides what the system should have done before
it joins an eval set, so one person's preferences don't become the test by themselves.

- `evals/datasets/grounding.json`: 30 labelled insights the grounder must judge correctly.
- `evals/datasets/reviewer.json`: 8 labelled plans the reviewer must judge correctly.

```bash
python -m evals.grounder_eval   # grounder
python -m evals.reviewer_eval   # reviewer
python -m evals.gate            # both, 5 times, against evals/thresholds.json
pytest                          # all tests; -m "not db" skips database tests
```

The evals call the models exactly the way the app does.

Prompt changes are measured before they're kept. A clearer-sounding rewrite of the grounder
prompt scored worse (25–26 of 28), so only the wrong parts of the original were fixed.

**Known weakness:** the reviewer sometimes accepts a well-argued but wrong decision to drop a
proposal. Several prompt changes didn't fix it reliably. The approval screen should let the
operator see dropped proposals and bring them back.

### The eval gate

Models give slightly different answers each time, so the gate runs each eval five times and
takes the majority answer for each case.

| | Accuracy | Bad cases missed | Good cases rejected |
|---|---|---|---|
| Grounder | at least 29 of 30 | 0 | at most 1 |
| Reviewer | at least 6 of 8 | 0 | 0 |

Three reviewer cases that only pass about half the time are listed as `known_weak` in
`evals/thresholds.json`. They count toward accuracy but can't fail the gate on their own.

The gate only runs when a change can affect the models' answers: prompts, `llm/`, `evals/`,
`workflows/insights.py`, `workflows/recommend.py`, `core/config.py` (model IDs) or
`requirements.txt`. That list lives in `scripts/model_changed.sh`. Other changes run the
tests only.

Where the gate runs:

- **Before every push** (`.githooks/pre-push`): runs the tests, and the gate if needed.
  Turn it on with `git config core.hooksPath .githooks`.
- **GitHub Actions** (`.github/workflows/ci.yml`): the same, on every push. Needs the
  `AWS_ACCESS_KEY_ID` and `AWS_SECRET_ACCESS_KEY` repository secrets.
- **Render** only deploys `main` after CI passes.

### Tests

| What | Where | Needs |
|---|---|---|
| Rules, guardrails, workflow logic (models stubbed) | `tests/rules/`, `tests/guardrails/`, `tests/workflows/`, `tests/llm/` | nothing |
| API responses the frontend relies on | `tests/api/` | partly the database |
| Seeded data, apply and undo | `tests/rules/`, `tests/actions/`, `tests/storage/` | the database, rolled back after |
| Model quality | `evals/` | Bedrock |

Database tests run inside a transaction that's rolled back, so they leave no data behind.

## Managing an experience

```
GET   /api/experiences                     experiences by status: active, inactive or all
POST  /api/experiences                     add an experience with its prices and seats
PATCH /api/experiences/{id}/status         make an experience inactive, or active again
GET   /api/experiences/manage              details, price lists by season, and seats per channel
PATCH /api/experiences/manage              edit details, prices and seats per channel
```

- Experiences can't be deleted, only made inactive. An inactive experience leaves plans and
  goals, and a saved proposal for it is refused when applied. Its appointments, prices and
  seats stay as they are, and its past bookings stay on the dashboard and history, where
  each row carries the experience's status.
- A new experience needs all three price lists and at least one channel. It starts with no
  appointments and no history, and says so: plans won't propose changes for it until it has
  a season of bookings.

- An edit is all-or-nothing, like the profile: every failing field is named.
- An adult price can't go below the experience's floor price. A price list further from
  the standard list than the maximum price move is saved, with a note that plans won't
  propose it.
- Seats per channel can't add up to more than the experience's capacity; the rest show as
  unallocated. Seats a plan set on single appointments count too.
- A channel switched off keeps its seats but can't be given new ones.
- A new capacity applies to planned appointments still at the old one. Past appointments
  keep theirs.
- Edits are logged as hers, not a plan's, and the calendar lists them. A saved proposal
  that assumed the old prices or seats is refused when applied.
- Timezone, floor price, maximum move and caution are not edited here: the first is fixed,
  the rest are in the experience settings.

## Appointments

```
GET    /api/experiences/series     an experience's appointment series, described in words
POST   /api/experiences/series     add a series: once, daily, chosen weekdays, every other
                                   week, or the nth weekday of the month; end date optional
PATCH  /api/series/{id}            change a series from a date on
DELETE /api/series/{id}?from_date  delete a series from a date on
PATCH  /api/appointments/{id}      change one appointment's price list, start time or seats
DELETE /api/appointments/{id}      delete one appointment
```

- Only future appointments in 2027 can be added, changed or deleted. Appointments are
  created for June to August, the months plans cover, and only in operating months.
- A series edited from a date ends the day before and a new one takes over, so earlier
  appointments keep the old pattern.
- One appointment per experience and time: a series over existing appointments takes them
  over instead of adding copies.
- Booked appointments are never deleted or moved. Deleting removes the unbooked ones and
  says how many booked ones stay.
- New appointments get the season's price list and the experience's capacity, and sell
  through its standing seats.
- A weekday and time with no appointments last year has no bookings to compare with, so
  plans don't propose changes for it, and the response says so.
- Deleting appointments on an experience sold through GetYourGuide notes that GetYourGuide
  may keep showing them for a while.
- Changes to one appointment are logged as hers and show on the calendar as "changed by
  you". A saved proposal for a deleted appointment is refused when applied.

## Approving and applying changes

Nothing is written until the operator decides.

```
GET  /api/plans           every saved plan, with how many proposals are decided and applied
DELETE /api/plans/{id}    undo the plan's applied changes, then erase it, its run and
                          its audit log entries
POST /api/decisions       approve, edit or reject each proposal
POST /api/insights/rating thumbs up, or thumbs down with a reason, on one piece of analysis
POST /api/apply-plan      apply approved proposals, all or the ones named; each one
                          succeeds or fails on its own
POST /api/revert-action   undo a change (future dates only)
GET  /api/audit-log       her decisions, ratings and every change made, newest first;
                          filter by experience, plan, or group (decisions, ratings, changes)
```

- Every decision that changes something is kept, in order, so an item shows each edit and
  its reason. Deciding the same thing again records nothing.
- An approval needs no reason. An edit or rejection needs one from a fixed list, plus words
  when the reason is "other". So does a thumbs down.
- An edit sends only what she changed (another price list, a different cap, fewer seats).
  The server rebuilds the proposal from it and checks it against the limits when she saves.
- An applied item can't be decided again until its change is undone.
- Deleting a plan erases its decisions and ratings with it.

- Every change is checked against the limits again when it's applied, including edits.
- If the setup changed since the plan was made, that proposal is refused: a different
  price list on its dates, different prices on the lists involved, or different channel
  seats on the experience.
- Each change and its audit log entry are saved together.
- Undo only touches future dates. Bookings already made stay as they are. An undone
  change can be applied again.
- Undo only restores what is still as the change left it. Anything edited since stays,
  and the undo reports how much it left alone.
- The experience calendar shows, for each planned appointment, its seats per channel
  after any applied change, and every change in effect on it.
- Each planned appointment also has a change log: every change in order, newest first,
  marked as hers or as made through recommendations. Undoing a change is logged as her
  change back to the earlier setting, for the appointments it actually changed back.
  Edits to the whole experience show on the appointments they reach.
- Each confirmed booking is counted under the latest change made before it, by channel, so
  no booking counts twice. This shows what sold after a change, not that the change caused it.
- Plans are saved, so the operator can come back to one later and decide the rest.
- Each type of change lives in its own file under `actions/`, with its apply and undo side
  by side.

## Features coming soon

The dashboard previews two features that aren't built yet: Analyze (AI insights on the
dashboard) and Luke, the co-pilot. Opening either is counted, and what operators tell Luke
they want help with is kept, to decide what to build first.

```
POST /api/interest   {feature: analyze|luke, message?}   an open, or a message to Luke
GET  /api/interest   opens per feature, and every message to Luke
```

- Only Luke takes a message, up to 1,000 characters.
- At most 500 entries a day.

## Running it

```bash
python -m venv .venv && .venv/bin/pip install -r requirements.txt
cp .env.example .env        # DATABASE_URL, AWS credentials, ALLOWED_ORIGINS
uvicorn main:app --reload
```

`ALLOWED_ORIGINS` lists the frontend addresses allowed to call the API. If it's empty, none
are allowed. The full API is at `/docs`.

To put the account back to its starting data, for example after testing:

```bash
.venv/bin/python -m scripts.reset_seed restore --yes
```

It restores the business, channels, seasons, experiences, prices, seats, appointments, goals
and notes row for row, removes anything added since, and erases plans, plan runs and the
audit log. Past bookings are kept. `snapshot` saves the current data as the new start.

## Limits and monitoring

| Setting | Default | What it does |
|---|---|---|
| `SPREEBLICK_MAX_PLAN_RUNS_PER_DAY` | 20 | Plan runs allowed per 24 hours. Past it, the API returns 429. Set to 0 to stop all runs. |
| `SPREEBLICK_MAX_RETRIES_PER_PLAN` | 8 | Insight retries shared across one plan run. |
| `SPREEBLICK_MIN_GROUNDED_SHARE` | 0.75 | If fewer insights than this pass the check, the plan is flagged as lower confidence. |

- A plan item can only be applied once, unless it's undone first.
- Each plan run records which prompt and model versions produced it, and reports how far
  it has got (rules, insights done out of total, planning, saving) while it runs.
- Every model call is logged, failed ones included, with the error.
- `GET /api/ops/metrics?days=7` shows runs, error rates, response times and today's run count.

## Cost and speed

One plan makes about 34 model calls, costs roughly 8–10 cents, and takes about 95 seconds.
Most of that time is the 16 insights, which run in parallel.

## Not included

- **No login.** The API is open, which is fine for this demo but not for real use.
- **Operator notes aren't used.** Neither model followed them reliably, so they were taken
  out rather than left half-working.
