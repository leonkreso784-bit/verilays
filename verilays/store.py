import datetime
import json
import re
from enum import Enum
from functools import partial
import logging

import psycopg
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb

log = logging.getLogger(__name__)


def plain_postgres_url(url):
    """postgresql+psycopg://… (SQLAlchemy's form, any driver) → postgresql://…, the form libpq reads.

    Any other URL comes back unchanged.
    """
    return re.sub(r"^postgres(ql)?\+\w+://", "postgresql://", url)


CREATE_TABLE = """
CREATE TABLE IF NOT EXISTS verilays_actions (
    action_id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    run_id text,
    span_id text,
    action_type text NOT NULL,
    system text NOT NULL,
    entity_key text,
    params jsonb NOT NULL,
    result jsonb,
    error text,
    status text NOT NULL,
    evidence jsonb,
    "check" jsonb,
    checker_version text,
    duplicate_of uuid,
    input_freshness jsonb,
    attempts int NOT NULL DEFAULT 0,
    next_check_at timestamptz,
    deadline_at timestamptz NOT NULL,
    notified boolean NOT NULL DEFAULT false,
    cloud_sent boolean NOT NULL DEFAULT false,
    otel_exported boolean NOT NULL DEFAULT false,
    created_at timestamptz NOT NULL DEFAULT now(),
    updated_at timestamptz NOT NULL DEFAULT now()
)
"""

# The duplicate lookup reads one tool's rows from the last duplicate_window.
CREATE_INDEX = """
CREATE INDEX IF NOT EXISTS verilays_actions_type_created ON verilays_actions (action_type, created_at)
"""

# Stores created before checker_version existed get the column; verdicts already stored keep NULL.
ADD_CHECKER_VERSION = """
ALTER TABLE verilays_actions ADD COLUMN IF NOT EXISTS checker_version text
"""

# Stores created before the OTLP export existed get the column; their final rows are then exported once.
ADD_OTEL_EXPORTED = """
ALTER TABLE verilays_actions ADD COLUMN IF NOT EXISTS otel_exported boolean NOT NULL DEFAULT false
"""

# Stores created before the cloud sender existed get the column; their final rows are then sent once.
ADD_CLOUD_SENT = """
ALTER TABLE verilays_actions ADD COLUMN IF NOT EXISTS cloud_sent boolean NOT NULL DEFAULT false
"""

# Stores created before fresh=Input(...) existed get the column; their rows keep NULL (no input rechecked).
ADD_INPUT_FRESHNESS = """
ALTER TABLE verilays_actions ADD COLUMN IF NOT EXISTS input_freshness jsonb
"""


def _json_default(value):
    """A value json can't write: an Enum as its value, what the tool writes to the column;
    anything else (dates, Decimals, ...) as its str()."""
    if isinstance(value, Enum):
        return value.value
    return str(value)


_jsonb = partial(Jsonb, dumps=partial(json.dumps, default=_json_default))


def create_table(dsn):
    try:
        with psycopg.connect(dsn) as conn:
            conn.execute(CREATE_TABLE)
            conn.execute(CREATE_INDEX)
            conn.execute(ADD_CHECKER_VERSION)
            conn.execute(ADD_OTEL_EXPORTED)
            conn.execute(ADD_CLOUD_SENT)
            conn.execute(ADD_INPUT_FRESHNESS)
    except Exception as e:
        log.warning("failed to create verilays tables: %s", e)

def insert_action(dsn, action_type, system, params, result, deadline=datetime.timedelta(minutes=1),
                  status="pending", error=None, check=None, run_id=None, span_id=None, input_freshness=None):
    """Insert one action and return its row, as the worker reads it."""
    # shortcut: one connection per call; add a pool if tool-call latency shows it.
    with psycopg.connect(dsn, connect_timeout=5, row_factory=dict_row) as conn:
        return conn.execute(
            """INSERT INTO verilays_actions
               (action_type, system, params, result, status, next_check_at, deadline_at, error, "check", run_id, span_id,
                input_freshness)
               VALUES (%s, %s, %s, %s, %s, now(), now() + %s, %s, %s, %s, %s, %s) RETURNING *""",
            (action_type, system, _jsonb(params), _jsonb(result), status, deadline, error,
             _jsonb(check) if check else None, run_id, span_id,
             _jsonb(input_freshness) if input_freshness else None),
        ).fetchone()
