# semantic-sql-agent

A text-to-SQL agent over a messy payments warehouse, with a semantic layer, a
tool loop that repairs its own broken SQL, a stopping condition, and an eval
harness that buckets failures by cause.

It is a small, honest version of what a product like Snowflake Cortex Analyst
does. The interesting parts are not the SQL. They are the loop, the stop
condition, and the evals.

## Run it

```bash
pip install -r requirements.txt
python data/seed.py                 # build the warehouse
python run.py --demo                # offline, no API key, shows the repair loop
python evals/run_evals.py --scripted   # offline, proves the scorer end to end
for t in tests/test_*.py; do python $t; done   # loop, guard and scorer tests
```

With a key:

```bash
export ANTHROPIC_API_KEY=sk-ant-...
python run.py "What is the chargeback rate for high risk merchants?"
python evals/run_evals.py
```

## Chat app

A browser chat over the same agent. It remembers the conversation, so you can
ask a follow-up after an answer.

**Setup, once:**

```bash
python -m venv .venv
.venv/bin/pip install -r requirements.txt
.venv/bin/python data/seed.py       # builds data/payments.duckdb
cp .env.example .env                # then put your ANTHROPIC_API_KEY in it
```

**Run it:**

```bash
BACKEND=duckdb .venv/bin/streamlit run app.py
```

It opens at http://localhost:8501. Stop it with Ctrl+C. Without
`BACKEND=duckdb` it connects to Snowflake instead, see
[SNOWFLAKE.md](SNOWFLAKE.md).

**Using it:**

- Under each answer, **How this was answered** shows the definitions used and
  the SQL behind the number. A ranking or breakdown appears as a table built
  straight from the query's rows. Schema lookups and repaired queries stay in
  the trace.
- Off-topic, privacy and "change the data" requests get a fixed reply from the
  guard without running the agent. Every question has a 60-second limit.
- The sidebar lists the business terms the agent knows.
- **Clear conversation** starts fresh.
- Each conversation is saved as one trace, `traces/chat-<id>.jsonl`. Read it
  with `python evals/show_trace.py chat`.

**Questions to try:**

Simple counts:

- How many transactions failed?
- How many merchants have never been risk assessed?
- What is the average settled transaction amount in dollars?

Business terms, which the agent looks up in the semantic layer before writing
SQL:

- How many active merchants are there?
- What is the overall chargeback rate?
- Of the disputes that have been resolved, what share did we lose?
- What is our take rate on payouts?

Follow-ups, asked one after another in the same chat:

1. What is the chargeback rate for high risk merchants?
2. How does that compare to low risk ones?
3. Which high risk merchant has the most disputes?

1. What is the total settled volume in dollars?
2. Break that down by card brand.
3. What share of it was card not present?

A question it should decline, because there is no refunds data:

- What was our total refund amount last quarter?

## What is here

See [ARCHITECTURE.md](ARCHITECTURE.md) for diagrams of the whole flow, and
[SNOWFLAKE.md](SNOWFLAKE.md) for running the same agent against Snowflake and
why that is worth doing.

```
data/seed.py              builds a deliberately messy DuckDB warehouse
data/semantic_layer.yaml  business term definitions   <- the important file
agent/tools.py            four tools, typed schemas, read-only guard
agent/loop.py             the agent loop, with step and time limits
agent/guard.py            input check before the agent, grounding check after
agent/llm.py              Anthropic adapter + offline scripted adapter
agent/trace.py            per-run JSONL traces
app.py                    Streamlit chat
evals/golden.yaml         17 cases with ground-truth SQL, 8 of them traps
evals/run_evals.py        fact-based scoring, failure buckets, repeats, cost
evals/history.jsonl       one line per full eval run: model, commit, score, cost
tests/                    offline tests for the loop, the guard and the scorer
Dockerfile                the chat app in a container
```

## The four tools

| tool | why it exists |
|---|---|
| `list_tables` | orientation, with the grain of each table |
| `get_schema` | columns plus the notes that carry the traps |
| `lookup_term` | resolves business terms against the semantic layer |
| `run_sql` | read-only SELECT, returns rows **or the error text** |

`run_sql` returning errors instead of raising is the design decision that makes
the repair loop possible. A tool error is information the model needs, not a
crash.

## The messy part is on purpose

The warehouse looks like a real one that nobody cleaned up:

- `status` holds `SETTLED`, `settled` and `Settled`, so `status = 'settled'`
  silently undercounts by two thirds
- amounts are in **cents**, in a column called `txn_amt_cents`
- dates are stored as **text**, not `DATE`
- `risk_tier` is `NULL` for merchants never assessed, which is not the same as
  low risk
- `closed_dt IS NULL` is the only marker of an active merchant
- there is no category **name** anywhere, only an MCC integer

None of that is guessable. That is the argument for the semantic layer.

## The semantic layer

`data/semantic_layer.yaml` defines the terms that do not exist as columns:
*active merchant*, *settled volume*, *chargeback rate*, *dispute loss rate*,
*net payout*, *take rate*, *high risk merchant*.

Each has a definition in prose and a SQL hint. Without the file, a model has to
invent a definition, and it will invent a different one each run. With it, the
definition is versioned, reviewable by whoever owns the metric, and identical
every time. This is the part that makes it an engineering artifact rather than
a prompt.

## The loop

Each step the model picks tools, reads the results, decides what is next.
Three things matter:

1. **Repair.** When `run_sql` fails, the error text comes back as a tool
   result. The model reads it and fixes the query. `python run.py --demo`
   walks through exactly this: a query against a column that does not exist,
   the binder error, then the corrected query.
2. **Stopping.** A 60-second limit per question (`TIME_LIMIT_S`), a step cap
   of 12 as a runaway guard, and an explicit instruction to say it cannot
   answer rather than invent one. Every way a run ends is recorded as its own
   `stop_reason` (`answered`, `gave_up`, `declined`, `ungrounded`,
   `max_steps`, `timeout`, `error`), because each needs a different fix. A
   timeout or error never raises: the chat history is closed cleanly so the
   next question still works.
3. **Tracing.** Every model turn and tool call is written to
   `traces/*.jsonl`. You cannot debug an agent without this, and the eval set
   gets built out of real traces later.

## Evals

Scoring is **fact-based**: every number the case's truth SQL returns must
appear in the agent's answer, or in its last query's rows, within a 2%
tolerance. "1.86%", "0.0186" and a result with extra columns all match a truth
of 1.858. The first scorer compared the last query's rows exactly, and failed
correct answers for their shape (see NOTES.md, Findings 1 and 2). Truth is
stored as SQL rather than as a number, so the expected answers recompute
whenever the warehouse is reseeded.

The aggregate score is the least useful number in the output. The buckets are
the point:

| bucket | meaning | what it tells you to fix |
|---|---|---|
| `semantic_miss` | wrong, and never looked up a term it needed | the semantic layer, or the instruction to use it |
| `wrong_answer` | answered, but an expected number is missing or off | the term definition, or the schema notes |
| `missing_caveat` | right number, left out a caveat the case requires | the prompt |
| `no_answer` | hit the step cap, the time limit, or an error | the loop, or why it wasted steps |
| `bad_refusal` | declined something answerable | too cautious |
| `guard_blocked` | the input guard declined something answerable | the guard's `scope` |
| `missed_refusal` | invented an answer to an unanswerable question | too confident |

Eight of the seventeen cases are **traps**: answerable the obvious wrong way.
Total settled volume is wrong if failed transactions slip in. Active merchants
is wrong if churned ones are counted. Chargeback rate is wrong if the
denominator is all transactions instead of settled ones. An agent that skips
`lookup_term` should score near zero on the traps and near perfect on the rest,
and the bucket split will say so.

There is also one case with no answer at all: there is no refunds table. The
correct behaviour is to decline. An agent with no way to decline is an agent
that hallucinates.

`tests/test_evals.py` feeds the scorer known-good and known-bad answers and
asserts each lands in the right bucket, because a scorer that has only ever
seen passing runs has not been tested.

Useful flags:

```bash
python evals/run_evals.py --repeat 3     # ask everything 3x: which cases are flaky?
python evals/run_evals.py --no-guard     # measure what the input guard costs
python evals/run_evals.py --history      # accuracy, latency and cost over time
```

Every full run appends a line to `evals/history.jsonl` with the model, the git
commit, the score, the buckets and the cost, so runs can't get mixed up.

## Guardrails

Three layers, none of which depends on the agent obeying its own prompt:

1. **Input check** (`agent/guard.py`). One fast, cheap Haiku call classifies
   each question as `answer`, `capabilities`, `off_topic`, `privacy` or
   `unsafe`. Anything but `answer` gets a fixed reply without running the
   agent. What counts as on topic is the semantic layer's `scope`, so the
   guard follows the dataset. It fails **open**: if the check errors, the
   question goes to the agent, because blocking everything during an API blip
   is worse.
2. **Grounding check.** Plain code after the agent: an answer with two or more
   statistics when no query in the conversation returned data came from the
   model's memory, so it is withheld.
3. **Tool layer.** `run_sql` rejects anything other than a read, and DuckDB is
   opened `read_only=True` so the regex is not the only line of defence.
   Results are capped at 50 rows so a wide query cannot blow the context
   window.

## Where this is going

### Why change datasets

The payments warehouse was built by me, so I knew every trap before the agent
did. A semantic layer written by the person who planted the traps proves the
plumbing works, not that the approach does. The next step is data I didn't
design, at a scale and shape I don't control.

That data is **Wanderbricks** (`samples.wanderbricks`), a sample dataset that
ships with Databricks: a simulated travel booking platform with users, hosts,
properties, destinations, bookings, payments, reviews, clickstream, page views
and support logs. It also moves the agent from a local DuckDB file onto a
platform where the data actually lives, which is the point: Snowflake or
Databricks, the warehouse is just where the data is, and the agent shouldn't
care.

### The use case: a travel agency

One story, three jobs, each grounded in the same bookings data:

| agent | the question it answers | data | outside the warehouse |
|---|---|---|---|
| **Customer insights** | Who are our travellers, where do they book, how do they rate their stays? | users, bookings, properties, destinations, reviews | none |
| **Supply** | Where is demand outrunning what we list, and what should we add there? | clickstream searches and page views vs. properties and bookings | Airbnb MCP: what's already on the market there |
| **Recommendations** | Where should this traveller go next, and where should they stay? | the traveller's bookings, ratings and searches | Google Maps MCP: places, routes and weather |

The first is the current agent pointed at new data. The other two need the
warehouse **and** the outside world, which is where MCP comes in: the warehouse
knows our bookings, not what's near a destination or what competitors list.

Later the same system faces the travellers themselves: sign in and ask "when is
my next trip?" or "where should I go next?". That's a different problem,
because a traveller must only ever see their own rows.

### The order, and why

1. **One backend, then one agent, measured.** Databricks backend, then a
   semantic layer and golden set for Wanderbricks. The eval score will drop
   compared with payments. The drop, and which buckets it lands in, is the
   first real result.
2. **External tools.** Connect the Maps and Airbnb MCP servers to the same
   loop, with the same trace, time limit and grounding check as the SQL tools.
3. **Specialists only if one agent falls short.** Before splitting into three
   agents and a coordinator, run one agent with every tool on the same
   questions. Multi-agent adds latency, cost and new ways to fail; it has to
   earn its place in the eval numbers, not the diagram.
4. **Production.** An API between the UI and the agent, a session store,
   sign-in and rate limits, and observability across many questions rather
   than one trace at a time.

### What production changes

- **Personal data.** `users` and `hosts` hold names and emails. The guard
  already declines privacy questions, but the real control is column masks in
  Unity Catalog, so the agent never sees what it shouldn't return.
- **Traveller access.** Row filters enforced by the database, not the prompt.
  Whatever SQL the model writes, it can only read the signed-in traveller's
  rows.
- **Outside servers are dependencies.** A slow or failing MCP server must not
  sink the question. The Airbnb server scrapes the public site with no API
  agreement, so it stays a local demo, off by default, and never deployed.
- **Evals that stay repeatable.** External calls get recorded for the golden
  set, so a weather change doesn't look like a regression.

### Tracked as issues

| step | issues |
|---|---|
| Databricks backend | [#7](https://github.com/narayave/semantic-sql-agent/issues/7) shared tool code, [#14](https://github.com/narayave/semantic-sql-agent/issues/14) |
| Customer insights agent | [#15](https://github.com/narayave/semantic-sql-agent/issues/15) |
| External MCP servers | [#17](https://github.com/narayave/semantic-sql-agent/issues/17) |
| Supply and recommendation agents | [#23](https://github.com/narayave/semantic-sql-agent/issues/23), [#24](https://github.com/narayave/semantic-sql-agent/issues/24) |
| Coordinator | [#18](https://github.com/narayave/semantic-sql-agent/issues/18), with [#16](https://github.com/narayave/semantic-sql-agent/issues/16) to expose the tools over MCP |
| Production | [#19](https://github.com/narayave/semantic-sql-agent/issues/19) API, [#20](https://github.com/narayave/semantic-sql-agent/issues/20) sessions, [#21](https://github.com/narayave/semantic-sql-agent/issues/21) auth and PII, [#22](https://github.com/narayave/semantic-sql-agent/issues/22) observability |
| Travellers chat about their own bookings | [#25](https://github.com/narayave/semantic-sql-agent/issues/25) |

Smaller ideas, not yet scheduled: an LLM-as-judge for the prose answer,
calibrated against my own labels, and running the evals in CI so a prompt
change that drops the score fails the build.
