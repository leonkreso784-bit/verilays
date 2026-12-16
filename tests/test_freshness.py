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
    # Tests here call start_run(), which sets this thread's run; each test starts, and leaves, outside any run.
    reads, checks = verilays._reads.set(None), verilays._checks.set(None)
    yield bookings
    verilays._reads.reset(reads)
    verilays._checks.reset(checks)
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


# ---- fresh="<read>": input that isn't in the tool's arguments (#205 2/4) ----

@pytest.fixture
def slots(products, monkeypatch):
    """A clinic's booked slots: a free slot is one with no row. Each test starts with an empty memory of reads."""
    products.execute("DROP TABLE IF EXISTS slots")
    products.execute("CREATE TABLE slots (id serial PRIMARY KEY, doctor_id int, day date, hour int, patient text)")
    monkeypatch.setattr(verilays, "_process_reads", verilays.collections.OrderedDict())
    yield products
    products.execute("DROP TABLE slots")


def book_slot_row(doctor_id, day, hour, patient="walk-in"):
    with psycopg.connect(DSN) as conn:
        return conn.execute("INSERT INTO slots (doctor_id, day, hour, patient) VALUES (%s, %s, %s, %s) RETURNING id",
                            (doctor_id, day, hour, patient)).fetchone()[0]


@verilays.read.postgres("doctor_day", table="slots", where=["doctor_id", "day"])
def free_hours(doctor_id, day):
    with psycopg.connect(DSN) as conn:
        taken = {r[0] for r in conn.execute("SELECT hour FROM slots WHERE doctor_id = %s AND day = %s",
                                            (doctor_id, day))}
    return [h for h in range(9, 17) if h not in taken]


@verilays.action.postgres(table="slots", lookup_field="id", fields_to_compare=["doctor_id", "hour"], fresh="doctor_day")
def book_slot(doctor_id, day, hour, patient):
    return {"id": book_slot_row(doctor_id, day, hour, patient)}


def test_a_free_slot_still_free_at_the_write_is_fresh_even_though_the_read_saw_no_rows(slots):
    assert 10 in free_hours(doctor_id=7, day="2027-01-14")  # an empty day: the read saw no rows

    book_slot(doctor_id=7, day="2027-01-14", hour=10, patient="Ana")

    freshness = only_action(slots)["input_freshness"]
    assert freshness["freshness"] == "fresh"
    assert (freshness["rows_read"], freshness["rows_now"]) == (0, 0)  # the tool's own booking came after


def test_a_slot_booked_by_hand_between_the_read_and_the_write_is_stale(slots):
    free_hours(doctor_id=7, day="2027-01-14")
    book_slot_row(7, "2027-01-14", 10, patient="booked at the desk")  # a person books it a minute later

    book_slot(doctor_id=7, day="2027-01-14", hour=10, patient="Ana")

    freshness = only_action(slots)["input_freshness"]
    assert freshness["freshness"] == "stale"
    assert freshness["read"] == "doctor_day"
    assert (freshness["rows_read"], freshness["rows_now"]) == (0, 1)


def test_a_changed_row_with_the_same_count_is_stale(slots):
    book_slot_row(7, "2027-01-14", 9)
    free_hours(doctor_id=7, day="2027-01-14")
    with psycopg.connect(DSN) as conn:
        conn.execute("UPDATE slots SET hour = 10")  # moved, not added: same count, different rows

    book_slot(doctor_id=7, day="2027-01-14", hour=11, patient="Ana")

    freshness = only_action(slots)["input_freshness"]
    assert freshness["freshness"] == "stale"
    assert (freshness["rows_read"], freshness["rows_now"]) == (1, 1)


def test_values_that_would_read_the_same_joined_with_commas_are_different_rows(slots):
    book_slot_row(7, "2027-01-14", 9, patient="x")
    free_hours(doctor_id=7, day="2027-01-14")
    with psycopg.connect(DSN) as conn:
        conn.execute("UPDATE slots SET hour = NULL, patient = '9,x'")

    book_slot(doctor_id=7, day="2027-01-14", hour=10, patient="Ana")

    assert only_action(slots)["input_freshness"]["freshness"] == "stale"


def test_a_change_outside_the_rows_the_read_selected_is_not_stale(slots):
    free_hours(doctor_id=7, day="2027-01-14")
    book_slot_row(8, "2027-01-14", 10)  # another doctor
    book_slot_row(7, "2027-01-15", 10)  # another day

    book_slot(doctor_id=7, day="2027-01-14", hour=10, patient="Ana")

    assert only_action(slots)["input_freshness"]["freshness"] == "fresh"


def test_fields_limits_which_columns_count(slots):
    @verilays.read.postgres("doctor_day_hours", table="slots", where=["doctor_id", "day"], fields=["hour"])
    def taken_hours(doctor_id, day):
        return []

    @verilays.action.postgres(table="slots", lookup_field="id", fields_to_compare=["hour"], fresh="doctor_day_hours")
    def book_by_hours(doctor_id, day, hour):
        return {"id": book_slot_row(doctor_id, day, hour)}

    book_slot_row(7, "2027-01-14", 9, patient="old name")
    taken_hours(doctor_id=7, day="2027-01-14")
    with psycopg.connect(DSN) as conn:
        conn.execute("UPDATE slots SET patient = 'new name'")  # not a counted column

    book_by_hours(doctor_id=7, day="2027-01-14", hour=11)

    assert only_action(slots)["input_freshness"]["freshness"] == "fresh"


def test_a_write_with_no_read_for_its_values_is_unknown(slots):
    free_hours(doctor_id=7, day="2027-01-14")

    book_slot(doctor_id=7, day="2027-01-15", hour=10, patient="Ana")  # a day the agent never read

    freshness = only_action(slots)["input_freshness"]
    assert freshness["freshness"] == "unknown"
    assert freshness["reason"] == "doctor_day wasn't read for these values"


def test_nothing_from_the_rows_reaches_the_store_or_the_memory(slots):
    book_slot_row(7, "2027-01-14", 9, patient="Zdenka Horvat")
    free_hours(doctor_id=7, day="2027-01-14")
    book_slot_row(7, "2027-01-14", 10, patient="Marko Babić")

    book_slot(doctor_id=7, day="2027-01-14", hour=11, patient="Ana")

    assert "Zdenka" not in json.dumps(only_action(slots), default=str)
    [memory] = verilays._process_reads.values()
    assert set(memory) == {"rows", "hash"}
    assert "Zdenka" not in json.dumps(memory)


def test_start_run_keeps_each_runs_reads_apart(slots):
    import contextvars

    verilays.start_run()
    free_hours(doctor_id=7, day="2027-01-14")  # this run read the day while it was empty
    book_slot_row(7, "2027-01-14", 10)

    def another_run():
        verilays.start_run()
        free_hours(doctor_id=7, day="2027-01-14")  # read after the booking: its own memory, not ours

    contextvars.copy_context().run(another_run)
    book_slot(doctor_id=7, day="2027-01-14", hour=10, patient="Ana")

    assert only_action(slots)["input_freshness"]["freshness"] == "stale"
    assert verilays._process_reads == {}  # inside a run nothing goes to the process's memory


def test_a_read_whose_database_is_down_returns_unchanged_and_the_write_is_unknown(slots, monkeypatch, caplog):
    monkeypatch.setenv("VERILAYS_POSTGRES", "postgresql://verilays:verilays@localhost:1/verilays")

    with caplog.at_level(logging.WARNING, logger="verilays"):
        assert free_hours(doctor_id=7, day="2027-01-14") == list(range(9, 17))
        book_slot(doctor_id=7, day="2027-01-14", hour=10, patient="Ana")

    assert only_action(slots)["input_freshness"]["freshness"] == "unknown"
    assert "doctor_day not remembered" in caplog.text


def test_an_async_read_is_remembered(slots):
    @verilays.read.postgres("doctor_day_async", table="slots", where=["doctor_id", "day"])
    async def free_hours_async(doctor_id, day):
        return []

    @verilays.action.postgres(table="slots", lookup_field="id", fields_to_compare=["hour"], fresh="doctor_day_async")
    def book_after_async(doctor_id, day, hour):
        return {"id": book_slot_row(doctor_id, day, hour)}

    asyncio.run(free_hours_async(doctor_id=7, day="2027-01-14"))
    book_slot_row(7, "2027-01-14", 10)
    book_after_async(doctor_id=7, day="2027-01-14", hour=10)

    assert only_action(slots)["input_freshness"]["freshness"] == "stale"


def test_check_now_and_the_report_name_the_read_whose_rows_changed(slots, monkeypatch):
    monkeypatch.setattr(verilays, "CHECK_NOW_SECONDS", 0.5)

    @verilays.action.postgres(table="slots", lookup_field="id", fields_to_compare=["hour"], check_now=True,
                              fresh="doctor_day")
    def book_now(doctor_id, day, hour):
        return {"id": book_slot_row(doctor_id, day, hour)}

    verilays.start_run()
    free_hours(doctor_id=7, day="2027-01-14")
    book_slot_row(7, "2027-01-14", 10)
    book_now(doctor_id=7, day="2027-01-14", hour=10)

    assert "rows read by doctor_day changed before the write (0 → 1 rows)" in verilays.summary()
    slots.execute("UPDATE verilays_actions SET status = 'verified'")
    assert "rows read by doctor_day changed before the write (0 → 1 rows)" in report(DSN)


def test_fresh_naming_a_read_that_doesnt_exist_is_unknown_and_the_tool_runs(slots, caplog):
    @verilays.action.postgres(table="slots", lookup_field="id", fields_to_compare=["hour"], fresh="no_such_read")
    def book_unknown(doctor_id, day, hour):
        return {"id": book_slot_row(doctor_id, day, hour)}

    with caplog.at_level(logging.WARNING, logger="verilays"):
        assert book_unknown(doctor_id=7, day="2027-01-14", hour=10) == {"id": 1}

    assert only_action(slots)["input_freshness"]["freshness"] == "unknown"
    assert "no verilays.read named 'no_such_read'" in caplog.text


def test_a_write_without_the_reads_where_arguments_is_unknown(slots, caplog):
    @verilays.action.postgres(table="slots", lookup_field="id", fields_to_compare=["hour"], fresh="doctor_day")
    def book_without_day(doctor_id, hour):
        return {"id": book_slot_row(doctor_id, "2027-01-14", hour)}

    with caplog.at_level(logging.WARNING, logger="verilays"):
        book_without_day(doctor_id=7, hour=10)

    assert only_action(slots)["input_freshness"]["freshness"] == "unknown"
    assert "selects by 'day', which book_without_day doesn't take" in caplog.text


def test_a_read_whose_where_names_an_argument_it_doesnt_take_runs_unremembered(slots, caplog):
    with caplog.at_level(logging.WARNING, logger="verilays"):
        @verilays.read.postgres("by_room", table="slots", where=["room"])
        def free_rooms(doctor_id):
            return [1]

    assert free_rooms(doctor_id=7) == [1]
    assert "by_room" not in verilays._read_specs
    assert "where names ['room'], which free_rooms doesn't take" in caplog.text


@pytest.mark.parametrize("bad", [
    dict(name="", table="slots", where=["day"]),
    dict(name="r", table="slots", where=[]),        # would count every row of the table
    dict(name="r", table="slots", where=["day"], fields=[]),
    dict(name="r", table="slots", where="day"),     # where is a list or dict
    dict(name="r", table="slots", where=["day"], instance="a", env_var="B"),
])
def test_a_wrong_read_setting_fails_when_the_spec_is_built(bad):
    with pytest.raises((TypeError, ValueError)):
        verilays.freshness.Read(**bad)


def test_where_values_that_are_lists_or_dates_dont_break_the_tools(slots):
    @verilays.read.postgres("by_doctors", table="slots", where={"doctor_id": "doctor"})
    def free_for(doctor):
        return []

    @verilays.action.postgres(table="slots", lookup_field="id", fields_to_compare=["hour"], fresh="by_doctors")
    def book_for(doctor, hour):
        return {"id": book_slot_row(7, "2027-01-14", hour)}

    assert free_for(doctor=[7, 8]) == []          # a list can't be a SQL value here: the read runs unremembered
    assert book_for(doctor=[7, 8], hour=10) == {"id": 1}
    assert only_action(slots)["input_freshness"]["freshness"] == "unknown"


def test_a_date_string_in_the_read_matches_a_date_in_the_write(slots):
    import datetime

    free_hours(doctor_id=7, day="2027-01-14")
    book_slot(doctor_id=7, day=datetime.date(2027, 1, 14), hour=10, patient="Ana")

    assert only_action(slots)["input_freshness"]["freshness"] == "fresh"


# ---- MySQL (#205 3/4) ----

from tests.conftest import MYSQL_DSN, mysql_conn  # noqa: E402


@pytest.fixture
def mysql_products(mysql_bookings, products, monkeypatch):
    """The same products and slots, in MySQL; the actions' own store stays in Postgres."""
    monkeypatch.setenv("VERILAYS_MYSQL", MYSQL_DSN)
    monkeypatch.setattr(verilays, "_process_reads", verilays.collections.OrderedDict())
    with mysql_bookings.cursor() as cursor:
        cursor.execute("DROP TABLE IF EXISTS products")
        cursor.execute("CREATE TABLE products (id INT PRIMARY KEY, sku VARCHAR(20), price INT, note VARCHAR(20))")
        cursor.execute("INSERT INTO products VALUES (42, 'mug', %s, 'a')", (PRICE,))
        cursor.execute("DROP TABLE IF EXISTS slots")
        cursor.execute("CREATE TABLE slots (id INT AUTO_INCREMENT PRIMARY KEY, doctor_id INT, day DATE, hour INT,"
                       " patient VARCHAR(40))")
    yield mysql_bookings
    with mysql_bookings.cursor() as cursor:
        cursor.execute("DROP TABLE products")
        cursor.execute("DROP TABLE slots")


def mysql_exec(query, args=()):
    conn = mysql_conn()
    with conn.cursor() as cursor:
        cursor.execute(query, args)
        last = cursor.lastrowid
    conn.close()
    return last


@verilays.action.mysql(table="bookings", lookup_field="id", fields_to_compare=["room"],
                       fresh=verilays.Input(table="products", key={"id": "product_id"}, fields=["price"]))
def mysql_charge(room, product_id, price):
    return {"id": mysql_exec("INSERT INTO bookings (room) VALUES (%s)", (room,))}


def test_mysql_an_unchanged_input_is_fresh(mysql_products, products):
    mysql_charge(room=4, product_id=42, price=PRICE)

    assert only_action(products)["input_freshness"]["freshness"] == "fresh"


def test_mysql_a_changed_input_is_stale_naming_only_the_field(mysql_products, products):
    mysql_exec("UPDATE products SET price = %s WHERE id = 42", (NEW_PRICE,))

    mysql_charge(room=4, product_id=42, price=PRICE)

    row = only_action(products)
    assert row["input_freshness"]["changed"] == ["price"]
    assert str(NEW_PRICE) not in json.dumps(row, default=str)


def test_mysql_a_deleted_source_row_is_stale(mysql_products, products):
    mysql_exec("DELETE FROM products WHERE id = 42")

    mysql_charge(room=4, product_id=42, price=PRICE)

    assert only_action(products)["input_freshness"]["row_gone"] is True


def test_mysql_a_database_that_is_down_is_unknown_and_the_tool_runs(mysql_products, products, monkeypatch):
    monkeypatch.setenv("VERILAYS_MYSQL", "mysql://verilays:verilays@127.0.0.1:1/verilays")

    assert mysql_charge(room=4, product_id=42, price=PRICE) == {"id": 1}

    assert only_action(products)["input_freshness"]["freshness"] == "unknown"


@verilays.read.mysql("mysql_doctor_day", table="slots", where=["doctor_id", "day"])
def mysql_free_hours(doctor_id, day):
    return []


@verilays.action.mysql(table="slots", lookup_field="id", fields_to_compare=["hour"], fresh="mysql_doctor_day")
def mysql_book_slot(doctor_id, day, hour):
    return {"id": mysql_exec("INSERT INTO slots (doctor_id, day, hour) VALUES (%s, %s, %s)", (doctor_id, day, hour))}


def test_mysql_a_free_slot_still_free_is_fresh_and_one_booked_by_hand_is_stale(mysql_products, products):
    mysql_free_hours(doctor_id=7, day="2027-01-14")
    mysql_book_slot(doctor_id=7, day="2027-01-14", hour=10)
    mysql_free_hours(doctor_id=7, day="2027-01-15")
    mysql_exec("INSERT INTO slots (doctor_id, day, hour) VALUES (7, '2027-01-15', 10)")  # booked at the desk
    mysql_book_slot(doctor_id=7, day="2027-01-15", hour=10)

    first, second = products.execute("SELECT input_freshness FROM verilays_actions ORDER BY created_at").fetchall()
    assert first["input_freshness"]["freshness"] == "fresh"
    assert second["input_freshness"]["freshness"] == "stale"
    assert (second["input_freshness"]["rows_read"], second["input_freshness"]["rows_now"]) == (0, 1)


def test_mysql_values_that_would_read_the_same_joined_with_commas_are_different_rows(mysql_products, products):
    mysql_exec("INSERT INTO slots (doctor_id, day, hour, patient) VALUES (7, '2027-01-14', 9, 'x')")
    mysql_free_hours(doctor_id=7, day="2027-01-14")
    # Joined with commas, skipping NULLs, both rows read "1,7,2027-01-14,9,x".
    mysql_exec("UPDATE slots SET hour = NULL, patient = '9,x'")

    mysql_book_slot(doctor_id=7, day="2027-01-14", hour=10)

    assert only_action(products)["input_freshness"]["freshness"] == "stale"


def test_mysql_a_change_in_the_last_of_many_rows_is_seen(mysql_products, products):
    # Past GROUP_CONCAT's default 1024 bytes, which would hash only the first rows.
    for hour in range(200):
        mysql_exec("INSERT INTO slots (doctor_id, day, hour, patient) VALUES (7, '2027-01-14', %s, 'x')", (hour,))
    mysql_free_hours(doctor_id=7, day="2027-01-14")
    mysql_exec("UPDATE slots SET patient = 'y' WHERE hour = 199")

    mysql_book_slot(doctor_id=7, day="2027-01-14", hour=300)

    freshness = only_action(products)["input_freshness"]
    assert freshness["freshness"] == "stale"
    assert (freshness["rows_read"], freshness["rows_now"]) == (200, 200)


def test_mysql_fields_limits_which_columns_count(mysql_products, products):
    @verilays.read.mysql("mysql_hours", table="slots", where=["doctor_id", "day"], fields=["hour"])
    def mysql_taken_hours(doctor_id, day):
        return []

    @verilays.action.mysql(table="slots", lookup_field="id", fields_to_compare=["hour"], fresh="mysql_hours")
    def mysql_book_by_hours(doctor_id, day, hour):
        return {"id": mysql_exec("INSERT INTO slots (doctor_id, day, hour) VALUES (%s, %s, %s)",
                                 (doctor_id, day, hour))}

    mysql_exec("INSERT INTO slots (doctor_id, day, hour, patient) VALUES (7, '2027-01-14', 9, 'old')")
    mysql_taken_hours(doctor_id=7, day="2027-01-14")
    mysql_exec("UPDATE slots SET patient = 'new'")

    mysql_book_by_hours(doctor_id=7, day="2027-01-14", hour=11)

    assert only_action(products)["input_freshness"]["freshness"] == "fresh"


def test_a_write_to_postgres_can_rest_on_rows_read_from_mysql(mysql_products, slots):
    @verilays.action.postgres(table="slots", lookup_field="id", fields_to_compare=["hour"], fresh="mysql_doctor_day")
    def book_in_postgres(doctor_id, day, hour):
        return {"id": book_slot_row(doctor_id, day, hour)}

    mysql_free_hours(doctor_id=7, day="2027-01-14")
    mysql_exec("INSERT INTO slots (doctor_id, day, hour) VALUES (7, '2027-01-14', 10)")
    book_in_postgres(doctor_id=7, day="2027-01-14", hour=10)

    # The recheck went to MySQL, where the read was made, not to the action's Postgres.
    assert only_action(slots)["input_freshness"]["freshness"] == "stale"


# ---- on_stale="raise" / on_unknown="raise": opt-in blocking (#205 4/4) ----

def blocking_charge(**options):
    """A charge tool with the given blocking options; .ran counts the times its body ran."""
    @verilays.action.postgres(table="bookings", lookup_field="id", fields_to_compare=["room"],
                              fresh=PRICE_INPUT, **options)
    def charge_blocking(room, product_id, price):
        charge_blocking.ran += 1
        return {"id": insert_booking(room)}

    charge_blocking.ran = 0
    return charge_blocking


def test_by_default_a_stale_input_never_stops_the_tool(products):
    set_price(NEW_PRICE)
    tool = blocking_charge()

    assert tool(room=4, product_id=42, price=PRICE) == {"id": 1}
    assert tool.ran == 1


def test_on_stale_raise_doesnt_run_the_tool_and_raises_naming_only_the_field(products):
    set_price(NEW_PRICE)
    tool = blocking_charge(on_stale="raise")

    with pytest.raises(verilays.StaleInput) as raised:
        tool(room=4, product_id=42, price=PRICE)

    assert tool.ran == 0  # the charge never happened
    assert str(raised.value) == ("charge_blocking didn't run: input changed before the write: price. "
                                 "Read the input again before retrying.")
    assert raised.value.input_freshness["changed"] == ["price"]
    row = only_action(products)
    assert row["status"] == "failed"  # final: the worker never looks for a write that didn't happen
    assert row["error"] == str(raised.value)
    assert row["input_freshness"]["freshness"] == "stale"
    assert str(PRICE) not in json.dumps(row, default=str)
    assert str(NEW_PRICE) not in json.dumps(row, default=str)


def test_on_stale_raise_runs_the_tool_when_the_input_is_fresh(products):
    tool = blocking_charge(on_stale="raise")

    assert tool(room=4, product_id=42, price=PRICE) == {"id": 1}
    assert tool.ran == 1


def test_on_stale_raise_still_runs_the_tool_when_the_recheck_cant_answer(products, monkeypatch):
    monkeypatch.setenv("VERILAYS_POSTGRES", "postgresql://verilays:verilays@localhost:1/verilays")
    tool = blocking_charge(on_stale="raise")

    assert tool(room=4, product_id=42, price=PRICE) == {"id": 1}  # unknown isn't stale: fail open
    assert only_action(products)["input_freshness"]["freshness"] == "unknown"


def test_on_unknown_raise_blocks_when_the_recheck_cant_answer(products, monkeypatch):
    monkeypatch.setenv("VERILAYS_POSTGRES", "postgresql://verilays:verilays@localhost:1/verilays")
    tool = blocking_charge(on_stale="raise", on_unknown="raise")

    with pytest.raises(verilays.StaleInput, match="charge_blocking didn't run: its input couldn't be rechecked"):
        tool(room=4, product_id=42, price=PRICE)

    assert tool.ran == 0
    assert only_action(products)["status"] == "failed"


def test_on_unknown_raise_alone_doesnt_block_a_stale_input(products):
    set_price(NEW_PRICE)
    tool = blocking_charge(on_unknown="raise")

    assert tool(room=4, product_id=42, price=PRICE) == {"id": 1}  # each setting blocks only its own case
    assert only_action(products)["input_freshness"]["freshness"] == "stale"


def test_on_stale_raise_blocks_a_slot_booked_between_the_read_and_the_write(slots):
    booked = []

    @verilays.action.postgres(table="slots", lookup_field="id", fields_to_compare=["hour"], fresh="doctor_day",
                              on_stale="raise")
    def book_or_refuse(doctor_id, day, hour):
        booked.append(hour)
        return {"id": book_slot_row(doctor_id, day, hour)}

    free_hours(doctor_id=7, day="2027-01-14")
    book_slot_row(7, "2027-01-14", 10, patient="booked at the desk")

    with pytest.raises(verilays.StaleInput, match=r"rows read by doctor_day changed before the write \(0 → 1 rows\)"):
        book_or_refuse(doctor_id=7, day="2027-01-14", hour=10)
    assert booked == []  # no double booking


def test_on_stale_raise_blocks_an_async_tool(products):
    set_price(NEW_PRICE)
    ran = []

    @verilays.action.postgres(table="bookings", lookup_field="id", fields_to_compare=["room"], fresh=PRICE_INPUT,
                              on_stale="raise")
    async def charge_async_blocking(room, product_id, price):
        ran.append(room)
        return {"id": insert_booking(room)}

    with pytest.raises(verilays.StaleInput):
        asyncio.run(charge_async_blocking(room=4, product_id=42, price=PRICE))
    assert ran == []


def test_on_stale_raise_blocks_on_mysql(mysql_products, products):
    ran = []

    @verilays.action.mysql(table="bookings", lookup_field="id", fields_to_compare=["room"], on_stale="raise",
                           fresh=verilays.Input(table="products", key={"id": "product_id"}, fields=["price"]))
    def mysql_charge_blocking(room, product_id, price):
        ran.append(room)
        return {"id": mysql_exec("INSERT INTO bookings (room) VALUES (%s)", (room,))}

    mysql_exec("UPDATE products SET price = %s WHERE id = 42", (NEW_PRICE,))
    with pytest.raises(verilays.StaleInput):
        mysql_charge_blocking(room=4, product_id=42, price=PRICE)
    assert ran == []


@pytest.mark.parametrize("options, message", [
    (dict(fresh=PRICE_INPUT, on_stale="block"), "on_stale must be one of"),
    (dict(fresh=PRICE_INPUT, on_unknown=True), "on_unknown must be one of"),
    (dict(on_stale="raise"), "on_stale='raise' needs fresh="),
])
def test_a_wrong_blocking_setting_leaves_the_tool_unchecked_and_running(products, caplog, options, message):
    with caplog.at_level(logging.WARNING, logger="verilays"):
        @verilays.action.postgres(table="bookings", lookup_field="id", fields_to_compare=["room"], **options)
        def charge_misconfigured(room, product_id, price):
            return {"id": insert_booking(room)}

    set_price(NEW_PRICE)
    assert charge_misconfigured(room=4, product_id=42, price=PRICE) == {"id": 1}  # fail open: never blocks
    assert message in caplog.text
