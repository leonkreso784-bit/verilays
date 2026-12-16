<img width="2256" height="382" alt="cover-company_1" src="https://github.com/user-attachments/assets/ae9509c8-b8d8-4608-b3df-6971618f8da5" />

# Verilays

An agent's "done" is a self-report. Verilays is an open-source tool that checks your database to see if what the agent claimed actually happened.

![The agent said ok four times. The database has no row, the wrong time, two rows, and a row that moved. Verilays marks each one.](https://raw.githubusercontent.com/yinoni/verilays/main/docs/assets/demo.gif)

**Try it in about a minute.** You need only Docker:

```
git clone https://github.com/yinoni/verilays && cd verilays
docker compose run --build --rm demo
```

**Add it to your agent:**

```
pip install verilays
```

[Run it on your servers](#run-it-on-your-servers) · [Use it on your agent](#use-it-on-your-agent) · [Check your agent's last 7 days](#check-your-agents-last-7-days) · [How it works](#how-it-works) · [Statuses](#statuses) · [What's next](#whats-next) · [Demo](#demo)

Your agent tells a customer "you're booked for Tuesday at 10:00". The tool returned success, the trace looks fine, and nothing reached the database. Or it landed at 11:00. Or it landed twice. Verilays records what each tool claimed, reads the record back from your own database, and tells you which of these happened.

```
                verified  mismatch  missing  failed  ambiguous
create_booking         4         1        1       1          1

Needs attention
e54edf4d  missing      room=noop start_time=10:00  not found after 0:00:40
75a021a2  mismatch     room=wrong start_time=10:00  start_time: expected 10:00, got 11:00:00
6b909e47  duplicate    room=dup start_time=10:00  duplicate of 1a88226b, 0s later
496a4779  ambiguous    room=overwritten start_time=10:00  changed after verified: start_time 10:00 → 12:00:00
970b8ac4  failed       room=raises start_time=10:00  RuntimeError('booking API down')
```

That's real output from the [demo](#demo).

## Run it on your servers

Two containers: a Postgres for the action store, and the worker. Download the compose file and `.env` into a new folder, so nothing of yours is overwritten:

```
mkdir verilays && cd verilays
curl -O https://raw.githubusercontent.com/yinoni/verilays/main/deploy/docker-compose.yml
curl -o .env https://raw.githubusercontent.com/yinoni/verilays/main/.env.example
```

In `.env`, set `VERILAYS_POSTGRES` to the database your tools write to:

```
VERILAYS_POSTGRES=postgresql://readonly:password@your-db-host:5432/shop
```

If your agent already has the URL in a variable such as `DATABASE_URL`, pass its name, `env_var="DATABASE_URL"` (not `os.environ["DATABASE_URL"]`), to `action.postgres` and give the worker that variable instead. Only the variable's name is saved, never the URL. The worker still opens it read-only. A SQLAlchemy URL such as `postgresql+psycopg://…` works as is. If it writes to several databases, name each with `instance="crm"`, and the worker reads `VERILAYS_POSTGRES_CRM`. The old names `url_env=` and `db=` still work.

Start it, and check the worker can read the store:

```
docker compose up -d
docker compose exec verilays-worker verilays report
```

The worker runs `ghcr.io/yinoni/verilays:latest`. In production, pin a version, like `:v0.0.9`, in the file. To upgrade: `docker compose pull && docker compose up -d`.

To use a Postgres you already run as the store, drop the `postgres` service and point both the worker and your agent at it. Inside the container, `localhost` is the container itself: a database on the host is `host.docker.internal` (on Linux, also add `extra_hosts: ["host.docker.internal:host-gateway"]` to the worker).

With a custom `verify=` check, the worker needs your code and its packages, so run it next to your agent instead of in this container. See [Not Postgres or MySQL?](#not-postgres-or-mysql).

Or skip the worker container and run the worker inside your agent: `verilays.init(dsn, worker_every=10)` checks pending actions every 10 seconds in a background thread. Checks then run only while the agent does; an action recorded just before it stops is checked when it starts again. Every process that calls `init` with `worker_every` runs a worker, including a script or test that imports your agent. That's safe, since two workers never check the same action, just extra work. Its verdicts are logged to the `verilays` logger, on stderr unless your app set up logging.

## Use it on your agent

**Let your coding agent do it.** Add the skill, then ask Claude Code, Cursor or Codex to add Verilays to your agent:

```
npx skills add yinoni/verilays
```

Or, after `pip install verilays`, run `verilays skill` in your project. It copies the skill to `.agents/skills/verilays`, where Codex, Cursor and most agents look. Claude Code reads only `.claude/skills`, so for Claude Code run `verilays skill --claude`.

Or by hand, with the store and worker [running](#run-it-on-your-servers):

**1. Install it** in your agent:

```
pip install verilays
```

**2. Tell your agent where the store is.** In your agent's environment:

```
VERILAYS_DSN=postgresql://verilays:verilays@localhost:5433/verilays
```

Use the server's host instead of `localhost` when the agent runs on another machine.

**3. Wrap the tool.** For a tool that inserts into a Postgres table:

```python
import os
import verilays

verilays.init(os.environ["VERILAYS_DSN"])

@verilays.action.postgres(table="orders", lookup_field="id",
                          fields_to_compare=["customer", "amount"], deadline="2m")
def create_order(customer, amount):
    ...
    return {"id": new_id}
```

For a MySQL table, the same shape with `action.mysql`, and the worker reads its connection URL from `VERILAYS_MYSQL` (or `VERILAYS_MYSQL_CRM` when you pass `instance="crm"`, or your own variable's name with `env_var=`; the old names `db=` and `url_env=` still work):

```python
@verilays.action.mysql(table="orders", lookup_field="id",
                       fields_to_compare=["customer", "amount"], deadline="2m")
def create_order(customer, amount):
    ...
    return {"id": new_id}
```

For a MongoDB collection, the same shape with `action.mongodb`, and the worker reads its connection URL from `VERILAYS_MONGODB` (or `VERILAYS_MONGODB_CRM` when you pass `instance="crm"`, or your own variable's name with `env_var=`; the old names `db=` and `url_env=` still work). The URL names the database, as in `mongodb://readonly:password@host:27017/shop`:

```python
@verilays.action.mongodb(collection="orders", lookup_field={"_id": "order_id"},
                         fields_to_compare=["customer", "amount"], deadline="2m")
def create_order(customer, amount):
    ...
    return {"order_id": str(new_id)}
```

A hex string matches an `ObjectId` `_id`. Only the compared fields are read back, so the rest of the document never reaches the action store. The worker only reads; give it a read-only user (MongoDB's built-in `read` role) so it can't write even if it tried. `exists=False` checks a delete tool, verified once the document is gone.

For a Google Calendar event, use `action.google_calendar`:

```python
@verilays.action.google_calendar(fields_to_compare=["start", "attendee_email"], deadline="2m")
def book_meeting(start, attendee_email):
    ...
```

Give the worker `VERILAYS_GOOGLE_CALENDAR` (the calendar's id) and `GOOGLE_APPLICATION_CREDENTIALS` (a service account's key file; in Docker, mount it into the worker). Share the calendar with that service account. Verilays asks Google for read-only access. Booking into more than one calendar? `instance="support"` reads `VERILAYS_GOOGLE_CALENDAR_SUPPORT`. If the id is already in a variable such as `SALES_CALENDAR_ID`, pass its name, `env_var="SALES_CALENDAR_ID"`, and give the worker that variable instead. Upgrade the worker together with the agent: an older worker can't read the Calendar checks this version saves. The old name `calendar=` still works. `start` needs a timezone, such as `2026-12-01T09:00:00+02:00`. Without an event id, a booking at the wrong time reads as `missing`; to get `mismatch` with the diff, return `{"event_id": ...}` and add `lookup_field="event_id"`.

For a Stripe charge, use `action.stripe`:

```python
@verilays.action.stripe(lookup_field="payment_intent_id",
                        fields_to_compare=["amount", "currency", "customer"], deadline="2m")
def charge_customer(amount, currency, customer):
    ...
    return {"payment_intent_id": intent.id}
```

Give the worker `VERILAYS_STRIPE`: a restricted Stripe key scoped to PaymentIntents: Read, so the worker can read payments back but never move money. Charging more than one Stripe account? `instance="eu"` reads `VERILAYS_STRIPE_EU`. If the key is already in a variable such as `STRIPE_RESTRICTED_KEY`, pass its name, `env_var="STRIPE_RESTRICTED_KEY"`, and give the worker that variable instead; only the name is saved, never the key. Upgrade the worker together with the agent: an older worker can't read the Stripe checks this version saves. The old name `account=` still works. Amounts compare in minor units (cents), as Stripe stores them. The PaymentIntent's status is always checked — `succeeded`, unless your tool only authorizes (`expected_status="requires_capture"`) — so a payment still processing, or stuck in `requires_action` waiting on the customer, never reads as verified: it is rechecked until the deadline, then reported as a mismatch naming its status.

For a hotel reservation in [Mews](https://www.mews.com), use `action.mews`:

```python
@verilays.action.mews(lookup_field="reservation_id",
                      fields_to_compare=["arrival", "departure", "room_category_id", "rate_id", "guests"],
                      deadline="2m")
def book_room(arrival, departure, room_category_id, rate_id, guests):
    ...
    return {"reservation_id": reservation["Id"]}
```

Give the worker `VERILAYS_MEWS_CLIENT_TOKEN` (your integration's client token) and `VERILAYS_MEWS` (the hotel's access token). Booking more than one hotel? `instance="split"` reads `VERILAYS_MEWS_SPLIT`. If the access token is already in a variable such as `MEWS_ACCESS_TOKEN`, pass its name, `env_var="MEWS_ACCESS_TOKEN"`, and give the worker that variable instead; only the name is saved, never the token. Upgrade the worker together with the agent: an older worker can't read the Mews checks this version saves. The old name `hotel=` still works. Against Mews's demo, also set `VERILAYS_MEWS_URL=https://api.mews-demo.com`. The worker only reads reservations and the hotel's settings, but a Mews token can't be limited to reading the way a Stripe key can, so give the worker a dedicated integration with read permissions only.

`arrival` and `departure` compare as dates at the hotel, in its time zone: `"2027-02-12"` matches a stay that starts that day, whatever its check-in time in UTC, and a stay that slipped a night is a mismatch, `arrival: expected 2027-02-12, got 2027-02-11`. The other fields are `room_category_id`, `rate_id`, `guest_id`, `guests` (the total of the reservation's person counts) and `state`. The state is always checked — `Confirmed`, unless your tool holds a room (`expected_state="Optional"`) — so a canceled reservation never reads as verified: it's a mismatch naming its state and Mews's cancellation reason. Canceled after it was verified, before the deadline, it's `ambiguous`; after the deadline a verified reservation isn't read again. The same booking twice inside `duplicate_window` (default `1m`), as when a retry books the same nights again, is listed as a duplicate.

**A function that runs inside a transaction decorator** (DBOS `@transaction`, Django `@atomic`): put the Verilays decorator above it, so the write is committed before `check_now` looks for it.

**A tool that writes more than once**, like an order row and an inventory update: put the decorator on each function that writes, not on the tool. Each write gets its own check, so a stale inventory row shows up even when the order is fine.

```python
@tool
def place_order(product_id, quantity):
    order_id = insert_order(product_id, quantity)
    set_stock(product_id, get_stock(product_id) - quantity)
    return order_id

@verilays.action.postgres(table="orders", lookup_field="id", fields_to_compare=["product_id", "quantity"])
def insert_order(product_id, quantity): ...

@verilays.action.postgres(table="inventory", lookup_field="product_id", fields_to_compare={"stock": "new_stock"})
def set_stock(product_id, new_stock): ...
```

A relative update like `stock = stock - 2` can be checked only for values known in advance, not for the change itself ([#133](https://github.com/yinoni/verilays/issues/133)). Pass the new value instead, as `set_stock` does.

**A tool that acts on something the agent read earlier**, like charging a price it looked up: a price changed in between makes a write that matches the request exactly and is still wrong. `fresh=` rechecks the source row right before the tool runs:

```python
@verilays.action.postgres(table="charges", lookup_field="id", fields_to_compare=["amount"],
                          fresh=verilays.Input(table="products", key={"id": "product_id"}, fields={"price": "amount"}))
def charge(product_id, amount): ...
```

The action's `input_freshness` is then `fresh`, `stale` (naming the fields that changed, or the row that's gone) or `unknown` (the database didn't answer within 2 seconds; the tool still runs). It sits next to the status, not in place of it: a charge can be `verified` and built on a stale price, and the report lists it as `stale input`. With `check_now`, the agent's note says so too. Postgres does the comparing, so only the changed fields' names come back and are saved, never their values. The recheck runs before the tool, so the tool's own write to that row never counts as a change, but a change in the milliseconds between the recheck and the write isn't caught; to close that, put the condition in the write itself (`UPDATE ... WHERE id = %s AND price = %s`). A relative update like `stock = stock - 1` doesn't need `fresh=`.

When what the agent relied on isn't in the tool's arguments, like "Thursday 10:00 is free", mark the read and name it in the write:

```python
@verilays.read.postgres("doctor_day", table="slots", where=["doctor_id", "day"])
def free_hours(doctor_id, day): ...

@verilays.action.postgres(table="slots", lookup_field="id", fields_to_compare=["doctor_id", "hour"], fresh="doctor_day")
def book_slot(doctor_id, day, hour, patient): ...
```

After `free_hours` returns, Postgres hashes the rows of `slots` for that doctor and day, an empty result included; before `book_slot` runs, it hashes them again for the same doctor and day. A slot someone booked by hand in between is `stale` ("rows read by doctor_day changed before the write (0 → 1 rows)"). `fields=["hour"]` counts only those columns of the selected rows. Only the hash and the row count are kept, in the agent's memory, never in the store. Several agents in one process reading the same rows: call `verilays.start_run()` at the start of each run, so each compares with its own reads.

**Stop the write instead of recording it.** A stale input is only recorded by default; Verilays doesn't stop a tool unless you ask it to, per tool. For a write that can't be undone, like a charge or a booking, add `on_stale="raise"`: the tool doesn't run, and the agent gets `verilays.StaleInput` ("charge didn't run: input changed before the write: price. Read the input again before retrying."), so it reads again instead of acting on old data. The action is stored as `failed`. A recheck that couldn't run (`unknown`) still lets the tool run; add `on_unknown="raise"` too where not knowing is worse than not acting.

Both work on MySQL too: `fresh=` on `action.mysql` reads the `Input` from `VERILAYS_MYSQL`, and `verilays.read.mysql(...)` marks a read there. The recheck goes to the database the read was made in, so a write to Postgres can rest on rows read from MySQL.

**4. Run your agent, then read the report:**

```
docker compose exec verilays-worker verilays report
```

### Using LangGraph?

A LangGraph node takes one argument, the graph's state, so use `verilays.langgraph` instead of `verilays.action`. It's the same decorator, but `fields_to_compare` names keys of the state instead of arguments:

```python
@verilays.langgraph.postgres(table="bookings", lookup_field={"id": "booking_id"},
                             fields_to_compare=["customer", "time"])
def create_booking(state):
    booking_id = db.insert(state["customer"], state["time"])
    return {"booking_id": booking_id}
```

The state can be a dict, a `TypedDict`, a dataclass or a Pydantic model. Only the checked keys are saved. For a node that writes outside a Postgres or MySQL table, use `@verilays.langgraph(system=..., verify=fn)`, which saves the whole state as the arguments.

### Using Langfuse?

When a tool runs inside a Langfuse trace, its action is linked to that trace and tool call. Install the extra in your agent:

```
pip install "verilays[langfuse]"
```

And give the worker your Langfuse keys in `.env`:

```
LANGFUSE_PUBLIC_KEY=pk-lf-...
LANGFUSE_SECRET_KEY=sk-lf-...
LANGFUSE_BASE_URL=https://cloud.langfuse.com
```

Each verdict then shows up in Langfuse as a `verilays` score on the tool call, with a line saying what happened: `Missing: we didn't find the record in the system, even after checking past the deadline`.

On a `mismatch`, that line includes the real values from your database (`start_time: expected 10:00, got 11:00:00`), so they're sent to Langfuse too.

Once the verdict is final, it also shows up as a `verilays.check` span nested under the tool call (see below). The score can change, for example from `verified` to `ambiguous`; the span is sent once.

### Braintrust, Phoenix or any OpenTelemetry backend

The worker sends each final verdict as a `verilays.check` span, nested under the tool call's span, in the same trace. Install the extra where the worker runs:

```
pip install "verilays[otel]"
```

And give the worker one of these in `.env`:

```
# Any OTLP backend (Phoenix, Jaeger, an OTel Collector, ...): the standard OTel variables
OTEL_EXPORTER_OTLP_ENDPOINT=http://localhost:6006
OTEL_EXPORTER_OTLP_HEADERS=api_key=...

# Braintrust
BRAINTRUST_API_KEY=sk-...
BRAINTRUST_PARENT=project_name:my-agent
```

With only the Langfuse keys above, the span goes to Langfuse. If several are set, `OTEL_EXPORTER_OTLP_*` wins, then Braintrust, then Langfuse: the span goes to one place. To send it to several, point `OTEL_EXPORTER_OTLP_ENDPOINT` at an OTel Collector.

The span carries the verdict as GenAI evaluation attributes, on the span and on a `gen_ai.evaluation.result` event: `gen_ai.evaluation.score.label` is the status, `gen_ai.evaluation.score.value` is 1 for `verified` and `verified_late` and 0 otherwise, and `gen_ai.evaluation.explanation` is the same text Langfuse gets. Braintrust turns the event into a score.

It's sent once, when the status is final: `verified` after its deadline, `missing` and `mismatch` after the late window, the others as soon as they're set. Only actions that ran inside a trace are sent. If the backend is down, the worker logs a warning and sends it again on its next pass.

### Alerts to a webhook

Give the worker a URL in `.env`, and it POSTs each failure there as JSON:

```
VERILAYS_WEBHOOK_URL=https://your-app.example.com/verilays-alerts
```

It sends `missing`, `mismatch`, `ambiguous` and `expired`, once each, only when the status is final. A `missing` or `mismatch` is sent when its late window ends (twice the deadline), since a later check could still find the write and make it `verified_late`. So with a 1 hour deadline, a mismatch alert arrives up to 2 hours after the tool ran.

The body's `text` explains what happened in plain sentences, so a Slack incoming webhook shows it as the message. The other fields are for code: `action_id`, `tool_name`, `status`, `checker_version`, `evidence`, `error`, the saved `params` and `result`, and `run_id` and `span_id` (`null` when the tool ran outside a trace). If the webhook is down, the worker logs a warning and tries again on its next pass. An alert can arrive twice, so use `action_id` to skip one you've already seen.

### Every verdict to Verilays cloud

A hosted history needs the successes too, not only the failures. Give the worker a second URL, and it POSTs every final verdict there as JSON, `verified` included:

```
VERILAYS_CLOUD_URL=https://cloud.verilays.dev/hook/<token>
```

`verified` is sent as soon as it's set; if the record then changes before the deadline, `ambiguous` follows as a second event for the same `action_id`. `missing` and `mismatch` wait for the late window, as with the webhook. The body is smaller than the webhook's — `action_id`, `tool_name`, `system`, `status`, `evidence`, `error`, `checker_version`, `run_id`, `span_id` and the times, with no `params`, no `result` and no `text` — so only what was checked leaves your infrastructure. The two URLs are independent: setting both sends failures to the webhook and everything to the cloud, each exactly once. If the cloud is down, the worker logs a warning and tries again on its next pass; a verdict can arrive twice, so use `action_id` and `status` to skip one you've already seen.

### Ask from an agent (MCP)

`verilays mcp` is a read-only MCP server over the action store, so an agent can ask "what failed?". It runs with [`uv`](https://docs.astral.sh/uv/), which downloads `verilays` from PyPI the first time it starts:

```
curl -LsSf https://astral.sh/uv/install.sh | sh
```

Add it to Claude Code:

```
claude mcp add verilays -e VERILAYS_DSN=postgresql://... -- uvx --from "verilays[mcp]" verilays mcp
```

Or to Claude Desktop: open Settings → Developer → Edit Config, add this to `claude_desktop_config.json`, and restart Claude Desktop:

```json
{
  "mcpServers": {
    "verilays": {
      "command": "/Users/you/.local/bin/uvx",
      "args": ["--from", "verilays[mcp]", "verilays", "mcp"],
      "env": {
        "VERILAYS_DSN": "postgresql://user:password@host:5432/dbname"
      }
    }
  }
}
```

`command` is the full path that `which uvx` prints, because Claude Desktop doesn't use your shell's `PATH`. `VERILAYS_DSN` is the action store, the database you pass to `verilays.init`.

For any other MCP client, `pip install "verilays[mcp]"` and point it at the command `verilays mcp`, with `VERILAYS_DSN` set.

Its tool `list_actions` returns the same actions `verilays report` lists under "Needs attention", newest first, at most 50. It leaves out verdicts that can still change, such as a `mismatch` before its deadline or a `missing` inside its late window. Each action has a `reason` (the report's line), the `diff`, the saved `params`, and the `run_id` and `span_id` of the trace.

Its tool `summary` gives each tool's counts: what needs attention by status, how many verified, and what's still being checked. For a `mismatch`, `by_field` names the fields that differed, with `failing_since`, when each field started failing, so a new break stands out from an old one. `since` (e.g. `"1h"`) compares it with the window before.

`uvx` reuses the version it installed first. To update to the newest release, run `uvx --refresh --from "verilays[mcp]" verilays mcp` once.

The server runs on your machine over stdio, with no port, and opens the action store read-only. A read-only database user is still a good idea.

## Check your agent's last 7 days

No decorator needed. Add the skill, then, in your agent's folder, ask Claude Code or Cursor:

```
npx skills add yinoni/verilays
```

> Check what my agent did in the last 7 days.

It finds what the agent said it did (Retell, Vapi or Langfuse with your own key, an exported file, or the agent's own tool-call log), shows you how each call matches a record, and after your yes runs `uvx verilays lookback`. Each call is checked read-only against the record as it is now. The chat gets only counts and the calls that went wrong, with no values. The full report, with values, is `verilays-report-<date>.html` in that folder. Nothing is sent to us.

To run it by hand on an example, see [examples/lookback](examples/lookback/README.md).

## How it works

1. The decorator runs your tool unchanged, then records the tool name, a deadline and what the worker needs to check: for `action.postgres`, only the lookup field and the compared fields. A custom `verify=` check also saves the tool's arguments and result.
2. The worker picks up pending actions and looks the record up in your database. It opens that connection read-only, so the database refuses any write from it even if the user in the URL could write. A read-only user is still a good idea.
3. It keeps checking until the deadline, and a `missing` or `mismatch` action keeps being checked through the late window after it (twice the deadline in all). Found with the right values is `verified` — or `verified_late` when it only shows up after the deadline — different values is `mismatch`, and still not there when the late window ends is `missing`.

If Verilays can't record a call, your tool still runs and returns as normal. It never breaks your agent.

Everything runs in your infrastructure: the action store is your Postgres, and the worker is your container (`Dockerfile`, configured with env vars only). Nothing is sent to us unless you set `VERILAYS_CLOUD_URL`. If you turn on Langfuse, an OpenTelemetry backend or a webhook, verdicts go to your own project, backend or URL.

## Statuses

| status | meaning |
|---|---|
| `pending` | not found yet; checked again until the deadline |
| `verified` | the write is there, with the right values |
| `verified_late` | the write is there with the right values, but was first seen after the deadline, inside the late window (the report and the Langfuse score say how late) |
| `mismatch` | the write is there, with different values (the report shows the diff) |
| `missing` | still not found when the late window ends (twice the deadline) |
| `ambiguous` | verified, then changed or deleted before the deadline |
| `failed` | the tool raised; the agent got the same exception. Also a tool `on_stale="raise"` stopped before it ran (the report shows why) |
| `expired` | the check itself kept failing until the deadline, so we never found out |
| `check_error` | the worker is set up wrong (e.g. a missing `VERILAYS_POSTGRES`); retried when it restarts |

An action with the same `fields_to_compare` values as one inside `duplicate_window` (default `1m`) is listed as a duplicate of it.

Every verdict also records the version of Verilays that produced it (`checker_version` in the store, the webhook payload and the MCP action; "checked by verilays …" in the report and the Langfuse comment), so a verdict can be re-audited against the exact rules that made it.

## What it doesn't do (yet)

- **Postgres, MySQL, MongoDB, Google Calendar and Stripe checks are built in.** For anything else, write the check yourself (below).
- **It only sees actions that go through a wrapped tool.** If the agent never calls the tool, there's nothing to check.
- **It checks that the record matches what the agent passed, not whether it was the right action.**
- **A row that already existed with the same values reads as `verified`.**
- **The tool has to return the lookup key** (`{"id": 42}`).

### Not Postgres or MySQL?

Write the check yourself and pass it as `verify=`. It gets the tool's arguments, its result and the action's row, and returns a `CheckResult`:

```python
from verilays.checks import CheckResult

def order_exists(params, result, row):
    order = shop_api.get_order(result["id"])
    if order is None:
        return CheckResult.not_found()
    if order["amount"] != params["amount"]:
        return CheckResult.mismatch(diff={"amount": {"expected": params["amount"], "got": order["amount"]}})
    return CheckResult.verified()

@verilays.action(system="shop-api", verify=order_exists, deadline="2m")
def create_order(customer, amount): ...
```

The worker has to import that function, so run it from your agent's project, in the same environment, and point it at your module:

```
verilays worker --app myagent.tools --every 10
```

It reads its settings from a `.env` in the folder it runs in (`VERILAYS_DSN`, plus whatever your check needs), or from another file with `--env-file path/to/.env`. A variable already set in the shell wins over the file.

## What's next

What we plan to build is in the [issues](../../issues): checks for more systems, more ways to catch a bad action, and more ways to see the results. Give a 👍 to the ones you want, and we build the most wanted first.

Something Verilays missed, or caught? A system it should check? [Open an issue](../../issues). We read every one.

Want to build one yourself? [CONTRIBUTING.md](CONTRIBUTING.md) shows how, and issues labelled `good first issue` are a good place to start.

## Demo

Needs only Docker. From a clean checkout (`git clone https://github.com/yinoni/verilays && cd verilays`):

```
docker compose run --build --rm demo
```

It starts Postgres and runs a booking agent through eight scenarios while the worker checks every 3 seconds. After the 40-second deadline it prints `verilays report`. About a minute in all.

The `connection refused` warning in the output is on purpose: it's the "store down" scenario, where the tool still runs.

| scenario | what the tool does | outcome |
|---|---|---|
| happy path | writes the row | `verified` |
| silent no-op | returns `{"id": 999}`, writes nothing | `missing` at the deadline |
| wrong values | saves 11:00 instead of 10:00 | `mismatch`, with the diff |
| late write | returns the id now, writes the row 15s later | `verified` on a later check |
| duplicate | the same booking twice | the second is listed as a duplicate |
| overwritten | writes the row; someone moves it to 12:00 after it was verified | `ambiguous` |
| tool raises | raises `RuntimeError` | `failed`; the agent gets the same exception |
| store down | works, but the action store can't be reached | not recorded; a warning is logged |

## License

[Apache-2.0](LICENSE)
