import contextlib
from collections.abc import Callable
from dataclasses import dataclass

import psycopg
from psycopg import sql
from psycopg.rows import dict_row

from verilays.checks import CheckResult, ConfigError, by_column, lookup_value
from verilays.store import plain_postgres_url
from verilays.systems.base import System
from verilays.systems.db import DBCheck

VERILAYS_POSTGRES_ENV = "VERILAYS_POSTGRES"


@dataclass(kw_only=True)
class PostgresCheck(DBCheck):
    """What action.postgres saves in the action's `check`, and what the worker reads back."""
    table: str


def pg_row_matches(connect: Callable, table: str, lookup_field: str | dict, fields_to_compare: list | dict,
                   exists: bool = True, expected: dict | None = None) -> Callable:
    """Check that exactly one row in `table` matches `lookup_field` and has the `fields_to_compare` values.

    lookup_field: "id" finds the row where column id = result["id"], or params["id"]
    when the result has no "id" (an update or cancel tool that was given the id).
    {"id": "booking_id"} finds column id = result["booking_id"] (or params["booking_id"]).
    fields_to_compare: ["room"] checks that column room = params["room"];
    {"room_id": "room"} checks that column room_id = params["room"].
    expected: {"status": "cancelled"} checks column status = "cancelled", for a value the tool
    sets that isn't one of its arguments. A field in both wins from expected.
    exists=False: for a delete tool. Verified once the row is gone; while it's still there
    the action stays pending until the deadline, then the worker marks it mismatch.
    """
    def check(params, result, ctx):
        # Read here, not when pg_row_matches is called: a bad setting must fail in the worker, not the agent.
        [(lookup_column, lookup_name)] = by_column(lookup_field).items()
        compare = by_column(fields_to_compare)

        lookup = lookup_value(params, result, lookup_name)
        key = {lookup_column: lookup}
        want = {**{column: params[argument] for column, argument in compare.items()}, **(expected or {})}
        # Postgres does the comparing, so "10:00" matches a time column holding 10:00:00.
        # Each field comes back twice: room (the DB value) and room_matches (True/False).
        query = sql.SQL("SELECT {cols} FROM {table} WHERE {where} LIMIT 2").format(
            cols=sql.SQL(", ").join(
                sql.SQL("{c}::text AS {c}, {c} IS NOT DISTINCT FROM %s AS {m}").format(
                    c=sql.Identifier(f), m=sql.Identifier(f + "_matches"))
                for f in want
            ) if want else sql.SQL("1"),
            table=sql.Identifier(table),
            where=sql.SQL("{} = %s").format(sql.Identifier(lookup_column)),
        )
        with connect() as conn:
            rows = conn.cursor(row_factory=dict_row).execute(
                query, [*want.values(), lookup]
            ).fetchall()

        if not exists:
            return CheckResult.not_found(key=key, still_exists=True) if rows else CheckResult.verified(key=key)
        if not rows:
            return CheckResult.not_found(key=key)
        if len(rows) > 1:
            return CheckResult.ambiguous(key=key, rows=">1")
        row = rows[0]
        diff = {}
        for f in want:
            if not row[f + "_matches"]:
                diff[f] = {"expected": want[f], "got": row[f]}

        if diff:
            return CheckResult.mismatch(key=key, diff=diff)
        return CheckResult.verified(key=key)  # no row values: they'd only repeat what matched

    return check


# A check is a lookup by key, normally a few ms; past this the database is stuck, not slow.
CHECK_TIMEOUT_SECONDS = 5


class Postgres(System):
    env_prefix = VERILAYS_POSTGRES_ENV
    check_class = PostgresCheck

    def connect(self, value, env):
        try:
            # autocommit: a failed query (say, a wrong table) must not abort the next row's check.
            # read_only: Postgres refuses writes here even if the URL's user is allowed to write.
            return psycopg.connect(
                plain_postgres_url(value), autocommit=True, connect_timeout=CHECK_TIMEOUT_SECONDS,
                options=f"-c statement_timeout={CHECK_TIMEOUT_SECONDS}s -c default_transaction_read_only=on")
        except psycopg.ProgrammingError:
            # psycopg's message repeats the whole URL, password included.
            raise ConfigError(f"{env} must look like postgresql://user:password@host:5432/database") from None
        except psycopg.OperationalError as e:
            # The server answered and refused the login or the database: a setting to fix, not an outage.
            # psycopg gives no error code at connect, so the server's English message is matched; a restart's
            # "FATAL: the database system is starting up" matches none of these and stays down.
            refused = ("password authentication failed", "does not exist", "no pg_hba.conf entry")
            message = str(e)
            if not any(phrase in message for phrase in refused):
                raise
            reason = message.split("FATAL:")[-1].strip()
            raise ConfigError(f"the database in {env} refused the connection: {reason}") from None

    def check(self, client, check, params, result, row):
        # nullcontext: pg_row_matches's `with` uses the pass's connection without closing it.
        check_row = pg_row_matches(lambda: contextlib.nullcontext(client), check.table, check.lookup_field,
                                   check.fields_to_compare, check.exists, check.expected)
        return check_row(params, result, row)

    def input_changed(self, client, fresh, arguments):
        """Which of fresh.fields differ in the source row now from the tool's arguments: for fresh=Input(...).

        {"rows": n, "changed": [columns]}. Postgres does the comparing, as in pg_row_matches, so only
        True/False comes back, never a value from the row.
        """
        [(key_column, key_argument)] = fresh.key.items()
        columns = list(fresh.fields)
        query = sql.SQL("SELECT {cols} FROM {table} WHERE {key} = %s LIMIT 2").format(
            cols=sql.SQL(", ").join(
                sql.SQL("{c} IS NOT DISTINCT FROM %s AS {m}").format(c=sql.Identifier(c), m=sql.Identifier(f"same_{i}"))
                for i, c in enumerate(columns)),
            table=sql.Identifier(fresh.table),
            key=sql.Identifier(key_column),
        )
        values = [arguments[fresh.fields[c]] for c in columns]
        rows = client.cursor(row_factory=dict_row).execute(query, [*values, arguments[key_argument]]).fetchall()
        if len(rows) != 1:
            return {"rows": len(rows)}
        return {"rows": 1, "changed": [c for i, c in enumerate(columns) if not rows[0][f"same_{i}"]]}

    def rows_fingerprint(self, client, read, arguments):
        """The rows read.where selects now, as {"rows": n, "hash": md5 of them, None when there are none}.

        Postgres builds the hash, so no row leaves the database: two fingerprints differ when a selected
        row appeared, went or changed in a counted column. Rows are hashed in a fixed order.
        """
        columns = sql.SQL("*") if read.fields is None else sql.SQL(", ").join(map(sql.Identifier, read.fields))
        query = sql.SQL(
            "SELECT count(*) AS rows, md5(string_agg(r::text, E'\\n' ORDER BY r::text)) AS hash"
            " FROM (SELECT {cols} FROM {table} WHERE {where}) r").format(
            cols=columns,
            table=sql.Identifier(read.table),
            where=sql.SQL(" AND ").join(
                sql.SQL("{} IS NOT DISTINCT FROM %s").format(sql.Identifier(c)) for c in read.where),
        )
        found = client.cursor(row_factory=dict_row).execute(query, list(read.values(arguments))).fetchone()
        return {"rows": found["rows"], "hash": found["hash"]}

    def is_down(self, error):
        # Timed out or lost the connection. A wrong table (ProgrammingError) only fails its own row.
        return isinstance(error, psycopg.OperationalError)

    def close(self, client):
        client.close()
