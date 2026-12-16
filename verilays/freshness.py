"""fresh=Input(...): before a tool writes, check that the input it was given still matches its source.

A write can match its request exactly and still be wrong when the request was built from stale data:
the agent read a price of 100, someone changed it to 120, and the agent charged 100. The recheck reads
the source row right before the tool runs, so the agent's own write never moves it, and it compares in
the database: only which fields changed comes back, never their values, and nothing is hashed or kept.
"""
import datetime
from dataclasses import dataclass, fields

from verilays.checks import by_column
from verilays.systems.base import SystemCheck


@dataclass(kw_only=True)
class Input:
    """The source a tool's arguments came from: the row in `table` that `key` finds, and the `fields` to recheck.

    key: {"id": "product_id"} finds the row where column id = the tool's product_id argument; "id" when they share a name.
    fields: ["price"] rechecks column price against the argument price; {"price": "amount"} against the argument amount.
    instance / env_var: which database, as on the action (VERILAYS_POSTGRES by default).
    """
    table: str
    key: str | dict
    fields: list | dict
    instance: str | None = None
    env_var: str | None = None

    def __post_init__(self):
        # A wrong type fails when the tool's file loads, the same as the action's own check.
        for f in fields(self):
            value = getattr(self, f.name)
            if not isinstance(value, f.type):
                raise TypeError(f"Input {f.name} must be {getattr(f.type, '__name__', f.type)}, got {value!r}")
        self.key = by_column(self.key)
        if len(self.key) != 1:
            raise ValueError(f"Input key must name one column, got {self.key!r}")
        self.fields = by_column(self.fields)
        if not self.fields:
            raise ValueError("Input fields must name at least one column to recheck")
        for column, argument in {**self.key, **self.fields}.items():
            if not isinstance(column, str) or not isinstance(argument, str):
                raise TypeError(f"Input column and argument names must be str, got {column!r}: {argument!r}")
        if self.instance is not None and self.env_var is not None:
            raise ValueError("pass instance or env_var, not both")
        if self.env_var is not None and "://" in self.env_var:
            raise ValueError("env_var is the variable's name, like 'DATABASE_URL', not the URL")

    # The same rule as the action's check: env_var, else <prefix>_<INSTANCE>, else <prefix>.
    read_env = SystemCheck.read_env

    def arguments(self):
        """The tool arguments the recheck reads: the key's, then the fields'."""
        return [*self.key.values(), *self.fields.values()]


def now_iso():
    return datetime.datetime.now(datetime.timezone.utc).isoformat()


def judge(found):
    """A system's answer → what the action stores in input_freshness.

    found: {"rows": 0}, {"rows": 2} (the key isn't unique), or {"rows": 1, "changed": [...]}.
    """
    result = {"checked_at": now_iso()}
    if found["rows"] == 0:
        # The row the agent read is gone: what it was built on no longer holds.
        return {"freshness": "stale", "changed": [], "row_gone": True, **result}
    if found["rows"] > 1:
        return {"freshness": "unknown", "reason": "the key finds more than one row", **result}
    changed = found["changed"]
    return {"freshness": "stale" if changed else "fresh", "changed": changed, **result}


def describe(freshness):
    """The stale input in a few words, naming fields and never values; None when the input wasn't stale."""
    if not freshness or freshness.get("freshness") != "stale":
        return None
    if freshness.get("row_gone"):
        return "input row gone before the write"
    return "input changed before the write: " + ", ".join(freshness["changed"])
