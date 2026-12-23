"""Telegram bot: search Booksy services, notify about newly appeared free slots, book a slot after confirmation.

  python -m booksy_bot.bot

Needs in .env: BOOKSY_* (see .env.example), TELEGRAM_BOT_TOKEN, TELEGRAM_CHAT_ID (the bot tells you yours on /start).
"""
import asyncio
import contextvars
import functools
import hmac
import html
import inspect
import logging
import os
import re
import unicodedata
from argparse import ArgumentTypeError
from collections.abc import Callable
from datetime import datetime

from booksy_bot import booking, timezones
from booksy_bot.api.client import ANY_STAFFER, BooksyClient
from booksy_bot.api.http import ApiError, SessionExpired
from booksy_bot.api.models import Business, Service, Variant
from booksy_bot.booking import BookArgs
from booksy_bot.cli import business_id_arg, fresh_token, load_env, make_client, parse_env
from booksy_bot.monitor import MonitorLoop, check_monitor, find_slots
from booksy_bot.query import Query, parse_dates, parse_times
from booksy_bot.scheduler import FastWindow, interval
from booksy_bot.storage import DAY_END, Storage
from booksy_bot.telegram import Telegram, TelegramError
from booksy_bot.texts import (BOT_COMMANDS, FRIEND_HELP, HELP, LOGIN_HELP, OWNER_HELP, Reply, book_buttons, bookmarklet, button,
                              describe, fmt_slot, fmt_slots, grid, salon_link)
from booksy_bot.timezones import SERVICE_TZ

log = logging.getLogger("bot")
_UID = re.compile(r"[A-Za-z0-9_-]{1,40}")   # a visit id goes into the URL path: no "/", "." or "?"
MAX_MONITORS = 10          # per chat; keeps polling volume modest (luxmed-bot used the same limit)
MAX_AUTOBOOK = 3           # unattended bookings at once; Booksy terms: no mass booking
FRIEND_MAX_MONITORS = 3    # friends share the owner's IP: keep their traffic small
FRIEND_MAX_AUTOBOOK = 1
PASSWORD_TRIES = 3          # wrong bot passwords before the chat is blocked for good
LIST_LIMIT = 30            # service buttons per message; more -> type part of the name

TIME_CHOICES = [("Dowolna pora", 0, DAY_END), ("Rano (do 12)", 0, 12 * 60),
                ("Popołudnie (12–17)", 12 * 60, 17 * 60), ("Wieczór (od 17)", 17 * 60, DAY_END)]
UNKNOWN = "Nie rozumiem tej komendy. Pomoc: /help"


def fold(text: str) -> str:
    """Case- and accent-insensitive form for searching ("Męskie" ~ "meskie")."""
    text = unicodedata.normalize("NFKD", text.casefold().replace("ł", "l"))
    return "".join(c for c in text if not unicodedata.combining(c))


def find_variant(b: Business, variant_id: int) -> tuple[Service, Variant]:
    for s in b.bookable_services():
        for v in s.variants:
            if v.id == variant_id:
                return s, v
    raise ValueError("nie ma takiej usługi w tym salonie")


_api: contextvars.ContextVar[BooksyClient] = contextvars.ContextVar("api")   # Booksy client of the person being served


class Bot(MonitorLoop):
    def __init__(self, tg: Telegram, client: BooksyClient, storage: Storage, owner_chat_id: int | None,
                 friend_client: Callable[[int], BooksyClient] | None = None):
        super().__init__(tg, client, storage, owner_chat_id, friend_client)
        self.username = "Booksy_booking_bot"   # replaced by getMe at start; used in the /login bookmarklet
        # Joining = /start + BOT_PASSWORD (unset = nobody can join). chat_id -> tries left while asking for it.
        self.password = os.environ.get("BOT_PASSWORD", "")
        # What typed text means right now, per chat: ("service", salon) / ("dates", args) / ("times", args).
        # shortcut: in memory, lost on restart (user just sends the link again); persist if that becomes annoying.
        self._waiting: dict[int, tuple[str, str]] = {}
        self._listed: dict[int, list[str]] = {}            # chat -> /pick commands of the last numbered service list

    @property
    def api(self) -> BooksyClient:
        return _api.get(self.client)

    # ---------- commands ----------

    async def handle(self, chat_id: int, text: str, name: str = "") -> Reply | None:
        if self.owner is None:
            log.warning("message from chat %s; set TELEGRAM_CHAT_ID=%s in .env and restart", chat_id, chat_id)
            return f"Twój chat id: <code>{chat_id}</code>\nDopisz <code>TELEGRAM_CHAT_ID={chat_id}</code> do .env i uruchom bota ponownie."
        text = text.strip()
        if chat_id != self.owner and not self.is_friend(chat_id):
            return await self.join(chat_id, text, name)
        token = _api.set(self.client_for(chat_id))
        try:
            return await self._dispatch(chat_id, text)
        except SessionExpired:
            return self.token_message(chat_id)
        except ApiError as e:
            log.warning("command from %s: %s", chat_id, e)
            return f"⚠️ Błąd: {html.escape(e.reason[:300])}"
        except (ValueError, ArgumentTypeError) as e:
            return f"⚠️ Błąd: {html.escape(str(e)[:300])}"
        finally:
            _api.reset(token)

    async def join(self, chat_id: int, text: str, name: str) -> str | None:
        """Strangers: /start, then BOT_PASSWORD; 3 wrong -> blocked for good (no guessing). Anything else: silence."""
        if not self.password or self.storage.is_blocked(chat_id):
            return None  # private bot
        tries = self.storage.join_tries(chat_id)
        if text.split()[:1] == ["/start"]:
            if tries is None:
                self.storage.set_join_tries(chat_id, PASSWORD_TRIES)
            return "🔒 Podaj hasło do bota (wiadomość od razu usunę)."
        if tries is None:
            return None
        if hmac.compare_digest(text.encode(), self.password.encode()):
            self.storage.set_join_tries(chat_id, None)
            return await self.welcome(chat_id, name)
        if tries > 1:
            self.storage.set_join_tries(chat_id, tries - 1)
            return f"❌ Złe hasło. Zostało prób: {tries - 1}."
        self.storage.set_join_tries(chat_id, None)
        self.storage.block(chat_id)
        log.warning("chat %s blocked after wrong passwords", chat_id)
        await self.send(self.owner, f"⚠️ {PASSWORD_TRIES}× złe hasło od {html.escape(name) or chat_id} "
                                       f"(<code>{chat_id}</code>) – zablokowany.")
        return "❌ Złe hasło. Dostęp zablokowany."

    async def welcome(self, chat_id: int, name: str) -> str:
        self.storage.add_user(chat_id, name)
        log.info("friend %s joined", chat_id)
        await self.send(self.owner, f"👋 Dołączył(a) {html.escape(name) or chat_id} (<code>{chat_id}</code>).")
        return "👋 Witaj! Najpierw podłącz swoje konto Booksy: /login" + FRIEND_HELP

    async def _dispatch(self, chat_id: int, text: str) -> Reply | None:
        if not text.startswith("/"):
            link = re.search(r"\S*booksy\.com\S*", text)   # pasted link or "share" text from the Booksy app
            if link:
                return await self.cmd_services(chat_id, link.group(0))
            if chat_id in self._waiting:
                return await self.typed(chat_id, text)
            return HELP
        self._waiting.pop(chat_id, None)                   # any command or button press ends a pending question
        cmd, *args = text.split()
        handler, arg_counts, owner_only = COMMANDS.get(cmd.split("@")[0].lower(), (None, None, False))
        if not handler or (owner_only and chat_id != self.owner) or (arg_counts and len(args) not in arg_counts):
            return UNKNOWN
        reply = handler(self, chat_id, args)
        return await reply if inspect.isawaitable(reply) else reply

    def cmd_help(self, chat_id: int, args: list[str]) -> str:
        return HELP + (OWNER_HELP if chat_id == self.owner else FRIEND_HELP)

    def cmd_login(self, chat_id: int, args: list[str]) -> str:
        return LOGIN_HELP.replace("{code}", bookmarklet(self.username))

    def cmd_token(self, chat_id: int, args: list[str]) -> str:
        if len(args) != 1 or len(args[0]) < 20:
            return "Wyślij: <code>/token WARTOŚĆ</code> (jak go zdobyć z telefonu: /login)."
        self.storage.set_token(chat_id, args[0], parse_env().get("BOOKSY_ACCESS_TOKEN", "") if chat_id == self.owner else None)
        self._alerted.discard(f"token:{chat_id}")
        return "✅ Token zapisany, wiadomość z nim usunięta. Wyślij link do salonu, żeby zacząć."

    def cmd_users(self, chat_id: int, args: list[str]) -> str:
        return "\n".join(f"<code>{c}</code> {html.escape(n) or '(bez imienia)'} – {'token ✅' if t else 'bez tokenu ⚠️'}"
                         for c, n, t in self.storage.users() if c != self.owner) or "Brak znajomych."

    async def cmd_kick(self, chat_id: int, args: list[str]) -> str:
        if not args[0].isdigit() or int(args[0]) == self.owner:
            return UNKNOWN
        who = int(args[0])
        if gone := self._friend_clients.pop(who, None):
            await gone.aclose()
        self.storage.set_join_tries(who, None)
        removed = self.storage.remove_user(who)
        self.storage.block(who)          # the password is shared: without this they could just join again
        return "✅ Usunięto i zablokowano." if removed else "Nie ma takiego użytkownika (czat zablokowany)."

    def ask_typed_times(self, chat_id: int, args: list[str]) -> str:
        self._waiting[chat_id] = ("times", " ".join(args))
        return "Wpisz zakres godzin, np. <code>16-20</code> albo <code>16:30-19:00</code>"

    def cmd_list(self, chat_id: int, args: list[str]) -> Reply:
        ms = self.storage.chat_monitors(chat_id)
        if not ms:
            return "Brak aktywnych powiadomień. Wyślij link do salonu, żeby zacząć."
        return "\n".join(describe(m) for m in ms), [button(f"❌ Zakończ #{m.id} {m.service_name}", f"/stop {m.id}") for m in ms]

    def cmd_stop(self, chat_id: int, args: list[str]) -> str:
        number = args[0].lstrip("#")
        if not number.isdigit():
            return UNKNOWN
        return "✅ Zakończono." if self.storage.deactivate(chat_id, int(number)) else "Nie ma takiego aktywnego powiadomienia."

    async def cmd_visits(self, chat_id: int, args: list[str]) -> Reply:
        vs = sorted((v for v in (await self.api.my_bookings()).bookings if v.active), key=lambda v: v.booked_from)
        if not vs:
            return "Brak nadchodzących wizyt."
        lines = [f"• {fmt_slot(v.booked_from.isoformat())} – {html.escape(v.business.name)}" for v in vs]
        return ("Twoje wizyty w Booksy:\n" + "\n".join(lines),
                [button(f"❌ Odwołaj {fmt_slot(v.booked_from.isoformat())}", f"/cancel {v.appointment_uid}") for v in vs])

    async def cmd_cancel(self, chat_id: int, args: list[str]) -> Reply:
        if not _UID.fullmatch(args[0]):
            return UNKNOWN
        a = await booking.cancellable(self.api, args[0])
        return (f"Odwołać wizytę <b>{a.booked_from:%d.%m %H:%M}</b> – {html.escape(a.business.name)}"
                + (f", {html.escape(a.total)}" if a.total else "") + "?",
                [button("✅ Tak, odwołaj", f"/cancelok {args[0]}")])

    async def cmd_cancelok(self, chat_id: int, args: list[str]) -> str:
        if not _UID.fullmatch(args[0]):
            return UNKNOWN
        return await booking.cancel(self.api, self.storage, chat_id, args[0])

    async def typed(self, chat_id: int, text: str) -> Reply | None:
        """Free text answering the last question; on a parse error the question stays open (just type again)."""
        kind, ctx = self._waiting[chat_id]
        if kind == "service":
            picks = self._listed.get(chat_id, [])
            if text.strip().isdigit():                     # typed number = same as tapping that button
                n = int(text)
                if 1 <= n <= len(picks):
                    del self._waiting[chat_id]
                    return await self.handle(chat_id, picks[n - 1])
                return f"Nie ma usługi nr {n} – wybierz 1–{len(picks)}."
            return await self.cmd_services(chat_id, ctx, phrase=text)
        if kind == "dates":
            start, end = parse_dates(text, timezones.today())
            del self._waiting[chat_id]
            return self.ask_times(f"{ctx} {start:%Y%m%d}-{end:%Y%m%d}")
        start, end = parse_times(text)
        del self._waiting[chat_id]
        return await self.cmd_find(Query.parse(f"{ctx} {start} {end}".split()))

    async def cmd_services(self, chat_id: int, salon: str, phrase: str | None = None) -> Reply:
        """Numbered list in the message (readable on a phone), short number buttons underneath."""
        b = (await self.api.business(business_id_arg(salon))).business
        self._waiting[chat_id] = ("service", str(b.id))   # typed text now searches this salon's services
        found = [(c.name, s, v) for c in b.service_categories for s in c.services
                 if s.active and s.is_available_for_customer_booking for v in s.variants]
        if not found:
            return f"<b>{html.escape(b.name)}</b>: brak usług do rezerwacji online."
        if phrase:
            found = [x for x in found if fold(phrase) in fold(x[1].name)]
            if not found:
                return f"Nie znalazłem „{html.escape(phrase)}” w {html.escape(b.name)}. Wpisz inną część nazwy."
        lines = [f"💈 <b>{html.escape(b.name)}</b>", "🔎 Pasujące usługi:" if phrase else "Wybierz numer usługi:"]
        category = None
        for n, (cat, s, v) in enumerate(found[:LIST_LIMIT], 1):
            if cat and cat != category:
                lines.append(f"\n<b>{html.escape(cat)}</b>")
                category = cat
            price = (v.service_price or "?").replace(",00", "")
            lines.append(f"<b>{n}.</b> {html.escape(s.name)} – {html.escape(price)} · {v.duration or '?'} min"
                         + (" ⚠" if v.needs_payment else ""))
        lines.append("")
        if len(found) > LIST_LIMIT:
            lines.append(f"Pokazuję {LIST_LIMIT} z {len(found)}.")
        if any(v.needs_payment for _, _, v in found):
            lines.append("⚠ = przedpłata/kaucja")
        lines.append("Stuknij albo wpisz numer, albo wpisz część nazwy usługi 🔎")
        picks = [(str(n), f"/pick {b.id} {v.id}") for n, (_, _, v) in enumerate(found[:LIST_LIMIT], 1)]
        self._listed[chat_id] = [cmd for _, cmd in picks]
        return "\n".join(lines), grid(picks)

    async def cmd_pick(self, chat_id: int, args: list[str]) -> Reply:
        """Service chosen: ask for a staffer when several do it, otherwise go straight to the date range."""
        b = (await self.api.business(int(args[0]))).business
        service, variant = find_variant(b, int(args[1]))
        if len(variant.staffer_ids) <= 1:
            return self.ask_days(chat_id, f"{b.id} {variant.id} {ANY_STAFFER}")
        staff = {s.id: s.name for s in b.staff}
        rows = [button("Dowolny pracownik", f"/days {b.id} {variant.id} {ANY_STAFFER}")]
        rows += [button(staff.get(i, str(i)), f"/days {b.id} {variant.id} {i}") for i in variant.staffer_ids]
        return f"<b>{html.escape(service.name)}</b> – u kogo?", rows

    def ask_days(self, chat_id: int, prefix: str) -> Reply:
        self._waiting[chat_id] = ("dates", prefix)
        return "Kiedy? Wpisz datę albo zakres dat, np. <code>5.12</code> albo <code>1.12-15.12</code>"

    def ask_times(self, prefix: str) -> Reply:
        rows = [button(label, f"/find {prefix} {a} {b}") for label, a, b in TIME_CHOICES]
        return "O jakiej porze?", rows + [button("🕐 Wpisz godziny", f"/asktimes {prefix}")]

    async def lookup(self, q: Query) -> tuple[Business, str]:
        """Validate the query against the salon and return it with a readable service name (incl. staffer)."""
        b = (await self.api.business(q.business_id)).business
        service, variant = find_variant(b, q.variant_id)
        name = service.name
        if q.staffer_id != ANY_STAFFER:
            if q.staffer_id not in variant.staffer_ids:
                raise ValueError("ten pracownik nie wykonuje tej usługi")
            name += f" – {next((s.name for s in b.staff if s.id == q.staffer_id), q.staffer_id)}"
        return b, name

    async def cmd_find(self, q: Query) -> Reply:
        """Search now (like luxmed-bot), then offer to keep watching the same query."""
        b, name = await self.lookup(q)
        slots = await find_slots(self.api, q)
        head = f"<b>{html.escape(name)}</b> – {html.escape(b.name)} ({q.scope()})\n"
        body = f"Wolne terminy ({len(slots)}):\n{fmt_slots(slots)}{salon_link(b.page_url)}" if slots else "Brak wolnych terminów."
        watch = [button("🔔 Powiadamiaj o nowych terminach", f"/watch {q.encode()}")]
        if not slots:
            return head + body, watch + [button("🤖 Rezerwuj automatycznie, gdy się pojawi", f"/auto {q.encode()}")]
        return head + body, (book_buttons(q.business_id, q.variant_id, q.staffer_id, slots) + watch
                             + [button("🤖 Rezerwuj automatycznie", f"/auto {q.encode()}")])

    async def cmd_auto(self, q: Query) -> Reply:
        """Explain what autobook will do and ask once more: it books a real appointment without asking again."""
        b, name = await self.lookup(q)
        variant = find_variant(b, q.variant_id)[1]
        if variant.needs_payment:
            raise ValueError("ta usługa wymaga przedpłaty/kaucji – autorezerwacja niemożliwa, wybierz „Powiadamiaj”")
        rule = ("<b>1 wizyta na każdy miesiąc z zakresu</b> (liczą się też wizyty w tym salonie umówione w aplikacji), "
                "potem kończę.")
        return (f"🤖 <b>{html.escape(name)}</b> – {html.escape(b.name)} ({q.scope()})\n"
                f"Zarezerwuję <b>pierwszy</b> wolny termin (także już dostępny) bez pytania "
                f"({html.escape((variant.service_price or '?').replace(',00', ''))}, płatność na miejscu) i dam znać. {rule}\n"
                "Odwołać wizytę możesz w /visits.",
                [button("✅ Włącz autorezerwację", f"/autoon {q.encode()}")])

    async def cmd_book(self, b: BookArgs) -> Reply:
        """First step: dry_run shows whether the slot is still free and what it costs; nothing is booked yet."""
        r = await booking.check(self.api, b)
        when = fmt_slot(b.start.isoformat())
        if r.needs_payment:
            return f"💳 {when} wymaga przedpłaty albo kaucji – bot nie płaci. Zarezerwuj ręcznie w Booksy."
        price = f", {html.escape(r.appointment.total)}" if r.appointment.total else ""
        return (f"Rezerwować <b>{when}</b>{price}?\n"
                "Płatność na miejscu, nic do zapłaty teraz.", [button("✅ Tak, rezerwuj", f"/confirm {b.encode()}")])

    async def cmd_watch(self, chat_id: int, q: Query, autobook: bool = False) -> Reply:
        if q.expired(timezones.today()):
            raise ValueError("ten zakres dat już minął")
        active = self.storage.chat_monitors(chat_id)
        friend = chat_id != self.owner
        max_monitors, max_auto = (FRIEND_MAX_MONITORS, FRIEND_MAX_AUTOBOOK) if friend else (MAX_MONITORS, MAX_AUTOBOOK)
        if len(active) >= max_monitors:
            raise ValueError(f"limit {max_monitors} powiadomień – zakończ któreś w /list")
        if autobook and sum(m.autobook for m in active) >= max_auto:
            raise ValueError(f"limit {max_auto} autorezerwacji naraz – zakończ którąś w /list")
        b, name = await self.lookup(q)
        if autobook and find_variant(b, q.variant_id)[1].needs_payment:
            raise ValueError("ta usługa wymaga przedpłaty/kaucji – autorezerwacja niemożliwa")
        m = self.storage.add_monitor(chat_id, b.id, b.name, b.page_url, q.variant_id, name, q.staffer_id, q.days,
                                     q.date_from and q.date_from.isoformat(), q.date_to and q.date_to.isoformat(),
                                     q.time_from, q.time_to, autobook)
        return await check_monitor(self.api, self.storage, m) or f"🔔 Powiadomię o nowych terminach: {describe(m)}"

    async def cmd_status(self, chat_id: int, args: list[str]) -> str:
        now = datetime.now(SERVICE_TZ)
        lines = ["📊 <b>Stan bota</b>"]
        last = self._last_ok.get(chat_id)
        lines.append(f"• Ostatnie udane sprawdzenie: {last:%d.%m %H:%M} ({int((now - last).total_seconds() // 60)} min temu)"
                     if last else "• Ostatnie udane sprawdzenie: jeszcze nie było od startu bota")
        try:
            await self.api.my_bookings()
            token = "✅ działa (sprawdzone teraz)"
        except SessionExpired:
            token = "❌ wygasł – /login"
        except ApiError as e:
            token = f"⚠️ nie udało się sprawdzić ({e.status or 'brak połączenia'})"
        if set_at := self.storage.token_set_at(chat_id):
            token += f", ustawiony {set_at.astimezone(SERVICE_TZ):%d.%m %H:%M}"
        lines.append(f"• Token Booksy: {token}")
        w = self.window
        if w:
            nxt = w.next_start(now)
            when = "trwa teraz" if w.active(now) else (f"najbliższe: {fmt_slot(nxt.isoformat())}" if nxt else "brak w 2 miesiące")
            lines.append(f"• Okno zapisów: {w.days}, {w.start:%H:%M}–{w.end:%H:%M}, "
                         f"co {w.seconds:.0f} s – {when}")
        else:
            lines.append("• Okno zapisów: nie ustawione (FAST_WINDOW)")
        if self.rehearsal_until:
            lines.append(f"• 🧪 Próba trwa do {self.rehearsal_until:%H:%M}")
        ms = self.storage.chat_monitors(chat_id)
        auto = [m for m in ms if m.autobook]
        lines.append(f"• Powiadomienia: {len(ms)} (/list), autorezerwacje: " + (str(len(auto)) if auto else "brak"))
        lines += [describe(m) for m in auto]
        return "\n".join(lines)

    async def updates_loop(self) -> None:
        offset = None
        while True:
            try:
                updates = await self.tg.updates(offset)
            except TelegramError as e:
                log.warning("telegram: %s", e)
                await asyncio.sleep(5)
                continue
            for u in updates:
                offset = u["update_id"] + 1             # advanced first: a message that crashes us is not retried forever
                try:
                    await self.on_update(u)
                except Exception:
                    log.exception("update %s", u.get("update_id"))

    async def on_update(self, u: dict) -> None:
        """One Telegram update: a message or a button press."""
        if cb := u.get("callback_query"):          # inline button pressed
            msg, text = cb.get("message") or {}, cb.get("data")
            try:
                await self.tg.call("answerCallbackQuery", callback_query_id=cb["id"])  # stop the spinner
            except TelegramError as e:
                log.warning("telegram: %s", e)
        else:
            msg = u.get("message") or {}
            text = msg.get("text")
        chat_id = (msg.get("chat") or {}).get("id")
        if not text or chat_id is None:
            return
        chat = msg.get("chat") or {}
        secret = text.startswith("/token") or self.storage.join_tries(chat_id) is not None   # Booksy token or bot password
        if secret and msg.get("message_id") and not cb:
            try:   # first: the secret must not stay in the chat even if handling it fails
                await self.tg.call("deleteMessage", chat_id=chat_id, message_id=msg["message_id"])
            except TelegramError as e:
                log.warning("telegram: %s", e)
        reply = await self.handle(chat_id, text, chat.get("first_name") or chat.get("username") or "")
        if reply:
            text, buttons = reply if isinstance(reply, tuple) else (reply, None)
            await self.send(chat_id, text, buttons)


# command -> (handler(bot, chat_id, args), allowed argument counts (None = any), owner only)
COMMANDS: dict[str, tuple[Callable, tuple[int, ...] | None, bool]] = {
    "/start": (Bot.cmd_help, None, False),
    "/help": (Bot.cmd_help, None, False),
    "/login": (Bot.cmd_login, None, False),
    "/token": (Bot.cmd_token, None, False),
    "/users": (Bot.cmd_users, None, True),
    "/kick": (Bot.cmd_kick, (1,), True),
    "/rehearse": (lambda bot, chat_id, args: bot.start_rehearsal(args), None, True),
    "/services": (lambda bot, chat_id, args: bot.cmd_services(chat_id, args[0]), (1,), False),
    "/pick": (Bot.cmd_pick, (2,), False),
    "/days": (lambda bot, chat_id, args: bot.ask_days(chat_id, " ".join(args)), (3,), False),
    "/hours": (lambda bot, chat_id, args: bot.ask_times(" ".join(args)), (4,), False),
    "/asktimes": (Bot.ask_typed_times, (4,), False),
    "/find": (lambda bot, chat_id, args: bot.cmd_find(Query.parse(args)), (6,), False),
    "/watch": (lambda bot, chat_id, args: bot.cmd_watch(chat_id, Query.parse(args)), (2, 3, 4, 6), False),
    "/auto": (lambda bot, chat_id, args: bot.cmd_auto(Query.parse(args)), (6,), False),
    "/autoon": (lambda bot, chat_id, args: bot.cmd_watch(chat_id, Query.parse(args), autobook=True), (6,), False),
    "/book": (lambda bot, chat_id, args: bot.cmd_book(BookArgs.parse(args)), (4,), False),
    "/confirm": (lambda bot, chat_id, args: booking.book(bot.api, bot.storage, BookArgs.parse(args), chat_id), (4,), False),
    "/status": (Bot.cmd_status, None, False),
    "/list": (Bot.cmd_list, None, False),
    "/stop": (Bot.cmd_stop, (1,), False),
    "/visits": (Bot.cmd_visits, None, False),
    "/cancel": (Bot.cmd_cancel, (1,), False),
    "/cancelok": (Bot.cmd_cancelok, (1,), False),
}


def owner_token(storage: Storage, owner_id: int | None) -> str:
    """The newer of the two: /token from the phone or BOOKSY_ACCESS_TOKEN in .env (re-read on every request)."""
    phone = storage.newer_token(owner_id, parse_env().get("BOOKSY_ACCESS_TOKEN")) if owner_id else None
    return phone or fresh_token()


def owner_fingerprint(storage: Storage, owner_id: int | None) -> str | None:
    """BOOKSY_FINGERPRINT, else one made up once and kept: a new one per restart looks like a new device every time."""
    if owner_id and not os.environ.get("BOOKSY_FINGERPRINT"):
        storage.add_user(owner_id, "")
        return storage.user(owner_id)[2]
    return os.environ.get("BOOKSY_FINGERPRINT")


def friend_client(storage: Storage, chat_id: int) -> BooksyClient:
    """A client with this friend's own token (read on every request) and fingerprint."""
    fingerprint = (storage.user(chat_id) or ("", None, None))[2]
    return make_client(token_provider=lambda: (storage.user(chat_id) or ("", None))[1], fingerprint=fingerprint)[0]


async def run() -> None:
    load_env()
    if not os.environ.get("TELEGRAM_BOT_TOKEN"):
        raise SystemExit("missing TELEGRAM_BOT_TOKEN in .env")
    owner = os.environ.get("TELEGRAM_CHAT_ID")
    storage = Storage(os.environ.get("BOT_DB", "booksy_bot.sqlite3"))
    owner_id = int(owner) if owner else None
    client, http = make_client(lambda: owner_token(storage, owner_id), owner_fingerprint(storage, owner_id))
    tg = Telegram(os.environ["TELEGRAM_BOT_TOKEN"])
    bot = Bot(tg, client, storage, owner_id, functools.partial(friend_client, storage))
    try:
        bot.username = (await tg.call("getMe"))["username"]
    except (TelegramError, KeyError) as e:
        log.warning("telegram getMe: %s", e)
    lo, hi = interval()
    window = FastWindow.parse(os.environ["FAST_WINDOW"]) if os.environ.get("FAST_WINDOW") else None
    try:
        await tg.call("setMyCommands", commands=BOT_COMMANDS)   # the "/" menu in Telegram
    except TelegramError as e:
        log.warning("telegram: %s", e)
    log.info("bot started; checking every %.0f-%.0f min%s", lo / 60, hi / 60,
             f"; autobook every {window.seconds:.0f}s on {window.days} "
             f"{window.start:%H:%M}-{window.end:%H:%M}" if window else "")
    try:
        await asyncio.gather(bot.updates_loop(), bot.monitor_loop(lo, hi, window))
    finally:
        await http.aclose()
        for c in bot._friend_clients.values():
            await c.aclose()
        await tg.aclose()


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    logging.getLogger("httpx").setLevel(logging.WARNING)  # httpx logs full URLs, and the Telegram URL contains the bot token
    try:
        asyncio.run(run())
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
