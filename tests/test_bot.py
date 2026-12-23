import asyncio
import json
import sqlite3
from datetime import date
from pathlib import Path

import httpx
import pytest

import booksy_bot.bot as botmod
import booksy_bot.monitor as monitormod
import booksy_bot.storage as storagemod
from booksy_bot import timezones
from booksy_bot.bot import Bot, Query, check_monitor, fold, parse_dates, parse_times
from booksy_bot.storage import Storage
from booksy_bot.telegram import Telegram, TelegramError
from conftest import make_client

FIX = Path(__file__).parent / "fixtures"
SLOTS = json.loads((FIX / "time_slots.json").read_text(encoding="utf-8"))      # 27.11 14:00–19:00, 28.11 08:00–10:30
BUSINESS = json.loads((FIX / "business.json").read_text(encoding="utf-8"))
OWNER = 111
NOW = date(2026, 11, 25)


@pytest.fixture(autouse=True)
def fixed_today(monkeypatch):
    monkeypatch.setattr(timezones, "today", lambda: NOW)


def booksy(slots=SLOTS, business=BUSINESS):
    def handler(req):
        if req.url.path.endswith("/time_slots"):
            return httpx.Response(200, json=slots)
        if "/businesses/100001/" in req.url.path:
            return httpx.Response(200, json=business)
        return httpx.Response(404)
    return make_client(handler)


class FakeTg:
    def __init__(self):
        self.sent = []

    async def send(self, chat_id, text, buttons=None):
        self.sent.append((chat_id, text))


def new_bot(slots=SLOTS, owner=OWNER, business=BUSINESS):
    storage = Storage(":memory:")
    return Bot(FakeTg(), booksy(slots, business), storage, owner), storage


def add(storage, **kw):
    return storage.add_monitor(OWNER, 100001, "Salon", "https://booksy.com/pl-pl/100001_x", 300001, "Strzyżenie", -1, 4, **kw)


def run(bot, text, chat_id=OWNER):
    return asyncio.run(bot.handle(chat_id, text))


def commands(reply):
    return [b["callback_data"] for row in reply[1] for b in row]


def labels(reply):
    return [b["text"] for row in reply[1] for b in row]


# ---------- parsing user input ----------

@pytest.mark.parametrize("text,expected", [
    ("5.12", (date(2026, 12, 5), date(2026, 12, 5))),
    ("1.12-15.12", (date(2026, 12, 1), date(2026, 12, 15))),
    ("01.12 - 15.12.2026", (date(2026, 12, 1), date(2026, 12, 15))),
    ("20.11-30.11", (date(2026, 11, 20), date(2026, 11, 30))),   # started already, still running
    ("10.1", (date(2027, 1, 10), date(2027, 1, 10))),             # passed this year -> next year
    ("20.12-5.1", (date(2026, 12, 20), date(2027, 1, 5))),        # across New Year
])
def test_parse_dates(text, expected):
    assert parse_dates(text, NOW) == expected


@pytest.mark.parametrize("text,error", [
    ("jutro", "podaj datę"), ("31.02", "nie ma takiej daty"), ("15.12.2026-1.12.2026", "przed początkową"), ("15.12-1.12", "najwyżej"),
    ("1.11.2026-5.11.2026", "minął"), ("1.12-15.3", "najwyżej"),
])
def test_parse_dates_rejects(text, error):
    with pytest.raises(ValueError, match=error):
        parse_dates(text, NOW)


@pytest.mark.parametrize("text,expected", [("16-20", (960, 1200)), ("16:30-19:00", (990, 1140)), ("7.15 - 9", (435, 540)),
                                           ("0-24", (0, 1440))])
def test_parse_times(text, expected):
    assert parse_times(text) == expected


@pytest.mark.parametrize("text", ["20-16", "16", "16:75-18", "10-25"])
def test_parse_times_rejects(text):
    with pytest.raises(ValueError):
        parse_times(text)


def test_query_survives_button_round_trip():
    q = Query(278383, 21482769, 880923, 14, date(2026, 12, 1), date(2026, 12, 15), 990, 1140)
    assert Query.parse(q.encode().split()) == q
    assert len(f"/watch {q.encode()}".encode()) <= 64        # Telegram callback_data limit
    assert q.scope() == "01.12–15.12, 16:30–19:00"


def test_fold_ignores_case_and_polish_letters():
    assert fold("meskie") in fold("Strzyżenie MĘSKIE") and fold("zl") in fold("Złota")


# ---------- storage ----------

def test_update_slots_reports_only_new_and_reappeared():
    s = Storage(":memory:")
    m = add(s)
    assert s.update_slots(m.id, {"a", "b"}) == (["a", "b"], True)
    assert s.update_slots(m.id, {"a", "b"}) == ([], False)
    assert s.update_slots(m.id, {"a"}) == ([], False)                    # b taken by someone
    assert s.update_slots(m.id, {"a", "b", "c"}) == (["b", "c"], False)  # b freed again (cancellation) + c new


def test_deactivate_only_own_monitor():
    s = Storage(":memory:")
    m = add(s)
    assert s.deactivate(999, m.id) is False and s.deactivate(OWNER, m.id) is True
    assert s.active_monitors() == []


def test_database_from_previous_versions_is_migrated(tmp_path):
    db = tmp_path / "old.sqlite3"
    con = sqlite3.connect(db)
    con.execute("create table monitor(id integer primary key, chat_id integer not null, business_id integer not null,"
                " business_name text not null, business_url text not null, variant_id integer not null,"
                " service_name text not null, staffer_id integer not null default -1, days integer not null default 14,"
                " active integer not null default 1, checked_at text, created_at text not null default current_timestamp,"
                " hour_from integer not null default 0, hour_to integer not null default 24)")
    con.execute("insert into monitor(chat_id, business_id, business_name, business_url, variant_id, service_name, hour_from)"
                " values (1, 2, 'S', 'u', 3, 'x', 17)")
    con.commit()
    con.close()
    m = Storage(str(db)).active_monitors()[0]
    assert (m.date_from, m.time_from, m.time_to) == (None, 17 * 60, 24 * 60)
    Storage(str(db))  # second start: nothing left to migrate
    assert sqlite3.connect(db).execute("pragma user_version").fetchone()[0] == len(storagemod.MIGRATIONS)


# ---------- monitoring ----------

def test_check_monitor_first_then_silent_then_new():
    bot, storage = new_bot()
    m = add(storage)
    assert "Powiadomię o nowych terminach" in asyncio.run(check_monitor(bot.client, storage, m, NOW))
    assert asyncio.run(check_monitor(bot.client, storage, m, NOW)) is None

    more = json.loads(json.dumps(SLOTS))
    more["time_slots"][0]["slots"].append({"t": "19:30", "p": ""})
    msg, buttons = asyncio.run(check_monitor(booksy(more), storage, m, NOW))
    assert [b["callback_data"] for row in buttons for b in row] == ["/book 100001 300001 -1 202611271930"]
    assert "Nowe terminy" in msg and "19:30" in msg and "14:00" not in msg and "booksy.com/pl-pl/100001_x" in msg


def test_monitor_ignores_slots_outside_time_range():
    bot, storage = new_bot()
    m = add(storage, time_from=17 * 60, time_to=24 * 60)
    asyncio.run(check_monitor(bot.client, storage, m, NOW))
    more = json.loads(json.dumps(SLOTS))
    more["time_slots"][1]["slots"].append({"t": "11:00", "p": ""})   # new, but in the morning
    assert asyncio.run(check_monitor(booksy(more), storage, m, NOW)) is None


def test_expired_date_range_ends_monitor():
    bot, storage = new_bot()
    add(storage, date_from="2026-11-01", date_to="2026-11-20")
    asyncio.run(bot.check_all())
    assert storage.active_monitors() == [] and "Zakres dat minął" in bot.tg.sent[0][1]


def test_check_all_alerts_once_on_expired_token():
    storage = Storage(":memory:")
    add(storage)
    tg = FakeTg()
    bot = Bot(tg, make_client(lambda req: httpx.Response(401)), storage, OWNER)
    asyncio.run(bot.check_all())
    asyncio.run(bot.check_all())
    assert len(tg.sent) == 1 and "Token Booksy wygasł" in tg.sent[0][1]


def test_expired_token_alert_says_how_long_it_lived():
    storage = Storage(":memory:")
    add(storage)
    storage.set_token(OWNER, "t")
    storage.db.execute("update user set token_set_at = datetime('now', '-3 days')")
    tg = FakeTg()
    asyncio.run(Bot(tg, make_client(lambda req: httpx.Response(401)), storage, OWNER).check_all())
    assert "działał ok. 3 dni" in tg.sent[0][1]


def test_pre_window_check_reminds_only_autobook_people_with_expired_token():
    storage = Storage(":memory:")
    add(storage, autobook=True)
    add(storage, autobook=True)                                  # same person: one request, one reminder
    tg = FakeTg()
    calls = []
    bot = Bot(tg, make_client(lambda req: calls.append(req) or httpx.Response(401)), storage, OWNER)
    asyncio.run(bot.check_all())                                 # told once already
    asyncio.run(bot.pre_window_check())
    assert len(tg.sent) == 2 and "Za niecałą godzinę" in tg.sent[1][1]


@pytest.mark.parametrize("answer,expected", [(httpx.Response(200, json={"bookings": []}), "Token działa, autorezerwacje: 2"),
                                             (httpx.Response(503), "Booksy teraz nie odpowiada")])
def test_pre_window_check_always_says_how_it_went(answer, expected):
    storage = Storage(":memory:")
    add(storage, autobook=True)
    add(storage, autobook=True)
    tg = FakeTg()
    asyncio.run(Bot(tg, make_client(lambda req: answer), storage, OWNER).pre_window_check())
    assert len(tg.sent) == 1 and expected in tg.sent[0][1]       # silence would mean: the bot is dead


# ---------- conversation ----------

def test_unknown_owner_gets_chat_id_and_strangers_are_ignored():
    bot, _ = new_bot(owner=None)
    assert "TELEGRAM_CHAT_ID=555" in run(bot, "/start", 555)
    bot, _ = new_bot()
    assert run(bot, "/list", 555) is None
    assert run(bot, "/watch 100001 300001", 555) is None   # buttons are commands too: same owner check


def test_help():
    bot, _ = new_bot()
    assert "Jak szukać" in run(bot, "/help") and "/list" in run(bot, "/help")
    assert "Jak szukać" in run(bot, "hej")                    # text with nothing pending


def test_full_flow_with_typed_dates_and_times():
    """Like luxmed-bot: salon -> service (searched by phrase) -> dates -> times -> results now -> watch."""
    bot, storage = new_bot()
    services = run(bot, "Korzystam z usług salonu – booksy: https://booksy.com/pl-pl/dl/show-business/100001")
    assert "<b>1.</b> Strzyżenie Męskie – 60\xa0zł · 30 min" in services[0]
    assert labels(services) == ["1", "2", "3"] and len(services[1]) == 1     # one row of number buttons
    assert commands(services)[0] == "/pick 100001 300001"

    found = run(bot, "MESKIE")                                 # search by part of the name
    assert labels(found) == ["1", "2"] and "Dziecięce" not in found[0] and "Maszynka" in found[0]
    assert "Nie znalazłem" in run(bot, "koloryzacja")
    assert "wybierz 1–2" in run(bot, "7")                      # typed number outside the last list

    assert "Wpisz datę" in run(bot, commands(found)[0])        # single staffer -> straight to typing dates
    assert "Błąd" in run(bot, "jutro")                         # bad input: question stays open
    times = run(bot, "27.11-28.11")
    assert labels(times)[-1] == "🕐 Wpisz godziny"

    run(bot, commands(times)[-1])
    result = run(bot, "17-19")
    assert "(27.11–28.11, 17:00–19:00)" in result[0]
    assert "Wolne terminy (6)" in result[0] and "17:00" in result[0] and "14:00" not in result[0]
    assert storage.active_monitors() == []                     # searching does not watch

    assert commands(result)[-1].startswith("/auto ")              # autobook offered even with free slots
    assert "Powiadomię" in run(bot, commands(result)[-2])
    m = storage.active_monitors()[0]
    assert (m.date_from, m.date_to, m.time_from, m.time_to) == ("2026-11-27", "2026-11-28", 1020, 1140)


def test_typed_service_number_works_like_the_button():
    bot, _ = new_bot()
    run(bot, "https://booksy.com/pl-pl/dl/show-business/100001")
    assert run(bot, "1") == run(bot, "/pick 100001 300001")


def test_preset_time_buttons():
    bot, _ = new_bot()
    run(bot, "/pick 100001 300001")
    times = run(bot, "27.11-28.11")
    assert labels(times)[:4] == ["Dowolna pora", "Rano (do 12)", "Popołudnie (12–17)", "Wieczór (od 17)"]
    result = run(bot, commands(times)[3])                      # evening
    assert "(27.11–28.11, 17:00–24:00)" in result[0] and "Wolne terminy (6)" in result[0]


def test_command_cancels_pending_question():
    bot, _ = new_bot()
    run(bot, "/days 100001 300001 -1")
    run(bot, "/list")
    assert "Jak szukać" in run(bot, "5.12")                    # no longer read as a date


def test_pick_several_staffers_asks_who():
    fix = json.loads(json.dumps(BUSINESS))
    fix["business"]["staff"].append({"id": 777, "name": "Kacper"})
    fix["business"]["service_categories"][0]["services"][0]["variants"][0]["staffer_id"] = [200001, 777]
    bot, _ = new_bot(business=fix)
    reply = run(bot, "/pick 100001 300001")
    assert labels(reply) == ["Dowolny pracownik", "Pracownik 1", "Kacper"]
    assert commands(reply)[2] == "/days 100001 300001 777"
    assert "Strzyżenie Męskie – Kacper" in run(bot, "/find 100001 300001 777 7 0 1440")[0]


def test_find_without_results():
    bot, _ = new_bot(slots={"time_slots": []})
    found = run(bot, "/find 100001 300001 -1 7 0 1440")
    assert "Brak wolnych terminów" in found[0] and labels(found) == ["🔔 Powiadamiaj o nowych terminach",
                                                                   "🤖 Rezerwuj automatycznie, gdy się pojawi"]


def test_list_has_stop_buttons():
    bot, storage = new_bot()
    run(bot, "/watch 100001 300001")
    reply = run(bot, "/list")
    assert "#1" in reply[0] and commands(reply) == ["/stop 1"]
    assert run(bot, "/stop 1") == "✅ Zakończono." and storage.active_monitors() == []
    assert "Brak aktywnych powiadomień" in run(bot, "/list")


@pytest.mark.parametrize("text,expected", [
    ("/watch 100001 999", "nie ma takiej usługi"),
    ("/watch 100001 300001 1", "ten pracownik nie wykonuje"),
    ("/watch 100001 300001 -1 365", "liczba dni"),
    ("/watch 100001 300001 -1 7 1200 900", "zły zakres godzin"),
    ("/watch 100001 300001 -1 20261101-20261120 0 1440", "minął"),
    ("/watch 100001 300001 -1 20261201-20281201 0 1440", "najwyżej 92 dni"),
    ("/watch 100001 300001 -1 20261210-20261201 0 1440", "przed początkową"),
    ("/watch salon 1", "Błąd"),
])
def test_watch_validates(text, expected):
    bot, storage = new_bot()
    assert expected in run(bot, text) and storage.active_monitors() == []


# ---------- telegram ----------

def test_telegram_errors_never_contain_token():
    secret = "123456:SECRET_BOT_TOKEN"

    def handler(req):
        raise httpx.ConnectError("boom", request=req)

    tg = Telegram(secret, transport=httpx.MockTransport(handler))
    with pytest.raises(TelegramError) as e:
        asyncio.run(tg.send(1, "x"))
    assert secret not in str(e.value) and e.value.__cause__ is None


# ---------- resilience ----------

def test_one_broken_monitor_or_failed_message_does_not_stop_the_cycle(monkeypatch):
    bot, storage = new_bot()
    broken, ok, ok2 = add(storage), add(storage), add(storage)
    real = monitormod.check_monitor
    async def flaky(client, storage, m, *a, **kw):
        if m.id == broken.id:
            raise RuntimeError("bug")                            # anything unexpected
        return await real(client, storage, m, *a, **kw)
    monkeypatch.setattr(monitormod, "check_monitor", flaky)
    monkeypatch.setattr(monitormod.random, "uniform", lambda a, b: 0)
    sent = []
    async def send(chat_id, text, buttons=None):
        sent.append(text)
        if len(sent) == 1:
            raise TelegramError("sendMessage: Forbidden: bot was blocked by the user")
    bot.tg.send = send
    asyncio.run(bot.check_all())
    assert len(sent) == 2 and f"#{ok2.id}" in sent[1]           # the cycle went on past both failures


def test_cancel_takes_only_a_visit_number():
    bot, _ = new_bot()
    assert "Nie rozumiem" in run(bot, "/cancelok ../../me")


def test_password_tries_survive_a_restart(monkeypatch):
    monkeypatch.setenv("BOT_PASSWORD", "secret-pass")
    storage = Storage(":memory:")
    bot = Bot(FakeTg(), booksy(), storage, OWNER)
    asyncio.run(bot.handle(555, "/start"))
    asyncio.run(bot.handle(555, "wrong"))
    bot = Bot(FakeTg(), booksy(), storage, OWNER)               # restart
    assert "Zostało prób: 1" in asyncio.run(bot.handle(555, "wrong"))


def test_telegram_cuts_long_messages_at_a_line_and_falls_back_to_plain_text():
    from booksy_bot.telegram import LIMIT, fit
    text = "<b>x</b>\n" * 1000
    out = fit(text)
    assert len(out) <= LIMIT and out.endswith("\n…") and out.count("<b>") == out.count("</b>")
    sent = []
    def handler(req):
        body = json.loads(req.content)
        sent.append(body)
        if body.get("parse_mode"):
            return httpx.Response(200, json={"ok": False, "description": "Bad Request: can't parse entities"})
        return httpx.Response(200, json={"ok": True, "result": {}})
    tg = Telegram("123:abc", transport=httpx.MockTransport(handler))
    asyncio.run(tg.send(1, "Salon <b>A &amp; B</b> <3"))
    assert sent[-1]["text"] == "Salon A & B <3" and "parse_mode" not in sent[-1]


def test_cancel_accepts_text_visit_ids_but_not_paths():
    bot, _ = new_bot()
    assert "Nie rozumiem" not in run(bot, "/cancel a1b2-C3")   # reaches Booksy (here: 404 from the fake)
    assert "Nie rozumiem" in run(bot, "/cancel a/b")


def test_plain_text_fallback_keeps_a_stray_less_than():
    sent = []
    def handler(req):
        body = json.loads(req.content)
        sent.append(body)
        if body.get("parse_mode"):
            return httpx.Response(200, json={"ok": False, "description": "Bad Request: can't parse entities"})
        return httpx.Response(200, json={"ok": True, "result": {}})
    asyncio.run(Telegram("1:a", transport=httpx.MockTransport(handler)).send(1, "Salon <3 cuts – <b>Strzyżenie</b>"))
    assert sent[-1]["text"] == "Salon <3 cuts – Strzyżenie"


def test_secret_is_deleted_even_if_handling_it_fails():
    bot, _ = new_bot()
    calls = []
    async def call(method, **kw):
        calls.append(method)
    bot.tg.call = call
    async def broken(*a, **kw):
        raise RuntimeError("bug")
    bot.handle = broken
    with pytest.raises(RuntimeError):
        asyncio.run(bot.on_update({"update_id": 1, "message": {"message_id": 9, "chat": {"id": OWNER}, "text": "/token " + "x" * 30}}))
    assert calls == ["deleteMessage"]


def test_status_shows_token_window_and_autobook():
    from booksy_bot.bot import FastWindow
    bot, storage = new_bot()
    def handler(req):
        if req.url.path.endswith("/me/bookings"):
            return httpx.Response(200, json={"bookings": []})
        return httpx.Response(404)
    bot.client = make_client(handler)
    bot.window = FastWindow.parse("1-3 19:55-20:35 10")
    add(storage, autobook=True)
    text = run(bot, "/status")
    assert "Token Booksy: ✅ działa" in text and "Okno zapisów: dni 1–3, 19:55–20:35, co 10 s" in text
    assert "autorezerwacje: 1" in text and "jeszcze nie było" in text
    bot.client = make_client(lambda req: httpx.Response(401))
    assert "❌ wygasł" in run(bot, "/status")


def test_rehearse_only_for_the_owner_and_ends_with_a_summary(monkeypatch):
    bot, storage = new_bot()
    assert "Najpierw ustaw powiadomienie" in run(bot, "/rehearse")
    add(storage)
    assert "nic nie rezerwuję" in run(bot, "/rehearse 5") and bot.rehearsal_until is not None
    assert run(bot, "/rehearse", 555) is None                     # strangers: silence as always
    from test_booking import NOW as BOOKING_NOW, booksy as booking_api   # serves dry_run too
    monkeypatch.setattr(botmod.booking, "now", lambda: BOOKING_NOW)
    bot.client, calls = booking_api(slots=SLOTS)
    asyncio.run(bot.check_all(fast=True, dry=True))
    assert "/me/appointments/business/100001/" not in [p for p, _ in calls]   # never the real booking
    assert "🧪 Próba: zarezerwowałbym" in bot.tg.sent[-1][1]
    assert "Kończę próbę" in run(bot, "/rehearse stop")
    asyncio.run(bot.end_rehearsal())
    assert "Próba zakończona" in bot.tg.sent[-1][1] and bot.rehearsal_until is None


# ---------- owner's token and fingerprint ----------

@pytest.fixture
def env_file(tmp_path, monkeypatch):
    """The bot reads .env from the working directory."""
    monkeypatch.chdir(tmp_path)
    for k in ("BOOKSY_ACCESS_TOKEN", "BOOKSY_FINGERPRINT"):
        monkeypatch.delenv(k, raising=False)
    return lambda text: (tmp_path / ".env").write_text(text, encoding="utf-8")


def test_the_newer_owner_token_wins(env_file):
    storage = Storage(":memory:")
    token = lambda: botmod.owner_token(storage, OWNER)
    env_file("BOOKSY_ACCESS_TOKEN=env-1")
    assert token() == "env-1"
    bot = Bot(FakeTg(), booksy(), storage, OWNER)
    run(bot, "/token " + "phone-1" * 4)
    assert token() == "phone-1" * 4
    env_file("BOOKSY_ACCESS_TOKEN=env-1\nFAST_WINDOW=R 19:59-20:10 5")   # another setting edited: the old token there stays old
    assert token() == "phone-1" * 4
    env_file("")                                                  # .env caught half-saved
    assert token() == "phone-1" * 4
    env_file("BOOKSY_ACCESS_TOKEN=env-2")                         # pasted after the alert, as it says
    assert token() == "env-2" and storage.token_set_at(OWNER) is None
    run(bot, "/token " + "phone-2" * 4)
    assert token() == "phone-2" * 4


def test_owner_token_sent_before_the_upgrade_is_kept(env_file):
    storage = Storage(":memory:")
    storage.set_token(OWNER, "phone")                             # env_token null, as after the migration
    env_file("BOOKSY_ACCESS_TOKEN=old-env")
    assert botmod.owner_token(storage, OWNER) == "phone" == botmod.owner_token(storage, OWNER)
    env_file("BOOKSY_ACCESS_TOKEN=new-env")
    assert botmod.owner_token(storage, OWNER) == "new-env"


def test_owner_fingerprint_survives_a_restart(env_file, monkeypatch, tmp_path):
    db = str(tmp_path / "bot.sqlite3")
    first = botmod.owner_fingerprint(Storage(db), OWNER)
    assert first and botmod.owner_fingerprint(Storage(db), OWNER) == first
    monkeypatch.setenv("BOOKSY_FINGERPRINT", "from-env")
    assert botmod.owner_fingerprint(Storage(db), OWNER) == "from-env"


def test_friend_client_reads_the_token_on_every_request(env_file, monkeypatch):
    monkeypatch.setenv("BOOKSY_API_KEY", "k")
    monkeypatch.setenv("BOOKSY_ACCESS_TOKEN", "owners")
    storage = Storage(":memory:")
    storage.add_user(222, "Ania")
    client = botmod.friend_client(storage, 222)
    assert client._http._token_provider() is None                 # never the owner's
    storage.set_token(222, "hers")
    assert client._http._token_provider() == "hers"
    assert client._http._client.headers["X-Fingerprint"] == storage.user(222)[2]


# ---------- errors shown to the user ----------

def test_booksy_error_is_shown_in_its_own_words():
    bot, _ = new_bot()
    body = {"errors": [{"code": "required", "field": "recurring", "description": "to pole jest <wymagane>"}]}
    bot.client = make_client(lambda req: httpx.Response(400, json=body))
    assert run(bot, "/visits") == "⚠️ Błąd: recurring: to pole jest &lt;wymagane&gt;"
    bot.client = make_client(lambda req: httpx.Response(400, json={"errors": "?"}))
    assert "HTTP 400" in run(bot, "/visits")


def test_every_command_in_the_menu_and_buttons_exists():
    from booksy_bot.texts import BOT_COMMANDS
    assert {"/" + c["command"] for c in BOT_COMMANDS} <= set(botmod.COMMANDS)
    bot, _ = new_bot()
    for text in ("/pick 1", "/stop", "/stop x", "/kick", "/nope", "/"):
        assert run(bot, text) == botmod.UNKNOWN
