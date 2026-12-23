import asyncio
import copy
import json
from datetime import datetime
from pathlib import Path

import httpx
import pytest

import booksy_bot.booking as bookingmod
from booksy_bot import timezones
from booksy_bot.booking import BookArgs, book, check
from booksy_bot.storage import Storage
from booksy_bot.timezones import SERVICE_TZ, NonexistentLocalTime
from conftest import make_client

DRY = json.loads((Path(__file__).parent / "fixtures/dry_run.json").read_text(encoding="utf-8"))  # real response, trimmed
DRY_PATH = "/core/v2/customer_api/me/appointments/business/100001/dry_run/"
BOOK_PATH = "/core/v2/customer_api/me/appointments/business/100001/"
SLOT = BookArgs.parse(["100001", "300001", "200001", "202611271400"])
NOW = datetime(2026, 11, 25, 12, 0, tzinfo=SERVICE_TZ)


@pytest.fixture(autouse=True)
def fixed_now(monkeypatch):
    monkeypatch.setattr(bookingmod, "now", lambda: NOW)


BOOKINGS = json.loads((Path(__file__).parent / "fixtures/bookings.json").read_text(encoding="utf-8"))  # real GET me/bookings


def visit(at="2026-11-27T14:00", business_id=100001):
    """One active visit in the me/bookings shape."""
    v = copy.deepcopy(BOOKINGS["bookings"][0])
    v.update(active=True, status="A", booked_from=at, appointment_uid=555)
    v["business"]["id"] = business_id
    return v


def booksy(dry=DRY, on_book=None, slots=None, business=None, visits=()):
    """dry_run echoes the requested time like the real API; on_book: Response or exception for the real POST.
    slots/business: also serve time_slots and the salon (for bot-level tests); those are not recorded in `calls`.
    visits: my active visits served by GET me/bookings (not recorded either)."""
    calls = []

    def handler(req):
        if slots is not None and req.url.path.endswith("/time_slots"):
            return httpx.Response(200, json=slots)
        if business is not None and "/businesses/100001/" in req.url.path:
            return httpx.Response(200, json=business)
        if req.url.path.endswith("/me/bookings"):
            return httpx.Response(200, json={"bookings": list(visits), "bookings_count": len(visits)})
        if dry is None and req.url.path == DRY_PATH:
            return httpx.Response(400, json={"errors": [{"code": "matcher_conflict"}]})
        if req.method == "GET":                                   # a single visit: not served here
            return httpx.Response(404)
        body = json.loads(req.content)
        calls.append((req.url.path, body))
        resp = copy.deepcopy(dry)
        resp["appointment"]["booked_from"] = body["subbookings"][0]["booked_from"].replace(" ", "T")
        if req.url.path == DRY_PATH:
            return httpx.Response(201, json=resp)
        if req.url.path == BOOK_PATH:
            if isinstance(on_book, Exception):
                raise on_book
            if on_book is not None:
                return on_book
            resp["appointment"]["appointment_uid"] = 987654
            return httpx.Response(201, json=resp)
        return httpx.Response(404)
    return make_client(handler), calls


def paths(calls):
    return [p for p, _ in calls]


def status(storage, slot=SLOT):
    return storage.db.execute("select status from booking_attempt where slot = ?", (slot.start.isoformat(),)).fetchone()[0]


def test_dry_run_request_and_real_response():
    client, calls = booksy()
    r = asyncio.run(check(client, SLOT))
    assert not r.needs_payment and r.appointment.total == "330,00\xa0zł"
    assert calls == [(DRY_PATH, {
        "subbookings": [{"staffer_id": 200001, "booked_from": "2026-11-27 14:00",
                         "service_variant": {"mode": "variant", "id": 300001}, "combo_children": []}],
        "is_cancellation_fee_preauth_flow": False, "recurring": True,  # real POST: 400 without it
        "pre_auth_type": "control", "compatibilities": {"prepayment": True}})]


@pytest.mark.parametrize("field,value", [("prepayment_total", "50.00"), ("cancellation_fee_total", "20.00")])
def test_payment_stops_booking(field, value):
    dry = copy.deepcopy(DRY)
    dry["appointment_payment"][field] = value
    client, calls = booksy(dry)
    storage = Storage(":memory:")
    assert "przedpłaty" in asyncio.run(book(client, storage, SLOT))
    assert BOOK_PATH not in paths(calls) and status(storage) == "failed"


def test_missing_payment_data_counts_as_payment():
    dry = copy.deepcopy(DRY)
    del dry["appointment_payment"]
    client, _ = booksy(dry)
    assert asyncio.run(check(client, SLOT)).needs_payment


def test_books_once_and_double_click_does_not_book_again():
    client, calls = booksy()
    storage = Storage(":memory:")
    assert "Zarezerwowano 27.11 14:00, 330,00\xa0zł" in asyncio.run(book(client, storage, SLOT))
    assert paths(calls) == [DRY_PATH, BOOK_PATH] and status(storage) == "confirmed"
    assert "już zarezerwowany" in asyncio.run(book(client, storage, SLOT))
    assert paths(calls) == [DRY_PATH, BOOK_PATH]


def test_slot_gone_no_booking_and_retry_allowed():
    client = make_client(lambda req: httpx.Response(400, json={"errors": [{"code": "matcher_conflict"}]}))
    storage = Storage(":memory:")
    with pytest.raises(ValueError, match="zajęty"):
        asyncio.run(book(client, storage, SLOT))
    assert status(storage) == "failed" and storage.start_booking(100001, 200001, SLOT.start.isoformat()) is None


def test_timeout_on_booking_is_not_resent_and_blocks_retries():
    client, calls = booksy(on_book=httpx.ReadTimeout("slow"))
    storage = Storage(":memory:")
    assert "mogła się udać" in asyncio.run(book(client, storage, SLOT))
    assert paths(calls).count(BOOK_PATH) == 1 and status(storage) == "unknown"
    assert "nie dała pewnej odpowiedzi" in asyncio.run(book(client, storage, SLOT))
    assert paths(calls).count(BOOK_PATH) == 1


def test_unknown_outcome_confirmed_from_my_visits():
    client, calls = booksy(on_book=httpx.ReadTimeout("slow"), visits=[visit()])
    storage = Storage(":memory:")
    assert "Zarezerwowano 27.11 14:00" in asyncio.run(book(client, storage, SLOT))
    assert paths(calls).count(BOOK_PATH) == 1 and status(storage) == "confirmed"


def test_server_error_on_booking_is_unknown_not_resent():
    client, calls = booksy(on_book=httpx.Response(502))
    storage = Storage(":memory:")
    asyncio.run(book(client, storage, SLOT))
    assert paths(calls).count(BOOK_PATH) == 1 and status(storage) == "unknown"


def test_refused_booking_is_failed_and_can_be_retried():
    client, _ = booksy(on_book=httpx.Response(400, json={"errors": [{"code": "x"}]}))
    storage = Storage(":memory:")
    assert "odrzucił" in asyncio.run(book(client, storage, SLOT))
    assert status(storage) == "failed"


def test_booking_without_uid_is_unknown():
    client, _ = booksy(on_book=httpx.Response(201, json=DRY))   # appointment_uid null
    storage = Storage(":memory:")
    assert "bez numeru wizyty" in asyncio.run(book(client, storage, SLOT))
    assert status(storage) == "unknown"


def test_dry_run_with_different_time_is_refused():
    client = make_client(lambda req: httpx.Response(201, json=DRY))   # fixture says 14:00, we ask for 15:00
    with pytest.raises(ValueError, match="inną godzinę"):
        asyncio.run(check(client, BookArgs.parse(["100001", "300001", "200001", "202611271500"])))


def test_past_slot_refused():
    with pytest.raises(ValueError, match="minął"):
        asyncio.run(check(booksy()[0], BookArgs.parse(["100001", "300001", "200001", "202611251100"])))


def test_slot_round_trip_and_dst():
    assert BookArgs.of(100001, 300001, -1, "2026-11-27T14:00:00+01:00").encode() == "100001 300001 -1 202611271400"
    summer = BookArgs.parse(["1", "2", "3", "202603290330"])     # first hour of summer time
    assert summer.start.utcoffset().total_seconds() == 7200
    with pytest.raises(NonexistentLocalTime):
        BookArgs.parse(["1", "2", "3", "202603290230"])           # skipped by the March jump
    autumn = BookArgs.parse(["1", "2", "3", "202610250230"])     # happens twice: first (summer) one
    assert autumn.start.utcoffset().total_seconds() == 7200 and autumn.encode().endswith("202610250230")


def test_book_button_asks_then_books(monkeypatch):
    from test_bot import commands, labels, new_bot, run
    monkeypatch.setattr(timezones, "today", lambda: NOW.date())
    bot, _ = new_bot()
    found = run(bot, "/find 100001 300001 -1 20261127-20261128 0 1440")
    assert commands(found)[0] == "/book 100001 300001 -1 202611271400" and "Rezerwuj" in labels(found)[0]
    bot.client, calls = booksy()
    ask = run(bot, commands(found)[0])
    assert "Rezerwować" in ask[0] and "330,00\xa0zł" in ask[0] and commands(ask) == ["/confirm 100001 300001 -1 202611271400"]
    assert len(calls) == 1                                      # asking only ran dry_run, nothing booked
    assert "Zarezerwowano" in run(bot, commands(ask)[0])
    assert len(calls) == 3                                      # fresh dry_run + one booking


# ---------- autobook ----------

EMPTY = {"time_slots": []}


@pytest.fixture
def auto_bot(monkeypatch):
    from test_bot import new_bot
    monkeypatch.setattr(timezones, "today", lambda: NOW.date())
    return new_bot(slots=EMPTY)


def test_no_slots_offers_watch_or_autobook_then_books_first_slot(auto_bot):
    from test_bot import BUSINESS, SLOTS, commands, run
    from booksy_bot.bot import check_monitor
    bot, storage = auto_bot
    found = run(bot, "/find 100001 300001 -1 20261127-20261128 0 1440")
    assert "Brak wolnych terminów" in found[0]
    assert commands(found) == ["/watch 100001 300001 -1 20261127-20261128 0 1440",
                               "/auto 100001 300001 -1 20261127-20261128 0 1440"]
    ask = run(bot, commands(found)[1])
    assert "bez pytania" in ask[0] and commands(ask) == ["/autoon 100001 300001 -1 20261127-20261128 0 1440"]
    assert storage.active_monitors() == []                      # explaining does not switch anything on
    assert "Zarezerwuję automatycznie" in run(bot, commands(ask)[0])
    m = storage.active_monitors()[0]
    assert m.autobook == 1

    client, calls = booksy(slots=SLOTS, business=BUSINESS)    # a slot appears
    msg = asyncio.run(check_monitor(client, storage, m, NOW.date()))
    assert "Zarezerwowano 27.11 14:00" in msg and paths(calls) == [DRY_PATH, BOOK_PATH]
    assert calls[1][1]["subbookings"][0]["booked_from"] == "2026-11-27 14:00"   # the earliest one
    assert storage.active_monitors() == []                      # done: no second booking from this monitor


def test_autobook_refused_falls_back_to_notifications(auto_bot):
    from test_bot import SLOTS, add
    from booksy_bot.bot import check_monitor
    _, storage = auto_bot
    m = add(storage, autobook=True)
    client, calls = booksy(slots=SLOTS, on_book=httpx.Response(400, json={"errors": [{"code": "consent"}]}))
    text, buttons = asyncio.run(check_monitor(client, storage, m, NOW.date()))
    assert "Autorezerwacja wyłączona" in text and "odrzucił" in text and buttons
    assert [x.autobook for x in storage.active_monitors()] == [0]   # still notifying, no more autobook
    assert paths(calls).count(BOOK_PATH) == 1


def test_autobook_slot_gone_tries_again_next_time(auto_bot):
    from test_bot import SLOTS, add
    from booksy_bot.bot import check_monitor
    _, storage = auto_bot
    m = add(storage, autobook=True)
    client, calls = booksy(dry=None, slots=SLOTS)               # dry_run: 400 matcher_conflict
    assert asyncio.run(check_monitor(client, storage, m, NOW.date())) is None
    assert BOOK_PATH not in paths(calls) and storage.active_monitors()[0].autobook == 1


def test_autobook_refused_for_paid_service_and_limited(auto_bot):
    from test_bot import BUSINESS, add, run
    bot, storage = auto_bot
    paid = copy.deepcopy(BUSINESS)
    for c in paid["business"]["service_categories"]:
        for s in c["services"]:
            for v in s["variants"]:
                v["prepayment"] = 20.0
    bot.client = booksy(slots=EMPTY, business=paid)[0]
    assert "przedpłaty" in run(bot, "/auto 100001 300001 -1 20261127-20261128 0 1440")
    bot.client = booksy(slots=EMPTY, business=BUSINESS)[0]
    for _ in range(3):
        add(storage, autobook=True)
    assert "limit 3 autorezerwacji" in run(bot, "/autoon 100001 300001 -1 20261127-20261128 0 1440")


def test_autobook_button_fits_telegram_limit():
    from booksy_bot.bot import Query
    worst = Query(99999999, 99999999, 99999999, date_from=NOW.date(), date_to=NOW.date(), time_from=1000, time_to=1440)
    assert len(f"/autoon {worst.encode()}".encode()) <= 64


def test_autobook_one_visit_per_month_of_the_range(auto_bot):
    from test_bot import SLOTS, add
    from booksy_bot.bot import check_monitor
    _, storage = auto_bot
    m = add(storage, autobook=True, date_from="2026-11-27", date_to="2026-12-05")   # range over two months
    two_months = copy.deepcopy(SLOTS)
    two_months["time_slots"].append({"date": "2026-12-03", "slots": [{"t": "10:00", "p": ""}], "working_day": None})
    client, calls = booksy(slots=two_months)
    msg = asyncio.run(check_monitor(client, storage, m, NOW.date()))
    assert "Zarezerwowano 27.11 14:00" in msg and "pozostałych miesięcy" in msg
    assert storage.active_monitors()[0].autobook == 1           # December still open
    msg = asyncio.run(check_monitor(client, storage, m, NOW.date()))
    assert "Zarezerwowano 03.12 10:00" in msg
    assert storage.active_monitors() == []                      # every month has a visit: done
    booked = [b["subbookings"][0]["booked_from"] for p, b in calls if p == BOOK_PATH]
    assert booked == ["2026-11-27 14:00", "2026-12-03 10:00"]


def test_autobook_skips_month_with_a_visit_booked_by_hand(auto_bot):
    from test_bot import SLOTS, add
    from booksy_bot.bot import check_monitor
    _, storage = auto_bot
    m = add(storage, autobook=True, date_from="2026-11-27", date_to="2026-12-05")
    two_months = copy.deepcopy(SLOTS)
    two_months["time_slots"].append({"date": "2026-12-03", "slots": [{"t": "10:00", "p": ""}], "working_day": None})
    other_salon = visit("2026-12-20T10:00", business_id=999)
    client, calls = booksy(slots=two_months, visits=[visit("2026-11-30T09:00"), other_salon])   # November taken in the app
    msg = asyncio.run(check_monitor(client, storage, m, NOW.date()))
    assert "Zarezerwowano 03.12 10:00" in msg and storage.active_monitors() == []   # both months now have a visit


def test_new_month_opening_is_logged_but_not_a_cancellation(caplog):
    from test_bot import add
    from booksy_bot.bot import check_monitor
    storage = Storage(":memory:")
    m = add(storage, date_from="2026-11-27", date_to="2026-12-31")
    def slots(*days):
        return {"time_slots": [{"date": d, "slots": [{"t": "10:00", "p": ""}, {"t": "11:00", "p": ""}], "working_day": None} for d in days]}
    run = lambda s: asyncio.run(check_monitor(booksy(slots=s)[0], storage, m, NOW.date()))
    run(slots("2026-11-27"))
    with caplog.at_level("INFO", logger="bot"):
        run(slots("2026-11-27", "2026-11-28"))                  # freed slot in an open month: not logged
        assert "opened" not in caplog.text
        run(slots("2026-11-27", "2026-11-28", "2026-12-01", "2026-12-02"))
    assert "month 2026-12 opened, 4 new slots" in caplog.text


def test_fast_window(monkeypatch):
    from booksy_bot.scheduler import FastWindow, next_delay
    w = FastWindow.parse("1-3 19:55-20:35 10")
    at = lambda d, hh, mm: datetime(2026, 12, d, hh, mm, tzinfo=SERVICE_TZ)
    assert w.active(at(1, 19, 55)) and w.active(at(3, 20, 34)) and not w.active(at(3, 20, 35)) and not w.active(at(4, 20, 0))
    assert w.seconds_to_start(at(2, 19, 50)) == 300 and w.seconds_to_start(at(2, 20, 0)) is None
    assert w.seconds_to_start(at(5, 19, 50)) is None
    assert w.precheck_due(at(2, 19, 0)) and not w.precheck_due(at(2, 18, 54)) and not w.precheck_due(at(2, 20, 0))
    monkeypatch.setattr("random.uniform", lambda a, b: b)
    assert next_delay(at(1, 20, 0), 300, 600, w) == 13          # fast: 10 s * 1.3 jitter
    assert next_delay(at(1, 19, 52), 300, 600, w) == 180        # wake up exactly at 19:55
    assert next_delay(at(1, 12, 0), 300, 600, w) == 600         # normal pace
    assert next_delay(at(1, 18, 50), 300, 600, w) == 300        # wake up at 18:55 for the token check
    assert next_delay(at(1, 12, 0), 9000, 9e4, w) == 6 * 3600 + 55 * 60   # also with a very rare CHECK_MINUTES
    assert next_delay(at(1, 20, 0), 300, 600, None) == 600
    with pytest.raises(SystemExit):
        FastWindow.parse("1-3 19:55-20:35 2")                   # too fast
    with pytest.raises(SystemExit):
        FastWindow.parse("1-3 20:35-19:55 10")


def test_first_workday_window():
    from datetime import date
    from booksy_bot.scheduler import FastWindow, first_workday
    assert first_workday(2026, 12) == date(2026, 12, 1)         # Tuesday
    assert first_workday(2027, 1) == date(2027, 1, 4)           # Fri 1.01 New Year, then the weekend
    assert first_workday(2026, 8) == date(2026, 8, 3)           # Sat 1.08 -> Monday
    assert first_workday(2024, 4) == date(2024, 4, 2)           # Mon 1.04.2024 = Easter Monday
    assert first_workday(2021, 6) == date(2021, 6, 1)           # Corpus Christi 2021 was 3.06, not the 1st
    assert first_workday(2051, 6) == date(2051, 6, 2)           # Thu 1.06.2051 = Corpus Christi
    w = FastWindow.parse("R 19:59-20:10 5")
    assert w.workday and w.days == "1. dzień roboczy"
    assert w.active(datetime(2027, 1, 4, 20, 0, tzinfo=SERVICE_TZ))
    assert not w.active(datetime(2027, 1, 1, 20, 0, tzinfo=SERVICE_TZ)) and not w.active(datetime(2027, 1, 5, 20, 0, tzinfo=SERVICE_TZ))
    assert w.next_start(datetime(2026, 12, 2, 12, 0, tzinfo=SERVICE_TZ)) == datetime(2027, 1, 4, 19, 59, tzinfo=SERVICE_TZ)


def test_fast_check_only_autobook_monitors(auto_bot):
    from test_bot import add
    bot, storage = auto_bot
    add(storage)                                                # plain notification monitor
    seen = []
    bot.client = make_client(lambda req: seen.append(req.url.path) or httpx.Response(200, json=EMPTY))
    asyncio.run(bot.check_all(fast=True))
    assert seen == []


def test_autobook_ends_when_every_month_has_a_visit_booked_by_hand(auto_bot):
    from test_bot import SLOTS, add
    from booksy_bot.bot import check_monitor
    _, storage = auto_bot
    m = add(storage, autobook=True, date_from="2026-11-27", date_to="2026-11-28")
    client, calls = booksy(slots=SLOTS, visits=[visit("2026-11-30T09:00")])
    msg = asyncio.run(check_monitor(client, storage, m, NOW.date()))
    assert "Każdy miesiąc z zakresu ma już wizytę" in msg and storage.active_monitors() == []
    assert BOOK_PATH not in paths(calls)


def test_visit_list_is_reused_for_5_minutes_but_refreshed_after_booking():
    fetched = []
    client, _ = booksy(on_book=httpx.ReadTimeout("slow"))
    real = client._http.request
    async def counting(method, path, *a, **kw):
        if path == "/me/bookings":
            fetched.append(path)
        return await real(method, path, *a, **kw)
    client._http.request = counting
    asyncio.run(bookingmod.visit_months(client, 100001))
    asyncio.run(bookingmod.visit_months(client, 100001))
    assert len(fetched) == 1
    asyncio.run(book(client, Storage(":memory:"), SLOT))        # booking drops the cached list; the timeout looks it up afresh
    assert len(fetched) == 2
    asyncio.run(bookingmod.visit_months(client, 100001))         # ...and that fresh list is reused
    assert len(fetched) == 2


def test_monitor_is_not_ended_on_a_stale_visit_list(auto_bot):
    from test_bot import SLOTS, add
    from booksy_bot.bot import check_monitor
    _, storage = auto_bot
    m = add(storage, autobook=True, date_from="2026-11-27", date_to="2026-11-28")
    visits = [visit("2026-11-30T09:00")]
    client, calls = booksy(slots=SLOTS, visits=visits)
    asyncio.run(bookingmod.visit_months(client, 100001))          # list cached with the November visit
    visits.clear()                                                # ...then cancelled by hand in the app
    msg = asyncio.run(check_monitor(client, storage, m, NOW.date()))
    assert "Zarezerwowano 27.11 14:00" in msg                      # fresh list: November is free again


def test_visit_list_fetched_across_a_booking_is_not_cached():
    client, _ = booksy()
    real = client._http.request
    async def booking_meanwhile(method, path, *a, **kw):
        r = await real(method, path, *a, **kw)
        if path == "/me/bookings":
            client._writes += 1                                   # a booking was sent while this list was on its way
        return r
    client._http.request = booking_meanwhile
    asyncio.run(client.my_bookings())
    assert client._bookings is None


def test_autobook_tries_the_next_slot_at_once_when_the_first_was_taken(auto_bot):
    from test_bot import SLOTS, add
    from booksy_bot.bot import check_monitor
    _, storage = auto_bot
    m = add(storage, autobook=True, date_from="2026-11-27", date_to="2026-11-28")
    booked = []
    def handler(req):
        if req.url.path.endswith("/time_slots"):
            return httpx.Response(200, json=SLOTS)
        if req.url.path.endswith("/me/bookings"):
            return httpx.Response(200, json={"bookings": []})
        at = json.loads(req.content)["subbookings"][0]["booked_from"]
        if at == "2026-11-27 14:00":                              # someone was faster
            return httpx.Response(400, json={"errors": [{"code": "matcher_conflict"}]})
        resp = copy.deepcopy(DRY)
        resp["appointment"]["booked_from"] = at.replace(" ", "T")
        if req.url.path == BOOK_PATH:
            booked.append(at)
            resp["appointment"]["appointment_uid"] = 1
        return httpx.Response(201, json=resp)
    from conftest import make_client
    msg = asyncio.run(check_monitor(make_client(handler), storage, m, NOW.date()))
    assert "Zarezerwowano 27.11 17:00" in msg and booked == ["2026-11-27 17:00"]   # same cycle, the next free slot


def test_rehearsal_books_nothing_and_reports_each_pick_once(auto_bot):
    from test_bot import SLOTS, add
    from booksy_bot.bot import check_monitor
    _, storage = auto_bot
    m = add(storage, date_from="2026-11-27", date_to="2026-11-28")             # a plain notification, no 🤖
    client, calls = booksy(slots=SLOTS)
    reported = {}
    msg = asyncio.run(check_monitor(client, storage, m, NOW.date(), dry=reported))
    assert "🧪 Próba: zarezerwowałbym pt 27.11, 14:00" in msg and "Nic nie zostało zarezerwowane" in msg
    assert asyncio.run(check_monitor(client, storage, m, NOW.date(), dry=reported)) is None   # same pick: quiet
    assert paths(calls) == [DRY_PATH]                             # one dry_run, never the real POST
    assert storage.active_monitors()[0].autobook == 0             # nothing switched on or off


def test_fast_window_next_start():
    from booksy_bot.bot import FastWindow
    w = FastWindow.parse("1-3 19:55-20:35 10")
    at = lambda m, d, hh, mm: datetime(2026, m, d, hh, mm, tzinfo=SERVICE_TZ)
    assert w.next_start(at(11, 28, 12, 0)) == at(12, 1, 19, 55)
    assert w.next_start(at(12, 1, 20, 0)) == at(12, 1, 19, 55)    # running now
    assert w.next_start(at(12, 3, 20, 40)) == at(1, 1, 19, 55).replace(year=2027)


# ---------- the race between dry_run and the real POST ----------

def race(code, really_taken=True):
    """Booksy where 14:00 passes the first dry_run, but somebody takes it before our POST, refused with 400 `code`."""
    from test_bot import SLOTS
    calls, lost = [], set()
    def handler(req):
        if req.url.path.endswith("/time_slots"):
            return httpx.Response(200, json=SLOTS)
        if req.url.path.endswith("/me/bookings"):
            return httpx.Response(200, json={"bookings": []})
        at = json.loads(req.content)["subbookings"][0]["booked_from"]
        calls.append((req.url.path, at))
        if at in lost and really_taken:
            return httpx.Response(400, json={"errors": [{"code": "matcher_conflict"}]})
        if req.url.path == BOOK_PATH and at == "2026-11-27 14:00":
            lost.add(at)
            return httpx.Response(400, json={"errors": [{"code": code}]})
        resp = copy.deepcopy(DRY)
        resp["appointment"].update(booked_from=at.replace(" ", "T"), appointment_uid=1 if req.url.path == BOOK_PATH else None)
        return httpx.Response(201, json=resp)
    return make_client(handler), calls


@pytest.mark.parametrize("code", ["matcher_conflict", "some_other_code"])
def test_autobook_goes_on_to_the_next_slot_when_the_post_loses_the_race(auto_bot, code):
    from test_bot import add
    from booksy_bot.monitor import check_monitor
    _, storage = auto_bot
    m = add(storage, autobook=True, date_from="2026-11-27", date_to="2026-11-28")
    client, calls = race(code)
    msg = asyncio.run(check_monitor(client, storage, m, NOW.date()))
    assert "Zarezerwowano 27.11 17:00" in msg
    assert [at for p, at in calls if p == BOOK_PATH] == ["2026-11-27 14:00", "2026-11-27 17:00"]   # each tried once
    assert storage.booking_status(100001, -1, "2026-11-27T14:00:00+01:00") == ("failed", m.chat_id)


def test_autobook_stops_when_a_free_slot_is_refused_for_another_reason(auto_bot):
    from test_bot import add
    from booksy_bot.monitor import check_monitor
    _, storage = auto_bot
    m = add(storage, autobook=True, date_from="2026-11-27", date_to="2026-11-28")
    client, calls = race("consent", really_taken=False)
    text, _ = asyncio.run(check_monitor(client, storage, m, NOW.date()))
    assert "Autorezerwacja wyłączona" in text and "odrzucił rezerwację: consent" in text
    assert paths(calls).count(BOOK_PATH) == 1


def test_rate_limit_on_booking_does_not_switch_autobook_off(auto_bot):
    from test_bot import SLOTS, add
    bot, storage = auto_bot
    add(storage, autobook=True, date_from="2026-11-27", date_to="2026-11-28")
    bot.client, _ = booksy(slots=SLOTS, on_book=httpx.Response(429))
    asyncio.run(bot.check_all(fast=True))
    assert storage.active_monitors()[0].autobook == 1 and bot.tg.sent == []
    assert storage.booking_status(100001, -1, "2026-11-27T14:00:00+01:00")[0] == "failed"      # nothing booked: free to retry


def test_two_clicks_at_the_same_time_book_once():
    client, calls = booksy()
    storage = Storage(":memory:")
    async def both():
        return await asyncio.gather(book(client, storage, SLOT, 1), book(client, storage, SLOT, 1))
    asyncio.run(both())
    assert paths(calls).count(BOOK_PATH) == 1


# ---------- one person, one visit at a time; two staffers may work at the same time ----------

def test_booking_blocks_the_same_staffer_and_the_same_person_only():
    s, at = Storage(":memory:"), SLOT.start.isoformat()
    assert s.start_booking(100001, 1, at, 111) is None
    assert s.start_booking(100001, 1, at, 222) == "pending"       # the same staffer cannot take a friend at that time
    assert s.start_booking(100001, 2, at, 111) == "pending"       # the same person cannot sit in two chairs
    assert s.start_booking(100001, 2, at, 222) is None            # a friend with another staffer: fine
    s.finish_booking(100001, 1, at, "failed")
    assert s.booking_status(100001, 2, at) == ("pending", 222)    # each record on its own
    assert s.start_booking(100001, 1, at, 111) is None


def test_booking_records_survive_the_migration(tmp_path):
    import sqlite3
    import booksy_bot.storage as storagemod
    db = str(tmp_path / "v1.sqlite3")
    con = sqlite3.connect(db)
    con.executescript(storagemod.SCHEMA)
    storagemod._before_versioning(con)
    con.execute("pragma user_version = 1")                        # the version running before this change
    con.execute("insert into booking_attempt(business_id, slot, status, appointment_uid, chat_id) values (1, 'a', 'confirmed', '7', 111)")
    con.execute("insert into user(chat_id, token, fingerprint, token_set_at) values (111, 't', 'fp', '2026-12-01 10:00:00')")
    con.commit()
    con.close()
    for _ in range(2):                                            # the second start changes nothing
        s = Storage(db)
        assert s.db.execute("select staffer_id, slot, status, appointment_uid, chat_id from booking_attempt").fetchall() == [
            (0, "a", "confirmed", "7", 111)]
        assert s.user(111) == ("", "t", "fp") and s.token_set_at(111) is not None
        assert s.start_booking(1, 5, "a", 222) == "confirmed"     # staffer unknown: blocks everyone, as before
        s.db.close()


def test_failed_migration_step_leaves_the_old_database(tmp_path, monkeypatch):
    import sqlite3
    import booksy_bot.storage as storagemod
    db = str(tmp_path / "v.sqlite3")
    def broken(con):
        con.execute("drop table booking_attempt")
        raise RuntimeError("power cut")
    monkeypatch.setattr(storagemod, "MIGRATIONS", storagemod.MIGRATIONS[:1] + [broken])
    with pytest.raises(RuntimeError):
        Storage(db)
    con = sqlite3.connect(db)
    assert con.execute("pragma user_version").fetchone()[0] == 1
    assert con.execute("select count(*) from booking_attempt").fetchone()[0] == 0     # still there


# ---------- reconcile: the bot's records vs Booksy ----------

def visits_api(visits=(), appointment=None, slots=EMPTY):
    """me/bookings, one appointment (dict of changes to the fixture or a Response) and time_slots; everything else fails."""
    fixture = json.loads((Path(__file__).parent / "fixtures/appointment.json").read_text(encoding="utf-8"))
    calls = []
    def handler(req):
        calls.append((req.method, req.url.path.removeprefix("/core/v2/customer_api")))
        if req.url.path.endswith("/me/bookings"):
            return httpx.Response(200, json={"bookings": list(visits)})
        if req.url.path.endswith("/time_slots"):
            return httpx.Response(200, json=slots)
        if req.method == "GET" and req.url.path.endswith("/me/appointments/555/"):
            if isinstance(appointment, httpx.Response):
                return appointment
            data = copy.deepcopy(fixture)
            data["appointment"].update(appointment_uid=555, status="A", booked_from="2026-11-27T14:00")
            data["appointment"].update(appointment or {})
            return httpx.Response(200, json=data)
        raise AssertionError(f"unexpected {req.method} {req.url.path}")
    return make_client(handler), calls


def attempt(state, minutes_ago=31, uid=None, chat_id=111):
    s = Storage(":memory:")
    s.start_booking(100001, 200001, SLOT.start.isoformat(), chat_id)
    if state != "pending":
        s.finish_booking(100001, 200001, SLOT.start.isoformat(), state, uid)
    s.db.execute("update booking_attempt set updated_at = datetime('now', ?)", (f"-{minutes_ago} minutes",))
    s.db.commit()
    return s


@pytest.mark.parametrize("state", ["pending", "unknown"])
def test_unclear_attempt_is_settled_from_my_visits(state):
    storage = attempt(state)
    notes = asyncio.run(bookingmod.reconcile(visits_api([visit()])[0], storage, 100001, 111))
    assert "jest w Booksy" in notes[0] and status(storage) == "confirmed"
    storage = attempt(state)
    assert storage.booked_months(100001, 111) == {"2026-11"}
    notes = asyncio.run(bookingmod.reconcile(visits_api()[0], storage, 100001, 111))
    assert "nie doszła do skutku" in notes[0] and status(storage) == "failed"
    assert storage.booked_months(100001, 111) == set()            # the month is free for autobook again


def test_recent_or_undecidable_attempt_stays_blocked():
    storage = attempt("pending", minutes_ago=5)                   # may still be running
    client, calls = visits_api()
    assert asyncio.run(bookingmod.reconcile(client, storage, 100001, 111)) == [] and calls == []
    storage = attempt("unknown")
    full_page = [visit("2027-01-05T10:00", business_id=i) for i in range(100)]
    assert asyncio.run(bookingmod.reconcile(visits_api(full_page)[0], storage, 100001, 111)) == []
    assert status(storage) == "unknown"                           # maybe on the next page
    assert asyncio.run(bookingmod.reconcile(visits_api()[0], storage, 100001, 222)) == []
    assert status(storage) == "unknown"                           # somebody else's attempt is not judged by my list


@pytest.mark.parametrize("appointment,expected", [
    ({"status": "C"}, "cancelled"),                                # cancelled in the app
    ({"booked_from": "2026-11-28T09:00"}, "cancelled"),            # moved: nothing at this time any more
    ({}, "confirmed"),                                             # Booksy says active: the list was wrong
    ({"status": "W"}, "confirmed"),                                # a code we have never seen: not a proof of cancelling
    (httpx.Response(404), "confirmed"),                            # cannot tell (e.g. another account connected)
])
def test_visit_missing_from_the_list_is_checked_by_its_number(appointment, expected):
    storage = attempt("confirmed", uid="555")
    notes = asyncio.run(bookingmod.reconcile(visits_api(appointment=appointment)[0], storage, 100001, 111))
    assert status(storage) == expected and bool(notes) is (expected == "cancelled")


def test_reconcile_does_not_overwrite_an_attempt_started_meanwhile():
    storage = attempt("unknown")
    old = storage.unsettled(100001, 111)[0]
    storage.finish_booking(100001, 200001, old.slot, "failed")
    storage.start_booking(100001, 200001, old.slot, 111)          # a new attempt is being sent right now
    storage.settle(100001, old, "failed", None)
    assert status(storage) == "pending"


def test_clicking_book_again_after_an_unclear_attempt_that_left_no_visit():
    storage = attempt("unknown")
    client, calls = booksy()
    assert "Zarezerwowano" in asyncio.run(book(client, storage, SLOT, 111)) and paths(calls) == [DRY_PATH, BOOK_PATH]
    storage = attempt("unknown")
    client, calls = booksy(visits=[visit()])                      # it did work the first time
    assert "już zarezerwowany" in asyncio.run(book(client, storage, SLOT, 111)) and calls == []


def test_visit_cancelled_in_the_app_frees_the_month_but_not_that_slot(auto_bot, monkeypatch):
    import booksy_bot.monitor as monitormod
    from test_bot import OWNER, SLOTS, add
    monkeypatch.setattr(monitormod.random, "uniform", lambda a, b: 0)
    bot, storage = auto_bot
    at = "2026-11-27T14:00:00+01:00"
    storage.start_booking(100001, -1, at, OWNER)
    storage.finish_booking(100001, -1, at, "confirmed", "555")
    for _ in range(2):                                            # two monitors of the same person in the same salon
        add(storage, autobook=True, date_from="2026-11-27", date_to="2026-12-31")
    bot.client, calls = visits_api(appointment={"status": "C"}, slots=SLOTS)
    asyncio.run(bot.check_all())
    assert len(bot.tg.sent) == 1 and "odwołana albo przełożona" in bot.tg.sent[0][1] and "/list" in bot.tg.sent[0][1]
    assert ("POST", "/me/businesses/100001/appointments/time_slots") not in calls   # nothing booked in the same breath
    bot.client, calls = booksy(slots=SLOTS)
    asyncio.run(bot.check_all())
    booked = [b["subbookings"][0]["booked_from"] for p, b in calls if p == BOOK_PATH]
    assert booked[0] == "2026-11-27 17:00"                        # free again, but the bot does not retake what they gave up


def test_no_reconcile_requests_in_the_window(auto_bot):
    from test_bot import OWNER, add
    bot, storage = auto_bot
    storage.start_booking(100001, -1, "2026-11-27T14:00:00+01:00", OWNER)
    storage.finish_booking(100001, -1, "2026-11-27T14:00:00+01:00", "confirmed", "555")
    add(storage, autobook=True, date_from="2026-11-27", date_to="2026-12-31")
    bot.client, calls = visits_api()
    asyncio.run(bot.check_all(fast=True))
    assert calls == [("POST", "/me/businesses/100001/appointments/time_slots")]
