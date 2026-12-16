import asyncio
import collections
import concurrent.futures
import contextvars
import dataclasses
import datetime
import functools
import inspect
import json
import logging
import re
import threading
import time
from collections.abc import Callable

from verilays import freshness, store
from verilays.checks import CHECKER_VERSION, CheckResult, ConfigError, by_column, check_with_finder
from verilays.freshness import Input, Read, StaleInput
from verilays.systems import SYSTEMS
from verilays.systems.google_calendar import GoogleCalendarCheck
from verilays.systems.mews import MewsCheck
from verilays.systems.mongodb import MongoCheck
from verilays.systems.mysql import MySQL, MySQLCheck
from verilays.systems.postgres import Postgres, PostgresCheck
from verilays.systems.stripe import StripeCheck
from opentelemetry import trace

__version__ = CHECKER_VERSION

log = logging.getLogger(__name__)
_dsn = None

registry = {}

_UNITS = {"s": "seconds", "m": "minutes", "h": "hours"}


def parse_duration(text: str) -> datetime.timedelta:
    """"10s", "5m", "1h" → a timedelta. Anything else raises ValueError."""
    match = re.fullmatch(r"(\d+)([smh])", text) if isinstance(text, str) else None
    if match is None:
        raise ValueError(f"deadline must look like '10s', '5m' or '1h', got {text!r}")
    amount, unit = match.groups()
    return datetime.timedelta(**{_UNITS[unit]: int(amount)})


def init(dsn: str, worker_every: float | None = None) -> None:
    """Create the action store's table. With worker_every=N, also check pending actions every N seconds
    in a background thread of this process, so no separate `verilays worker` is needed."""
    global _dsn
    if worker_every is not None and (not isinstance(worker_every, (int, float)) or worker_every <= 0):
        raise ValueError(f"worker_every must be a number of seconds above 0, got {worker_every!r}")
    dsn = store.plain_postgres_url(dsn)
    store.create_table(dsn)
    _dsn = dsn
    if worker_every is not None:
        _start_worker(worker_every)


# Set once a worker runs in this process: by init, or by `verilays worker` before it imports the app.
_worker_running = False
# Stops the thread init started; it's a daemon, so the process exiting stops it too.
_worker_stop = threading.Event()


def _start_worker(seconds):
    global _worker_running
    if _worker_running:
        return
    _worker_running = True
    from verilays import worker  # worker imports verilays, so not at the top

    # Show the worker's verdicts when the app set up no logging that would; never override the app's setup.
    verilays_log = logging.getLogger("verilays")
    if not verilays_log.hasHandlers():
        handler = logging.StreamHandler()
        handler.setFormatter(logging.Formatter("%(levelname)s %(message)s"))
        verilays_log.addHandler(handler)
    if verilays_log.level == logging.NOTSET:
        verilays_log.setLevel(logging.INFO)
    thread = threading.Thread(target=worker.run_every, args=(seconds, _worker_stop), daemon=True,
                              name="verilays-worker")
    thread.start()


def _record(type, system, arguments, result, deadline, status="pending", error=None, check=None, run_id=None,
            span_id=None, saved_fields=None, input_freshness=None):
    if _dsn is None:
        log.warning("%s not recorded: verilays.init(dsn) was never called", type)
        return
    if arguments is None:  # _arguments already warned why
        return
    if check is not None and saved_fields is None:
        [lookup] = check["lookup_field"].values()
        saved_fields = (lookup, tuple(check["fields_to_compare"].values()))
    if saved_fields is not None:
        lookup, compared_arguments = saved_fields
        saved_names = {lookup, *compared_arguments}
        arguments = {k: v for k, v in arguments.items() if k in saved_names}
        result = {lookup: result[lookup]} if isinstance(result, dict) and lookup in result else None
    try:
        return store.insert_action(_dsn, type, system, arguments, result, deadline, status=status,
                                   error=error, check=check, run_id=run_id, span_id=span_id,
                                   input_freshness=input_freshness)
    except Exception as e:
        log.warning("insert record error: %s", e)

# The outcomes of this run's check_now tools, read by the note the LLM gets next. None: no run collects them.
_checks = contextvars.ContextVar("verilays_checks", default=None)
_warned_no_run = set()

# How long check_now looks for the write; one that lands later is not_confirmed_yet, and the worker still finds it.
CHECK_NOW_SECONDS = 2
CHECK_NOW_INTERVAL_SECONDS = 0.2

# check_now's connections, one dict per system (URL → connection), kept for the whole process.
# A system's checks take turns on its lock, since a connection isn't safe to use from two threads at once.
# shortcut: a lock per system, so a stuck database delays the system's other databases; a lock per URL if that bites.
_connections = collections.defaultdict(dict)
_locks = collections.defaultdict(threading.Lock)
# Runs each check, so a stuck one can't hold the tool past CHECK_NOW_SECONDS: it finishes in the background.
_check_pool = concurrent.futures.ThreadPoolExecutor(max_workers=8, thread_name_prefix="verilays-check-now")


def _run_checks(name):
    """The run's list to add this tool's outcome to, or None (with a warning, once per tool) when no run collects."""
    checks = _checks.get()
    if checks is None and name not in _warned_no_run:
        _warned_no_run.add(name)
        log.warning("%s has check_now but isn't checked right away: no run collects the outcomes "
                    "(add verilays.langgraph.Summary(), or call verilays.start_run() before your own agent loop)", name)
    return checks


def _verify_once(system, check, verify, row):
    if verify is not None:
        return verify(row["params"], row["result"], row)
    connections = _connections[system]
    with _locks[system]:
        try:
            return SYSTEMS[system](check, connections)(row["params"], row["result"], row)
        finally:
            # A worker skips a database that failed until its next pass; here the next try reconnects.
            for url in [url for url, conn in connections.items() if conn is None]:
                del connections[url]


def _check_now(name, system, check, verify, row):
    """Check the write right after the tool returns, with the worker's check, on the row the worker will read.

    {"tool", "status", "evidence"}, where status is confirmed, looks_wrong (evidence has the diff) or
    not_confirmed_yet. Nothing is stored: the worker still checks the action and gives the final verdict.
    Never raises, and never takes much longer than CHECK_NOW_SECONDS: a missing setting, a database
    that's down or a check that's stuck is not_confirmed_yet, with a warning.
    """
    outcome = {"tool": name, "status": "not_confirmed_yet", "evidence": {}}
    if row is None:  # not recorded; _record already warned why
        return outcome
    stop_at = time.monotonic() + CHECK_NOW_SECONDS
    last, error = None, None
    while True:
        future = _check_pool.submit(_verify_once, system, check, verify, row)
        try:
            res = future.result(timeout=max(stop_at - time.monotonic(), 0))
            if not isinstance(res, CheckResult):
                raise TypeError(f"check returned {res!r}, not a CheckResult")
        except Exception as e:
            if not future.done():  # the window ended during this try
                break
            if isinstance(e, ConfigError):  # trying again won't help
                log.warning("%s not checked right away: %s", name, e)
                return outcome
            # A dropped connection (say, closed while idle) reconnects on the next try.
            error = e
        else:
            last, error = res, None
            if res.status == "verified":
                return {**outcome, "status": "confirmed", "evidence": res.evidence}
            if res.status == "mismatch":
                return {**outcome, "status": "looks_wrong", "evidence": res.evidence}
        if time.monotonic() >= stop_at:
            break
        time.sleep(CHECK_NOW_INTERVAL_SECONDS)
    if error is not None:
        log.warning("%s not checked right away: %r", name, error)
    elif last is None:
        log.warning("%s not checked right away: the check took longer than %ss", name, CHECK_NOW_SECONDS)
    return {**outcome, "evidence": last.evidence if last else {}}


# How long fresh=Input(...) may hold the tool before it runs; past this the input is unknown and the tool runs.
FRESH_SECONDS = 2

# The systems fresh=Input(...) can read a source row from: system name → the System with input_changed.
_INPUT_SYSTEMS = {"postgres": Postgres(), "mysql": MySQL()}


def _read_input(system, fresh, arguments, method="input_changed"):
    """Read the source on check_now's connection for the database: which fields changed (input_changed),
    or a fingerprint of a read's rows (rows_fingerprint)."""
    reader = _INPUT_SYSTEMS[system]
    connections = _connections[system]
    with _locks[system]:
        env, value = fresh.read_env(reader.env_prefix)
        if connections.get(value) is None:
            connections[value] = reader.connect(value, env)
        client = connections[value]
        try:
            return getattr(reader, method)(client, fresh, arguments)
        except Exception as e:
            if reader.is_down(e):  # the next recheck reconnects
                reader.close(client)
                del connections[value]
            raise


def _within_budget(name, what, read, *args):
    """Run a source read on the pool for at most FRESH_SECONDS: its result, or None with a warning."""
    future = _check_pool.submit(read, *args)
    try:
        return future.result(timeout=FRESH_SECONDS)
    except Exception as e:
        if not future.done():
            log.warning("%s %s: the recheck took longer than %ss", name, what, FRESH_SECONDS)
        else:
            log.warning("%s %s: %s", name, what, e)
        return None


def _unknown(reason=None):
    return {"freshness": "unknown", **({"reason": reason} if reason else {}), "checked_at": freshness.now_iso()}


def _freshness(name, system, fresh, arguments):
    """See _check_freshness; this only makes sure a bug in it can't stop the tool."""
    try:
        return _check_freshness(name, system, fresh, arguments)
    except Exception as e:
        log.warning("%s input not rechecked: %r", name, e)
        return _unknown()


def _check_freshness(name, system, fresh, arguments):
    """Recheck the tool's input against its source, before the tool runs: what the action stores in input_freshness.

    fresh, stale (naming the changed fields, or the read whose rows changed, never a value) or unknown.
    Never raises, and never holds the tool much longer than FRESH_SECONDS: a missing setting, a database
    that's down or a recheck that's stuck is unknown, with a warning, and the tool runs as usual.
    """
    if isinstance(fresh, str):
        return _read_freshness(name, system, fresh, arguments)
    found = _within_budget(name, "input not rechecked", _read_input, system, fresh, arguments)
    return _unknown() if found is None else freshness.judge(found)


# verilays.read.postgres(name, ...) specs by name, for the actions whose fresh= names them.
_read_specs = {}

# What each read saw: (read name, where values) → its fingerprint {"rows", "hash"}, kept in memory, never stored.
# start_run() gives each run its own; without one, this process's last read for those values counts, so two
# agents in one process reading the same rows should each call start_run(). The oldest go past _READS_KEPT.
_reads = contextvars.ContextVar("verilays_reads", default=None)
_process_reads = collections.OrderedDict()
_process_reads_lock = threading.Lock()
_READS_KEPT = 10_000


def _remember_read(key, fingerprint):
    run_reads = _reads.get()
    if run_reads is not None:
        run_reads[key] = fingerprint
        return
    with _process_reads_lock:
        _process_reads[key] = fingerprint
        _process_reads.move_to_end(key)
        while len(_process_reads) > _READS_KEPT:
            _process_reads.popitem(last=False)


def _recall_read(key):
    run_reads = _reads.get()
    if run_reads is not None:
        return run_reads.get(key)
    with _process_reads_lock:
        return _process_reads.get(key)


def _read_freshness(name, system, read_name, arguments):
    """fresh="<read>": rerun the read's query for this tool's where values and compare with what the read saw."""
    spec = _read_specs.get(read_name)
    if spec is None:
        log.warning("%s input not rechecked: no verilays.read named %r", name, read_name)
        return _unknown(f"no read named {read_name}")
    try:
        key = spec.memory_key(arguments)
    except KeyError as e:
        log.warning("%s input not rechecked: read %r selects by %s, which %s doesn't take", name, read_name, e, name)
        return _unknown(f"the tool has no argument {e}")
    before = _recall_read(key)
    if before is None:
        # Nothing to compare with: the read didn't run for these values, or its own fingerprint failed.
        return _unknown(f"{read_name} wasn't read for these values")
    # The read's own system: a write to one database can rest on rows read from another.
    now = _within_budget(name, "input not rechecked", _read_input, spec.system, spec, arguments, "rows_fingerprint")
    return _unknown() if now is None else freshness.judge_read(read_name, before, now)


def _fingerprint_read(spec, arguments):
    """After a read tool returns: remember what its rows look like in the source now. Never raises."""
    try:
        _remember_fingerprint(spec, arguments)
    except Exception as e:
        log.warning("%s not remembered: %r", spec.name, e)


def _remember_fingerprint(spec, arguments):
    try:
        key = spec.memory_key(arguments)
    except KeyError as e:
        log.warning("%s not remembered: it selects by %s, which the tool doesn't take", spec.name, e)
        return
    fingerprint = _within_budget(spec.name, "not remembered", _read_input, spec.system, spec, arguments,
                                 "rows_fingerprint")
    if fingerprint is not None:
        _remember_read(key, fingerprint)


def start_run() -> None:
    """Collect the check_now outcomes of the run that starts next, for summary().

    For your own agent loop, or a hand-built LangGraph graph: call it before the loop, or before
    graph.invoke, so every step adds to this one list. A list created inside a graph step stays in that step.
    It also starts the run's own memory of what verilays.read tools saw, so fresh="<read>" compares
    with this run's reads only.
    """
    _checks.set([])
    _reads.set({})


_STATUS_TEXT = {"confirmed": "confirmed", "not_confirmed_yet": "not confirmed yet",
                "looks_wrong": "looks wrong, not final"}


def summary(outcomes: list | None = None) -> str | None:
    """The run's check_now outcomes as one note for the LLM, or None when there are none.

    Without outcomes, reads the run's list and empties it, so each outcome is sent once. Shows what the
    tool was asked to write, never what the database holds: a value read back could carry instructions to the LLM.
    """
    if outcomes is None:
        checks = _checks.get()
        if not checks:
            return None
        outcomes = checks.copy()
        checks.clear()
    lines = []
    for outcome in outcomes:
        try:
            lines.append(_describe_outcome(outcome))
        except Exception as e:
            log.warning("check_now outcome left out of the summary: %r (%r)", outcome, e)
    if not lines:
        return None
    return "[Verilays, automatic check, not from the user]\n" + "\n".join(lines)


def _describe_outcome(outcome):
    """book (id 42): looks wrong, not final: time expected "19:00", differs"""
    evidence = outcome["evidence"]
    key = evidence.get("key") or {}
    key_text = ", ".join(f"{field} {value}" for field, value in key.items())
    name = f"{outcome['tool']} ({key_text})" if key_text else outcome["tool"]
    status_text = _STATUS_TEXT[outcome["status"]]
    line = f"{name}: {status_text}"
    diff = evidence.get("diff") or {}
    if outcome["status"] == "looks_wrong" and diff:
        fields = []
        for field, values in diff.items():
            expected = json.dumps(values["expected"], default=str)
            fields.append(f"{field} expected {expected}, differs")
        line += ": " + "; ".join(fields)
    stale = freshness.describe(outcome.get("input"))
    if stale:
        line += f"; {stale}"
    return line


def _current_trace_ids():
    """The caller's OTel/Langfuse (trace id, span id), or (None, None) when the tool runs outside a trace.

    The span id is the current span: with Langfuse's LangChain handler, the tool call itself.
    """
    ctx = trace.get_current_span().get_span_context()
    if not ctx.is_valid:
        return None, None
    trace_id = format(ctx.trace_id, "032x")
    span_id = format(ctx.span_id, "016x")
    return trace_id, span_id

def _arguments(name, bound, from_state):
    """The arguments the check reads: the tool's own, or with from_state the fields of its first argument.

    A LangGraph node takes one state: a dict or TypedDict, a dataclass, or a Pydantic model.
    Any other state gives None, so the call isn't recorded, with a warning.
    """
    if not from_state:
        return dict(bound.arguments)
    state = next(iter(bound.arguments.values()), None)
    if isinstance(state, dict):
        return dict(state)
    if dataclasses.is_dataclass(state) and not isinstance(state, type):
        return {field.name: getattr(state, field.name) for field in dataclasses.fields(state)}
    if hasattr(state, "model_dump"):
        return state.model_dump()
    log.warning("%s runs but is not checked: its state must be a dict, dataclass or Pydantic model, got %r",
                name, state)
    return None

def _action(tool_name: str | None = None, *, system: str, verify: Callable | None = None, check: dict | None = None,
           deadline: str = "1m", from_state: bool = False,
           saved_fields: tuple[str, tuple[str, ...]] | None = None, check_now: bool = False,
           fresh: Input | str | None = None, on_stale: str = "record", on_unknown: str = "record") -> Callable:
    """With check (saved in the row), the worker needs no app code; without it, verify is required.

    tool_name: the function's name when left out; pass it when the agent knows the tool by another name.

    deadline: how long the worker keeps looking for the write before the action is missing.

    from_state: read the checked fields from the first argument (a LangGraph node's state).
    saved_fields: the lookup name and the argument names to keep for a finder-based check.
    check_now: also check the write right after the tool returns, for the run's note to the LLM (see _check_now).
    fresh: recheck the input against its source right before the tool runs (see _freshness).
    on_stale / on_unknown: "record" (the default) only stores what the recheck found; "raise" doesn't run
    the tool and raises StaleInput instead (see _blocked). The tool's return value doesn't change.
    """
    deadline = parse_duration(deadline)
    # An Input is read from the action's own system; a read's name carries the system it was read from.
    if isinstance(fresh, Input) and system not in _INPUT_SYSTEMS:
        raise TypeError(f"fresh=Input(...) reads from {sorted(_INPUT_SYSTEMS)}, not {system!r}")
    if check is None:
        if not callable(verify):
            raise TypeError(f"verify must be a function, got {verify!r}")
        inspect.signature(verify).bind(None, None, None)  # the worker calls verify(params, result, row)

    def decorate(fn):
        name = tool_name or fn.__name__
        sig = inspect.signature(fn)
        if verify is not None:
            registry[name] = {"system": system, "verify": verify}

        if inspect.iscoroutinefunction(fn):
            @functools.wraps(fn)
            async def wrapper(*args, **kwargs):
                run_id, span_id = _current_trace_ids()
                bound = sig.bind(*args, **kwargs)
                bound.apply_defaults()
                arguments = _arguments(name, bound, from_state)
                input_freshness = None
                if fresh is not None and arguments is not None:
                    # Before the tool: after it, the agent's own write would always look like a change.
                    input_freshness = await asyncio.to_thread(_freshness, name, system, fresh, arguments)
                if fresh is not None and (blocked := _blocked(name, input_freshness, on_stale, on_unknown)):
                    _record(name, system, arguments, None, deadline, status="failed", error=str(blocked),
                            check=check, run_id=run_id, span_id=span_id, saved_fields=saved_fields,
                            input_freshness=input_freshness)
                    raise blocked
                try:
                    result = await fn(*args, **kwargs)  # the only real difference: await
                except Exception as e:
                    _record(name, system, arguments, None, deadline, status="failed", error=repr(e),
                            check=check, run_id=run_id, span_id=span_id, saved_fields=saved_fields,
                            input_freshness=input_freshness)
                    raise
                row = _record(name, system, arguments, result, deadline, check=check, run_id=run_id,
                              span_id=span_id, saved_fields=saved_fields, input_freshness=input_freshness)
                if check_now and (checks := _run_checks(name)) is not None:
                    # In a thread: the check blocks, and the event loop must keep running other calls.
                    outcome = await asyncio.to_thread(_check_now, name, system, check, verify, row)
                    checks.append(_with_input(outcome, input_freshness))
                return result
        else:
            @functools.wraps(fn)
            def wrapper(*args, **kwargs):
                run_id, span_id = _current_trace_ids()
                bound = sig.bind(*args, **kwargs)
                bound.apply_defaults()
                arguments = _arguments(name, bound, from_state)
                input_freshness = None
                if fresh is not None and arguments is not None:
                    # Before the tool: after it, the agent's own write would always look like a change.
                    input_freshness = _freshness(name, system, fresh, arguments)
                if fresh is not None and (blocked := _blocked(name, input_freshness, on_stale, on_unknown)):
                    _record(name, system, arguments, None, deadline, status="failed", error=str(blocked),
                            check=check, run_id=run_id, span_id=span_id, saved_fields=saved_fields,
                            input_freshness=input_freshness)
                    raise blocked
                try:
                    result = fn(*args, **kwargs)
                except Exception as e:
                    _record(name, system, arguments, None, deadline, status="failed", error=repr(e),
                            check=check, run_id=run_id, span_id=span_id, saved_fields=saved_fields,
                            input_freshness=input_freshness)
                    raise
                row = _record(name, system, arguments, result, deadline, check=check, run_id=run_id,
                              span_id=span_id, saved_fields=saved_fields, input_freshness=input_freshness)
                if check_now and (checks := _run_checks(name)) is not None:
                    checks.append(_with_input(_check_now(name, system, check, verify, row), input_freshness))
                return result

        return wrapper

    return decorate


def _check_fresh_setting(fresh, on_stale="record", on_unknown="record"):
    """Raise TypeError or ValueError for a fresh=, on_stale= or on_unknown= the decorator can't use."""
    if fresh is not None and not isinstance(fresh, (Input, str)):
        raise TypeError(f"fresh must be verilays.Input(...) or the name of a verilays.read, got {fresh!r}")
    for setting, value in (("on_stale", on_stale), ("on_unknown", on_unknown)):
        if value not in freshness.ON_STALE:
            raise ValueError(f"{setting} must be one of {freshness.ON_STALE}, got {value!r}")
        if value != "record" and fresh is None:
            raise ValueError(f"{setting}={value!r} needs fresh=, which says what to recheck")


def _blocked(name, input_freshness, on_stale, on_unknown):
    """The StaleInput to raise instead of running the tool, or None to run it.

    Blocking is opt-in per tool: by default Verilays never stops a tool. A stale input blocks with
    on_stale="raise". unknown (the recheck didn't answer) runs the tool unless on_unknown="raise",
    for a tool where not knowing is worse than not acting, like a charge.
    """
    state = (input_freshness or {}).get("freshness", "unknown")
    if (state == "stale" and on_stale == "raise") or (state == "unknown" and on_unknown == "raise"):
        log.warning("%s blocked: %s", name, freshness.describe(input_freshness) or "input not rechecked")
        return StaleInput(name, input_freshness or _unknown())
    return None


def _fresh_arguments(fresh):
    """The tool arguments an Input rechecks. A read named by fresh= may be defined after the tool,
    so its arguments are checked when the tool runs."""
    return fresh.arguments() if isinstance(fresh, Input) else ()


def _with_input(outcome, input_freshness):
    """A check_now outcome, plus the input recheck when the tool has fresh=Input(...)."""
    if input_freshness is None:
        return outcome
    return {**outcome, "input": input_freshness}


def _leave_unchecked(fn, tool_name, error):
    name = tool_name or fn.__name__
    log.warning("%s runs but is not checked: %s", name, error)
    return fn


def _postgres(tool_name: str | None = None, *, table: str, instance: str | None = None, env_var: str | None = None,
              db: str | None = None, url_env: str | None = None,
              lookup_field: str | dict, fields_to_compare: list[str] | dict | None = None,
              deadline: str = "1m", duplicate_window: str = "1m", exists: bool = True,
              expected: dict | None = None, from_state: bool = False, check_now: bool = False,
              fresh: Input | str | None = None, on_stale: str = "record",
              on_unknown: str = "record") -> Callable:
    """The worker reads the database's URL from VERILAYS_POSTGRES and checks the row with pg_row_matches.

    instance: only when the agent writes to more than one database; instance="crm" reads VERILAYS_POSTGRES_CRM instead.
    env_var: the NAME of the variable the agent already connects with, not its value:
    env_var="DATABASE_URL" reads DATABASE_URL instead. Only the name is saved, never the URL.
    db and url_env are the old names of instance and env_var, and still work.

    lookup_field: "id", or {"id": "booking_id"} when the tool returns (or takes) the id under another name.
    fields_to_compare: ["room"] when the argument and the column share a name,
    {"room_id": "room"} (column: argument) when they don't.
    duplicate_window: an earlier call with the same fields_to_compare values within this time
    marks the later one as its duplicate.
    exists=False: for a delete tool, verified once the row with lookup_field is gone.
    expected: {"status": "cancelled"} for values the tool sets that aren't its arguments;
    a field in both fields_to_compare and expected is checked against expected.
    check_now: also check the write right after the tool returns, for the run's note to the LLM.
    fresh: verilays.Input(table="products", key={"id": "product_id"}, fields=["price"]) rechecks, right before
    the tool runs, that the row the agent read still holds the values it passed; input_freshness is then
    fresh, stale (with the changed fields' names) or unknown. Only the names are saved, never the values.
    fresh="free_slots" instead reruns the query of the verilays.read named free_slots, for this tool's
    where values, and compares with what that read saw: for input that isn't in the arguments, like a slot being free.
    on_stale="raise": don't run the tool when the input is stale; raise verilays.StaleInput, naming what
    changed, so the agent reads again. on_unknown="raise" also blocks when the recheck couldn't run.
    """
    if fields_to_compare is None:
        fields_to_compare = []
    # Fail open: a mistake here must not break the tool, only leave it unchecked.
    try:
        _check_fresh_setting(fresh, on_stale, on_unknown)
        parse_duration(deadline)
        parse_duration(duplicate_window)
        check = PostgresCheck(instance=instance, env_var=env_var, db=db, url_env=url_env, table=table,
                              lookup_field=lookup_field,
                              fields_to_compare=fields_to_compare, duplicate_window=duplicate_window, exists=exists, expected=expected)
    except (TypeError, ValueError) as e:
        error = e  # `e` is cleared when the except block ends
        return lambda fn: _leave_unchecked(fn, tool_name, error)

    record = _action(tool_name, system="postgres", check=dataclasses.asdict(check), deadline=deadline,
                     from_state=from_state, check_now=check_now, fresh=fresh,
                     on_stale=on_stale, on_unknown=on_unknown)

    return _require_arguments(record, tool_name, check.fields_to_compare.values(), from_state, _fresh_arguments(fresh))


def _mysql(tool_name: str | None = None, *, table: str, instance: str | None = None, env_var: str | None = None,
           db: str | None = None, url_env: str | None = None,
           lookup_field: str | dict, fields_to_compare: list[str] | dict | None = None,
           deadline: str = "1m", duplicate_window: str = "1m", exists: bool = True,
           expected: dict | None = None, from_state: bool = False, check_now: bool = False,
           fresh: Input | str | None = None, on_stale: str = "record",
              on_unknown: str = "record") -> Callable:
    """The worker reads the database's URL from VERILAYS_MYSQL and checks the row with mysql_row_matches.

    instance: only when the agent writes to more than one database; instance="crm" reads VERILAYS_MYSQL_CRM instead.
    env_var: the NAME of the variable the agent already connects with, not its value:
    env_var="DATABASE_URL" reads DATABASE_URL instead. Only the name is saved, never the URL.
    db and url_env are the old names of instance and env_var, and still work.

    lookup_field: "id", or {"id": "booking_id"} when the tool returns (or takes) the id under another name.
    fields_to_compare: ["room"] when the argument and the column share a name,
    {"room_id": "room"} (column: argument) when they don't.
    duplicate_window: an earlier call with the same fields_to_compare values within this time
    marks the later one as its duplicate.
    exists=False: for a delete tool, verified once the row with lookup_field is gone.
    expected: {"status": "cancelled"} for values the tool sets that aren't its arguments;
    a field in both fields_to_compare and expected is checked against expected.
    check_now: also check the write right after the tool returns, for the run's note to the LLM.
    fresh: as on action.postgres; an Input is read from VERILAYS_MYSQL (or its instance/env_var).
    """
    if fields_to_compare is None:
        fields_to_compare = []
    # Fail open: a mistake here must not break the tool, only leave it unchecked.
    try:
        _check_fresh_setting(fresh, on_stale, on_unknown)
        parse_duration(deadline)
        parse_duration(duplicate_window)
        check = MySQLCheck(instance=instance, env_var=env_var, db=db, url_env=url_env, table=table,
                           lookup_field=lookup_field,
                           fields_to_compare=fields_to_compare, duplicate_window=duplicate_window, exists=exists, expected=expected)
    except (TypeError, ValueError) as e:
        error = e  # `e` is cleared when the except block ends
        return lambda fn: _leave_unchecked(fn, tool_name, error)

    record = _action(tool_name, system="mysql", check=dataclasses.asdict(check), deadline=deadline,
                     from_state=from_state, check_now=check_now, fresh=fresh,
                     on_stale=on_stale, on_unknown=on_unknown)

    return _require_arguments(record, tool_name, check.fields_to_compare.values(), from_state, _fresh_arguments(fresh))


def _mongodb(tool_name: str | None = None, *, collection: str, instance: str | None = None, env_var: str | None = None,
             db: str | None = None, url_env: str | None = None,
             lookup_field: str | dict, fields_to_compare: list[str] | dict | None = None,
             deadline: str = "1m", duplicate_window: str = "1m", exists: bool = True,
             expected: dict | None = None, from_state: bool = False, check_now: bool = False) -> Callable:
    """The worker reads the database's URL from VERILAYS_MONGODB and checks the document with mongo_document_matches.

    instance: only when the agent writes to more than one database; instance="crm" reads VERILAYS_MONGODB_CRM instead.
    The URL names the MongoDB database: mongodb://readonly:password@host:27017/shop.
    env_var: the NAME of the variable the agent already connects with, not its value:
    env_var="MONGODB_URI" reads MONGODB_URI instead. Only the name is saved, never the URL.
    db and url_env are the old names of instance and env_var, and still work.

    lookup_field: "_id", or {"_id": "order_id"} when the tool returns (or takes) the id under another name.
    A hex string matches an ObjectId _id.
    fields_to_compare: ["customer"] when the argument and the field share a name,
    {"customer_name": "customer"} (field: argument) when they don't. A dotted field
    ("address.city") reads into a subdocument.
    duplicate_window: an earlier call with the same fields_to_compare values within this time
    marks the later one as its duplicate.
    exists=False: for a delete tool, verified once the document with lookup_field is gone.
    expected: {"status": "cancelled"} for values the tool sets that aren't its arguments;
    a field in both fields_to_compare and expected is checked against expected.
    check_now: also check the write right after the tool returns, for the run's note to the LLM.
    """
    if fields_to_compare is None:
        fields_to_compare = []
    # Fail open: a mistake here must not break the tool, only leave it unchecked.
    try:
        parse_duration(deadline)
        parse_duration(duplicate_window)
        check = MongoCheck(instance=instance, env_var=env_var, db=db, url_env=url_env, collection=collection, lookup_field=lookup_field,
                           fields_to_compare=fields_to_compare, duplicate_window=duplicate_window, exists=exists, expected=expected)
    except (TypeError, ValueError) as e:
        error = e  # `e` is cleared when the except block ends
        return lambda fn: _leave_unchecked(fn, tool_name, error)

    record = _action(tool_name, system="mongodb", check=dataclasses.asdict(check), deadline=deadline,
                     from_state=from_state, check_now=check_now)

    return _require_arguments(record, tool_name, check.fields_to_compare.values(), from_state)


def _google_calendar(tool_name: str | None = None, *, instance: str | None = None, env_var: str | None = None,
                     calendar: str | None = None, lookup_field: str | dict | None = None,
                     fields_to_compare: list[str] | dict, deadline: str = "1m", from_state: bool = False,
                     check_now: bool = False) -> Callable:
    """The worker reads the calendar's id from VERILAYS_GOOGLE_CALENDAR and checks the event in it.

    instance: only when the agent books into more than one calendar; instance="support" reads
    VERILAYS_GOOGLE_CALENDAR_SUPPORT instead.
    env_var: the NAME of the variable that holds the calendar's id, not its value:
    env_var="SALES_CALENDAR_ID" reads SALES_CALENDAR_ID instead.
    calendar is the old name of instance, and still works.
    lookup_field: "event_id" when the tool returns (or takes) the event's id under that name,
    {"event_id": "booking_id"} when it uses another name.
    Without it, the event is found by its start time and attendee email.
    fields_to_compare: ["start", "attendee_email"] when the arguments share the event fields' names,
    {"start": "start_time"} (event field: argument) when they don't.
    The fields: start, end, title, attendee_email, attendee_name.
    check_now: also check the event right after the tool returns, for the run's note to the LLM.
    """
    # Fail open: a mistake here must not break the tool, only leave it unchecked.
    try:
        parse_duration(deadline)
        check = GoogleCalendarCheck(instance=instance, env_var=env_var, calendar=calendar, lookup_field=lookup_field,
                                    fields_to_compare=fields_to_compare)
    except (TypeError, ValueError) as e:
        error = e  # `e` is cleared when the except block ends
        return lambda fn: _leave_unchecked(fn, tool_name, error)

    lookup_name = None
    if check.lookup_field is not None:
        [lookup_name] = check.lookup_field.values()
    compared_arguments = tuple(check.fields_to_compare.values())
    record = _action(tool_name, system="google_calendar", check=dataclasses.asdict(check), deadline=deadline,
                     from_state=from_state, saved_fields=(lookup_name, compared_arguments), check_now=check_now)

    return _require_arguments(record, tool_name, compared_arguments, from_state)


def _stripe(tool_name: str | None = None, *, instance: str | None = None, env_var: str | None = None,
            account: str | None = None, lookup_field: str | dict,
            fields_to_compare: list[str] | dict, expected_status: str = "succeeded",
            deadline: str = "1m", from_state: bool = False, check_now: bool = False) -> Callable:
    """The worker reads a restricted read-only Stripe key from VERILAYS_STRIPE and checks the PaymentIntent.

    instance: only when the agent charges more than one Stripe account; instance="eu" reads
    VERILAYS_STRIPE_EU instead. Use a restricted key scoped to PaymentIntents: Read, so the
    worker can read payments back but never move money.
    env_var: the NAME of the variable that holds the key, not its value:
    env_var="STRIPE_RESTRICTED_KEY" reads STRIPE_RESTRICTED_KEY instead. Only the name is saved, never the key.
    account is the old name of instance, and still works.
    lookup_field: "payment_intent_id", the name the tool returns (or takes) the PaymentIntent's id under.
    fields_to_compare: ["amount", "currency"] when the arguments share the PaymentIntent fields' names,
    {"amount": "amount_cents"} (PaymentIntent field: argument) when they don't. Amounts are in minor
    units (cents), as Stripe stores them. The fields: amount, amount_received, currency, customer,
    status, description, receipt_email.
    expected_status: the status a finished charge has, "succeeded" unless the tool only authorizes
    ("requires_capture"). The status is always checked, so a payment still processing never verifies;
    it is rechecked until the deadline, then reported as a mismatch naming its status. A tool that
    takes the status as an argument can compare "status" in fields_to_compare instead.
    check_now: also check the payment right after the tool returns, for the run's note to the LLM.
    """
    # Fail open: a mistake here must not break the tool, only leave it unchecked.
    try:
        parse_duration(deadline)
        check = StripeCheck(instance=instance, env_var=env_var, account=account, lookup_field=lookup_field,
                            fields_to_compare=fields_to_compare, expected_status=expected_status)
    except (TypeError, ValueError) as e:
        error = e  # `e` is cleared when the except block ends
        return lambda fn: _leave_unchecked(fn, tool_name, error)

    record = _action(tool_name, system="stripe", check=dataclasses.asdict(check), deadline=deadline,
                     from_state=from_state, check_now=check_now)

    return _require_arguments(record, tool_name, check.fields_to_compare.values(), from_state)


def _mews(tool_name: str | None = None, *, instance: str | None = None, env_var: str | None = None,
          hotel: str | None = None, lookup_field: str | dict,
          fields_to_compare: list[str] | dict, expected_state: str = "Confirmed",
          deadline: str = "1m", duplicate_window: str = "1m", from_state: bool = False,
          check_now: bool = False) -> Callable:
    """The worker reads the reservation back from Mews with VERILAYS_MEWS_CLIENT_TOKEN and the
    hotel's access token in VERILAYS_MEWS, and checks it.

    instance: only when the agent books more than one hotel; instance="split" reads VERILAYS_MEWS_SPLIT instead.
    env_var: the NAME of the variable that holds the hotel's access token, not its value:
    env_var="MEWS_ACCESS_TOKEN" reads MEWS_ACCESS_TOKEN instead. Only the name is saved, never the token.
    hotel is the old name of instance, and still works.
    lookup_field: "reservation_id", the name the tool returns (or takes) the reservation's id under.
    fields_to_compare: ["arrival", "departure"] when the arguments share the reservation fields' names,
    {"room_category_id": "room_type"} (reservation field: argument) when they don't. The fields:
    arrival, departure, room_category_id, rate_id, guest_id, guests, state. arrival and departure
    are compared as dates in the hotel's time zone, so "2027-02-12" matches a stay that starts that
    day at the hotel, whatever its check-in time in UTC. guests is the total of the reservation's person counts.
    expected_state: the state a finished booking has, "Confirmed" unless the tool holds a room
    ("Optional"). The state is always checked, so a canceled reservation never verifies; it is
    rechecked until the late window ends, then reported as a mismatch naming its state.
    duplicate_window: an earlier call with the same fields_to_compare values within this time
    marks the later one as its duplicate, as when a retry books the same nights twice.
    check_now: also check the reservation right after the tool returns, for the run's note to the LLM.
    """
    # Fail open: a mistake here must not break the tool, only leave it unchecked.
    try:
        parse_duration(deadline)
        parse_duration(duplicate_window)
        check = MewsCheck(instance=instance, env_var=env_var, hotel=hotel, lookup_field=lookup_field,
                          fields_to_compare=fields_to_compare, expected_state=expected_state,
                          duplicate_window=duplicate_window)
    except (TypeError, ValueError) as e:
        error = e  # `e` is cleared when the except block ends
        return lambda fn: _leave_unchecked(fn, tool_name, error)

    record = _action(tool_name, system="mews", check=dataclasses.asdict(check), deadline=deadline,
                     from_state=from_state, check_now=check_now)

    return _require_arguments(record, tool_name, check.fields_to_compare.values(), from_state)


def _require_arguments(record, tool_name, compared_arguments, from_state=False, fresh_arguments=()):
    def decorate(fn):
        if not from_state:
            takes = inspect.signature(fn).parameters
            for setting, arguments in (("fields_to_compare", compared_arguments), ("fresh", fresh_arguments)):
                missing = [argument for argument in arguments if argument not in takes]
                if missing:
                    error = f"{setting} names {missing}, which {fn.__name__} doesn't take"
                    return _leave_unchecked(fn, tool_name, error)
        return record(fn)

    return decorate


def _custom(tool_name: str | None = None, *, find: Callable | None = None,
            lookup_field: str | dict | None = None, fields_to_compare: list[str] | dict | None = None,
            verify: Callable | None = None, system: str = "custom", deadline: str = "1m",
            check_now: bool = False) -> Callable:
    """Look up a dict by key in the app and compare fields with the tool's arguments.

    lookup_field takes its value from the result first, then the arguments. Use
    fields_to_compare={"record_field": "argument"} when the names differ.
    Load the module with --app so the worker can call find or verify.
    check_now: also run the check right after the tool returns, for the run's note to the LLM.
    """
    if find is None and lookup_field is None and fields_to_compare is None:
        return _action(tool_name, system=system, verify=verify, deadline=deadline, check_now=check_now)

    try:
        if verify is not None or not callable(find):
            raise TypeError("pass a callable find or a verify function")
        parse_duration(deadline)
        if not isinstance(lookup_field, (str, dict)):
            raise TypeError("lookup_field must be a str or dict")
        if fields_to_compare is not None and not isinstance(fields_to_compare, (list, dict)):
            raise TypeError("fields_to_compare must be a list or dict")
        lookup = by_column(lookup_field)
        compare = dict(by_column(fields_to_compare or []))
        if len(lookup) != 1:
            raise ValueError("lookup_field must name one field")
        for field, argument in (*lookup.items(), *compare.items()):
            if not isinstance(field, str) or not isinstance(argument, str):
                raise TypeError("field and argument names must be str")
    except (TypeError, ValueError) as exc:
        error = exc
        return lambda fn: _leave_unchecked(fn, tool_name, error)

    [lookup_name] = lookup.values()
    compared_arguments = tuple(compare.values())
    record = _action(tool_name, system=system, verify=check_with_finder(find, lookup_name, compare),
                     deadline=deadline, saved_fields=(lookup_name, compared_arguments), check_now=check_now)
    return _require_arguments(record, tool_name, compared_arguments)


def _read(system: str, name: str, *, table: str, where: list[str] | dict, fields: list[str] | None = None,
          instance: str | None = None, env_var: str | None = None) -> Callable:
    """Remember what a read tool saw, so an action with fresh=name can tell whether it changed before the write.

    After the tool returns, the database (VERILAYS_POSTGRES or VERILAYS_MYSQL) hashes the rows of `table` that `where` selects from the tool's
    arguments, empty included: "Thursday 10:00 is free" is a read of no rows. Only the hash and the row
    count are kept, in memory, never in the store. The tool's return value doesn't change, and a database
    that's down only leaves the read unremembered, with a warning.

    where: ["doctor_id", "day"], or {"doctor": "doctor_id"} (column: argument) when the names differ.
    fields: the columns that count; leave it out to count every column of a selected row.
    """
    try:
        spec = Read(name=name, system=system, table=table, where=where, fields=fields, instance=instance,
                    env_var=env_var)
    except (TypeError, ValueError) as e:
        error = e
        return lambda fn: _leave_unchecked(fn, name, error)

    def decorate(fn):
        takes = inspect.signature(fn).parameters
        missing = [argument for argument in spec.where.values() if argument not in takes]
        if missing:
            return _leave_unchecked(fn, name, f"where names {missing}, which {fn.__name__} doesn't take")
        if name in _read_specs:
            log.warning("verilays.read %r is defined twice; actions with fresh=%r use the last one", name, name)
        _read_specs[name] = spec
        sig = inspect.signature(fn)

        def arguments_of(args, kwargs):
            bound = sig.bind(*args, **kwargs)
            bound.apply_defaults()
            return dict(bound.arguments)

        if inspect.iscoroutinefunction(fn):
            @functools.wraps(fn)
            async def wrapper(*args, **kwargs):
                result = await fn(*args, **kwargs)
                await asyncio.to_thread(_fingerprint_read, spec, arguments_of(args, kwargs))
                return result
        else:
            @functools.wraps(fn)
            def wrapper(*args, **kwargs):
                result = fn(*args, **kwargs)
                _fingerprint_read(spec, arguments_of(args, kwargs))
                return result
        return wrapper

    return decorate


class _Read:
    """verilays.read.postgres(name, ...) and verilays.read.mysql(name, ...): remember what a read tool saw,
    for actions with fresh=name."""
    postgres = staticmethod(functools.partial(_read, "postgres"))
    mysql = staticmethod(functools.partial(_read, "mysql"))


read = _Read()


class _Action:
    """Record actions with a built-in Postgres, MySQL or MongoDB check or an app-provided finder or verifier."""
    __call__ = staticmethod(_action)
    postgres = staticmethod(_postgres)
    mysql = staticmethod(_mysql)
    mongodb = staticmethod(_mongodb)
    google_calendar = staticmethod(_google_calendar)
    stripe = staticmethod(_stripe)
    mews = staticmethod(_mews)
    custom = staticmethod(_custom)


action = _Action()


class _LangGraph:
    """verilays.langgraph(...) and verilays.langgraph.postgres(...), for a LangGraph node.

    The same as verilays.action, except the checked fields are read from the node's state, its first argument.
    A new system added to _Action gets its line here too.
    """
    __call__ = staticmethod(functools.partial(_action, from_state=True))
    postgres = staticmethod(functools.partial(_postgres, from_state=True))
    mysql = staticmethod(functools.partial(_mysql, from_state=True))
    mongodb = staticmethod(functools.partial(_mongodb, from_state=True))
    google_calendar = staticmethod(functools.partial(_google_calendar, from_state=True))
    stripe = staticmethod(functools.partial(_stripe, from_state=True))
    mews = staticmethod(functools.partial(_mews, from_state=True))

    def __getattr__(self, name):
        # Summary and summary_node import langchain, an optional dependency: loaded on first use.
        if name in ("Summary", "summary_node"):
            from verilays import langgraph_summary
            return getattr(langgraph_summary, name)
        raise AttributeError(name)


langgraph = _LangGraph()
