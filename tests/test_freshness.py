import asyncio
import json
import logging
import time

import psycopg
import pytest

import verilays
from verilays.report import report
from tests.conftest import DSN

# Distinctive values, so a test can tell whether any of them reached the store.
PRICE = 98765
NEW_PRICE = 12345


@pytest.fixture
def products(bookings, monkeypatch):
    """The source table the agent reads prices from, next to the bookings it writes."""
    monkeypatch.setenv("VERILAYS_POSTGRES", DSN)
    bookings.execute("DROP TABLE IF EXISTS products")
    bookings.execute("CREATE TABLE products (id int PRIMARY KEY, sku text, price int, note text)")
    bookings.execute("INSERT INTO products VALUES (42, 'mug', %s, 'a')", (PRICE,))
    yield bookings
    bookings.execute("DROP TABLE products")
    for connections in verilays._connections.values():
        for conn in connections.values():
            conn.close()
    verilays._connections.clear()
    verilays._warned_no_run.clear()


def set_price(price, product_id=42):
    with psycopg.connect(DSN) as conn:
        conn.execute("UPDATE products SET price = %s WHERE id = %s", (price, product_id))


def insert_booking(room):
    with psycopg.connect(DSN) as conn:
        return conn.execute("INSERT INTO bookings (room) VALUES (%s) RETURNING id", (room,)).fetchone()[0]


PRICE_INPUT = verilays.Input(table="products", key={"id": "product_id"}, fields=["price"])


@verilays.action.postgres(table="bookings", lookup_field="id", fields_to_compare=["room"], fresh=PRICE_INPUT)
def charge(room, product_id, price):
    return {"id": insert_booking(room)}


def only_action(db):
    [row] = db.execute("SELECT * FROM verilays_actions").fetchall()
    return row


def test_an_unchanged_input_is_fresh_and_the_tool_returns_unchanged(products):
    assert charge(room=4, product_id=42, price=PRICE) == {"id": 1}

    freshness = only_action(products)["input_freshness"]
    assert freshness["freshness"] == "fresh"
    assert freshness["changed"] == []


def test_an_input_changed_between_the_read_and_the_write_is_stale_naming_the_field(products):
    set_price(NEW_PRICE)  # someone changed the price after the agent read it

    charge(room=4, product_id=42, price=PRICE)

    row = only_action(products)
    assert row["input_freshness"]["freshness"] == "stale"
    assert row["input_freshness"]["changed"] == ["price"]
    assert row["status"] == "pending"  # the write itself is still checked as usual


def test_no_value_from_the_source_row_or_the_input_reaches_the_store(products):
    set_price(NEW_PRICE)

    charge(room=4, product_id=42, price=PRICE)

    stored = json.dumps(only_action(products), default=str)
    assert str(PRICE) not in stored
    assert str(NEW_PRICE) not in stored
    assert "mug" not in stored


def test_the_agents_own_write_to_the_source_row_reads_as_fresh(products):
    @verilays.action.postgres(table="products", lookup_field={"id": "product_id"}, fields_to_compare={"note": "note"},
                              fresh=verilays.Input(table="products", key={"id": "product_id"}, fields=["price"]))
    def reprice(product_id, price, note):
        # The tool itself moves the row it read; the recheck ran before, so this isn't stale input.
        with psycopg.connect(DSN) as conn:
            conn.execute("UPDATE products SET price = price + 1, note = %s WHERE id = %s", (note, product_id))
        return {"product_id": product_id}

    reprice(product_id=42, price=PRICE, note="b")

    assert only_action(products)["input_freshness"]["freshness"] == "fresh"


def test_a_change_to_a_field_that_isnt_rechecked_is_not_stale(products):
    with psycopg.connect(DSN) as conn:
        conn.execute("UPDATE products SET note = 'changed' WHERE id = 42")

    charge(room=4, product_id=42, price=PRICE)

    assert only_action(products)["input_freshness"]["freshness"] == "fresh"


def test_a_source_row_deleted_since_the_read_is_stale_with_row_gone(products):
    with psycopg.connect(DSN) as conn:
        conn.execute("DELETE FROM products WHERE id = 42")

    charge(room=4, product_id=42, price=PRICE)

    freshness = only_action(products)["input_freshness"]
    assert freshness["freshness"] == "stale"
    assert freshness["row_gone"] is True


def test_a_key_that_finds_more_than_one_row_is_unknown(products):
    products.execute("INSERT INTO products VALUES (43, 'mug', %s, 'a')", (PRICE,))

    @verilays.action.postgres(table="bookings", lookup_field="id", fields_to_compare=["room"],
                              fresh=verilays.Input(table="products", key="sku", fields=["price"]))
    def charge_by_sku(room, sku, price):
        return {"id": insert_booking(room)}

    charge_by_sku(room=4, sku="mug", price=PRICE)

    assert only_action(products)["input_freshness"]["freshness"] == "unknown"


def test_a_database_that_is_down_is_unknown_and_the_tool_still_runs(products, monkeypatch, caplog):
    monkeypatch.setenv("VERILAYS_POSTGRES", "postgresql://verilays:verilays@localhost:1/verilays")

    with caplog.at_level(logging.WARNING, logger="verilays"):
        assert charge(room=4, product_id=42, price=PRICE) == {"id": 1}

    assert only_action(products)["input_freshness"]["freshness"] == "unknown"
    assert "charge input not rechecked" in caplog.text


def test_a_missing_setting_is_unknown_and_the_tool_still_runs(products, monkeypatch, caplog):
    monkeypatch.delenv("VERILAYS_POSTGRES")

    with caplog.at_level(logging.WARNING, logger="verilays"):
        assert charge(room=4, product_id=42, price=PRICE) == {"id": 1}

    assert only_action(products)["input_freshness"]["freshness"] == "unknown"
    assert "VERILAYS_POSTGRES is not set" in caplog.text


def test_a_stuck_recheck_holds_the_tool_no_longer_than_fresh_seconds(products, monkeypatch, caplog):
    monkeypatch.setattr(verilays, "FRESH_SECONDS", 0.3)
    monkeypatch.setattr(verilays, "_read_input", lambda *args: time.sleep(2))

    started = time.monotonic()
    with caplog.at_level(logging.WARNING, logger="verilays"):
        assert charge(room=4, product_id=42, price=PRICE) == {"id": 1}

    assert time.monotonic() - started < 1.5
    assert only_action(products)["input_freshness"]["freshness"] == "unknown"
    assert "took longer than 0.3s" in caplog.text


def test_a_tool_that_raises_still_records_its_input_freshness(products):
    set_price(NEW_PRICE)

    @verilays.action.postgres(table="bookings", lookup_field="id", fields_to_compare=["room"], fresh=PRICE_INPUT)
    def charge_fails(room, product_id, price):
        raise RuntimeError("card declined")

    with pytest.raises(RuntimeError):
        charge_fails(room=4, product_id=42, price=PRICE)

    row = only_action(products)
    assert row["status"] == "failed"
    assert row["input_freshness"]["freshness"] == "stale"


def test_an_async_tool_is_rechecked_before_it_runs(products):
    set_price(NEW_PRICE)

    @verilays.action.postgres(table="bookings", lookup_field="id", fields_to_compare=["room"], fresh=PRICE_INPUT)
    async def charge_async(room, product_id, price):
        return {"id": insert_booking(room)}

    assert asyncio.run(charge_async(room=4, product_id=42, price=PRICE)) == {"id": 1}

    assert only_action(products)["input_freshness"]["changed"] == ["price"]


def test_a_langgraph_node_rechecks_the_fields_of_its_state(products):
    set_price(NEW_PRICE)

    @verilays.langgraph.postgres(table="bookings", lookup_field="id", fields_to_compare=["room"], fresh=PRICE_INPUT)
    def charge_node(state):
        return {"id": insert_booking(state["room"])}

    charge_node({"room": 4, "product_id": 42, "price": PRICE})

    assert only_action(products)["input_freshness"]["freshness"] == "stale"


def test_with_check_now_the_agent_is_told_the_input_was_stale_naming_only_the_field(products, monkeypatch):
    monkeypatch.setattr(verilays, "CHECK_NOW_SECONDS", 0.5)
    set_price(NEW_PRICE)

    @verilays.action.postgres(table="bookings", lookup_field="id", fields_to_compare=["room"], check_now=True,
                              fresh=PRICE_INPUT)
    def charge_now(room, product_id, price):
        return {"id": insert_booking(room)}

    verilays.start_run()
    charge_now(room=4, product_id=42, price=PRICE)
    note = verilays.summary()

    assert "charge_now (id 1): confirmed; input changed before the write: price" in note
    assert str(NEW_PRICE) not in note


def test_check_now_without_fresh_keeps_its_outcome_unchanged(products, monkeypatch):
    monkeypatch.setattr(verilays, "CHECK_NOW_SECONDS", 0.5)

    @verilays.action.postgres(table="bookings", lookup_field="id", fields_to_compare=["room"], check_now=True)
    def book(room):
        return {"id": insert_booking(room)}

    verilays.start_run()
    book(room=4)

    assert verilays._checks.get() == [{"tool": "book", "status": "confirmed", "evidence": {"key": {"id": 1}}}]


def test_the_report_lists_a_verified_write_built_on_stale_input(products):
    set_price(NEW_PRICE)
    charge(room=4, product_id=42, price=PRICE)
    products.execute("UPDATE verilays_actions SET status = 'verified'")

    text = report(DSN)

    assert "Needs attention" in text
    [line] = [line for line in text.splitlines() if "stale input" in line]
    assert "input changed before the write: price" in line


def test_a_tool_without_fresh_stores_no_input_freshness(products):
    @verilays.action.postgres(table="bookings", lookup_field="id", fields_to_compare=["room"])
    def book(room):
        return {"id": insert_booking(room)}

    book(room=4)

    assert only_action(products)["input_freshness"] is None


@pytest.mark.parametrize("bad", [
    dict(table="products", key={"id": "a", "sku": "b"}, fields=["price"]),  # two key columns
    dict(table="products", key="id", fields=[]),                           # nothing to recheck
    dict(table="products", key="id", fields=["price"], instance="a", env_var="B"),
    dict(table="products", key="id", fields=["price"], env_var="postgresql://u:p@h/db"),
    dict(table=7, key="id", fields=["price"]),
])
def test_a_wrong_input_setting_fails_when_the_tool_file_loads(bad):
    with pytest.raises((TypeError, ValueError)):
        verilays.Input(**bad)


def test_fresh_that_names_an_argument_the_tool_doesnt_take_leaves_the_tool_unchecked(products, caplog):
    with caplog.at_level(logging.WARNING, logger="verilays"):
        @verilays.action.postgres(table="bookings", lookup_field="id", fields_to_compare=["room"],
                                  fresh=verilays.Input(table="products", key={"id": "product_id"}, fields=["price"]))
        def charge_no_price(room, product_id):
            return {"id": insert_booking(room)}

    assert charge_no_price(room=4, product_id=42) == {"id": 1}  # runs as usual
    assert products.execute("SELECT count(*) AS n FROM verilays_actions").fetchone()["n"] == 0
    assert "fresh names ['price'], which charge_no_price doesn't take" in caplog.text


def test_fresh_that_isnt_an_input_leaves_the_tool_unchecked(products, caplog):
    with caplog.at_level(logging.WARNING, logger="verilays"):
        @verilays.action.postgres(table="bookings", lookup_field="id", fields_to_compare=["room"],
                                  fresh={"table": "products"})
        def charge_dict(room):
            return {"id": insert_booking(room)}

    assert charge_dict(room=4) == {"id": 1}
    assert "fresh must be verilays.Input(...)" in caplog.text
