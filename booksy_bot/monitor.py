"""The polling side of the bot: what a monitor reports or books, and the loop that checks all of them.
Bot (bot.py) adds the Telegram commands on top of MonitorLoop."""
import asyncio
import html
import logging
import random
import time
from collections import Counter
from collections.abc import Callable
from datetime import date, datetime, timedelta, timezone

from booksy_bot import booking, timezones
from booksy_bot.api.client import BooksyClient
from booksy_bot.api.http import ApiChanged, ApiError, RateLimited, SessionExpired
from booksy_bot.booking import BookArgs
from booksy_bot.query import Query
from booksy_bot.scheduler import FastWindow, next_delay
from booksy_bot.storage import Monitor, Storage
from booksy_bot.telegram import Telegram, TelegramError
from booksy_bot.texts import Buttons, Reply, book_buttons, describe, fmt_slot, fmt_slots, salon_link
from booksy_bot.timezones import SERVICE_TZ

log = logging.getLogger("bot")
AUTOBOOK_TRIES = 3         # slots tried in one cycle when the earlier ones were just taken (the opening rush)


async def find_slots(client: BooksyClient, q: Query, now: date | None = None, retries: int | None = None) -> list[str]:
    """Free slot starts (ISO, Europe/Warsaw) inside the query's date window and time range."""
    start, end = q.window(now or timezones.today())
    if start > end:
        return []
    r = await client.time_slots(q.business_id, q.variant_id, start, end, q.staffer_id, retries=retries)
    return sorted(dt.isoformat() for d in r.days if start <= d.day <= end for dt in d.starts()
                  if q.time_from <= dt.hour * 60 + dt.minute <= q.time_to)


async def check_monitor(client: BooksyClient, storage: Storage, m: Monitor, now: date | None = None,
                        slots: list[str] | None = None, dry: dict[int, str] | None = None) -> Reply | None:
    """Fetch slots (unless given), remember them, and return a message only when something new appeared (or on the first check)."""
    current = set(slots if slots is not None else await find_slots(client, Query.of(m), now))
    new, first = storage.update_slots(m.id, current)
    if new and not first:
        before = {s[:7] for s in current - set(new)}
        for month in sorted({s[:7] for s in new} - before):
            # shortcut: a sold-out month that gets one cancellation also looks "opened"; the slot count tells them apart
            log.info("monitor %s: month %s opened, %d new slots", m.id, month, sum(s.startswith(month) for s in new))
    if (m.autobook or dry is not None) and current:
        return await autobook(client, storage, m, sorted(current), dry)
    if dry is not None:
        return None                                       # rehearsal: no ordinary notifications
    if first and m.autobook:
        return f"🤖 Zarezerwuję automatycznie pierwszy wolny termin: {describe(m)}"
    if first:
        return f"🔔 Powiadomię o nowych terminach: {describe(m)}"
    if new:
        return (f"🆕 Nowe terminy – {describe(m)}\n{fmt_slots(new)}{salon_link(m.business_url)}",
                book_buttons(m.business_id, m.variant_id, m.staffer_id, new))
    return None


async def rehearse(client: BooksyClient, m: Monitor, slots: list[str], reported: dict[int, str]) -> Reply | None:
    """Rehearsal of the booking window: what autobook would book, checked with dry_run only. One message per new pick."""
    if reported.get(m.id) == slots[0]:
        return None                        # same pick as last cycle: no repeated dry_run every 10 s
    for s in slots[:AUTOBOOK_TRIES]:
        try:
            r = await booking.check(client, BookArgs.of(m.business_id, m.variant_id, m.staffer_id, s))
        except ValueError as e:
            log.info("monitor %s: rehearsal %s skipped: %s", m.id, s, e)
            continue
        log.info("monitor %s: rehearsal would book %s", m.id, s)
        reported[m.id] = slots[0]
        price = f", {html.escape(r.appointment.total)}" if r.appointment.total else ""
        refuse = " – ale wymaga przedpłaty, więc bym odmówił" if r.needs_payment else ""
        return f"🧪 Próba: zarezerwowałbym {fmt_slot(s)}{price}{refuse} – {describe(m)}\nNic nie zostało zarezerwowane."
    return None


def range_months(m: Monitor) -> set[str]:
    """'YYYY-MM' of every month the monitor's date range (from today on) touches."""
    start, end = Query.of(m).window(timezones.today())
    return {f"{start.year + (start.month - 1 + i) // 12}-{(start.month - 1 + i) % 12 + 1:02d}"
            for i in range((end.year - start.year) * 12 + end.month - start.month + 1)}


async def autobook(client: BooksyClient, storage: Storage, m: Monitor, slots: list[str],
                   dry: dict[int, str] | None = None) -> Reply | None:
    """Book the earliest free slot in a month without a bot booking in this salon yet (1 visit a month).
    booking.book re-checks the slot, refuses payments and never books the same slot twice.
    Booked -> ends once every month of the date range has a visit. Slot gone meanwhile -> the next one
    (up to AUTOBOOK_TRIES), then the next check. Anything else -> back to notifications only.
    dry (rehearsal): monitor id -> slot already reported; nothing is booked or switched off."""
    taken = storage.booked_months(m.business_id, m.chat_id)
    slots = [s for s in slots if s[:7] not in taken
             and not storage.blocking(m.business_id, m.staffer_id, s, m.chat_id)            # not someone else's
             and storage.booking_status(m.business_id, m.staffer_id, s) != ("cancelled", m.chat_id)]   # they gave up this very one
    if not slots:
        return None
    try:
        taken |= await booking.visit_months(client, m.business_id)    # visits booked by hand in the app
        if range_months(m) <= taken:   # about to end the monitor: decide on a fresh list, not one up to 5 min old
            taken = storage.booked_months(m.business_id, m.chat_id) | await booking.visit_months(client, m.business_id, max_age=0)
    except SessionExpired:
        raise
    except ApiError as e:
        log.warning("monitor %s: visit list unavailable (%s), using the bot's own bookings only", m.id, e)  # do not miss the slot
    if range_months(m) <= taken:
        if dry is not None:
            return None
        storage.deactivate(m.chat_id, m.id)
        return f"✅ Każdy miesiąc z zakresu ma już wizytę w tym salonie – kończę {describe(m)}"
    slots = [s for s in slots if s[:7] not in taken]
    if not slots:
        return None
    if dry is not None:
        return await rehearse(client, m, slots, dry)
    for s in slots[:AUTOBOOK_TRIES]:       # each try: fresh dry_run + one booking attempt recorded per slot
        b = BookArgs.of(m.business_id, m.variant_id, m.staffer_id, s)
        try:
            msg = await booking.book(client, storage, b, m.chat_id)
            break
        except ValueError as e:            # gone in the meantime: someone was faster, try the next one now
            log.info("monitor %s: autobook %s skipped: %s", m.id, s, e)
    else:
        return None
    if storage.booking_status(b.business_id, b.staffer_id, b.start.isoformat()) == ("confirmed", m.chat_id):
        if range_months(m) <= storage.booked_months(m.business_id, m.chat_id) | taken:
            storage.deactivate(m.chat_id, m.id)
            return f"🤖 {msg}\n{describe(m)}{salon_link(m.business_url)}"
        return (f"🤖 {msg}\n{describe(m)}{salon_link(m.business_url)}\n"
                "Pilnuję dalej pozostałych miesięcy z zakresu – 1 wizyta na miesiąc (zakończysz w /list).")
    storage.stop_autobook(m.id)
    return (f"⚠️ Autorezerwacja wyłączona, dalej tylko powiadamiam – {describe(m)}\n{msg}\n\n"
            f"Wolne terminy:\n{fmt_slots(slots)}{salon_link(m.business_url)}",
            book_buttons(m.business_id, m.variant_id, m.staffer_id, slots))


class MonitorLoop:
    def __init__(self, tg: Telegram, client: BooksyClient, storage: Storage, owner_chat_id: int | None,
                 friend_client: Callable[[int], BooksyClient] | None = None):
        """client = the owner's Booksy account (.env); friend_client(chat_id) = a client with that friend's own token."""
        self.tg, self.client, self.storage, self.owner = tg, client, storage, owner_chat_id
        self._friend_client = friend_client
        self._friend_clients: dict[int, BooksyClient] = {}
        self._alerted: set[str] = set()    # one alert per problem until it is resolved
        self._prechecked: date | None = None   # day of the last pre-window token check
        self.window: FastWindow | None = None               # set by monitor_loop; /status shows it
        self._last_ok: dict[int, datetime] = {}            # chat -> last monitor check that worked (/status)
        self._errors = 0                                   # failed monitor checks since start (rehearsal summary)
        # Rehearsal (/rehearse): the booking window's pace on the owner's monitors, dry_run only.
        self.rehearsal_until: datetime | None = None
        self._rehearsal: dict[str, float] = {}
        self._reported: dict[int, str] = {}
        self._wake = asyncio.Event()                       # wakes the monitor loop at once (rehearsal start/stop)

    def client_for(self, chat_id: int) -> BooksyClient:
        if chat_id == self.owner or self._friend_client is None:
            return self.client
        if chat_id not in self._friend_clients:
            self._friend_clients[chat_id] = self._friend_client(chat_id)
        return self._friend_clients[chat_id]

    def is_friend(self, chat_id: int) -> bool:
        return chat_id != self.owner and self.storage.user(chat_id) is not None

    def token_message(self, chat_id: int) -> str:
        if chat_id == self.owner:
            return "🔑 Token Booksy wygasł. Podłącz konto ponownie: /login (albo nowy BOOKSY_ACCESS_TOKEN w .env)."
        return "🔑 Brak ważnego tokenu Booksy – podłącz konto: /login."

    async def send(self, chat_id: int, text: str, buttons: Buttons | None = None) -> None:
        """Send, but a failed message (bot blocked by that person, Telegram down) only gets logged: loops go on."""
        try:
            await self.tg.send(chat_id, text, buttons)
        except TelegramError as e:
            log.warning("telegram send to %s: %s", chat_id, e)

    async def alert(self, key: str, chat_id: int, text: str) -> None:
        if key not in self._alerted:
            self._alerted.add(key)
            await self.send(chat_id, text)

    async def token_expired(self, chat_id: int, prefix: str) -> None:
        """One alert per expiry; logs how long the token lived (Booksy does not say)."""
        key = f"token:{chat_id}"
        if key in self._alerted:
            return
        note = ""
        if set_at := self.storage.token_set_at(chat_id):
            hours = (datetime.now(timezone.utc) - set_at).total_seconds() / 3600
            log.info("token of %s expired %.1f h after it was set (%s UTC)", chat_id, hours, set_at)
            age = f"{hours:.0f} h" if hours < 48 else f"{hours / 24:.0f} dni"
            note = f"\n(Poprzedni token działał ok. {age}.)"
        await self.alert(key, chat_id, prefix + self.token_message(chat_id) + note)

    async def pre_window_check(self) -> None:
        """Before the booking window: a real request per autobook person, so an expired token is fixed in time.
        Everyone hears the result, also a good one: no message at all means the bot is not running."""
        autobooks = Counter(m.chat_id for m in self.storage.active_monitors() if m.autobook)
        for chat_id, count in autobooks.items():
            try:
                await self.client_for(chat_id).my_bookings()     # time_slots answers even with an expired token
            except SessionExpired:
                self._alerted.discard(f"token:{chat_id}")    # remind again even if told hours ago
                await self.token_expired(chat_id, "⏰ Za niecałą godzinę otwarcie zapisów – autorezerwacja nie zadziała. ")
            except ApiError as e:
                log.warning("pre-window check %s: %s", chat_id, e)
                await self.send(chat_id, "⚠️ Za niecałą godzinę otwarcie zapisów, a Booksy teraz nie odpowiada. "
                                         "Działam dalej, sprawdź później /status.")
            else:
                await self.send(chat_id, f"✅ Za niecałą godzinę otwarcie zapisów. Token działa, autorezerwacje: {count}.")

    async def settle(self, client: BooksyClient, m: Monitor) -> bool:
        """Compare the bot's bookings of this person in this salon with Booksy; True = something changed (they were told)."""
        try:
            notes = await booking.reconcile(client, self.storage, m.business_id, m.chat_id)
        except ApiError as e:                           # also an expired token: the check itself still works without it
            log.warning("monitor %s: cannot compare bookings with Booksy: %s", m.id, e)
            return False
        if notes:
            await self.send(m.chat_id, "\n".join(notes))
        return bool(notes)

    async def check_all(self, fast: bool = False, dry: bool = False) -> None:
        """fast = inside the booking-opening window: only autobook monitors, no pauses between them.
        dry = rehearsal: the owner's monitors (all of them) as if autobook, but dry_run only."""
        expired: set[int] = set()
        # fast: one time_slots per query per cycle, through whichever account asks first (fewer requests from our IP).
        # Not outside the window, so each person's token is still checked there before the window opens.
        settled: set[tuple[int, int]] = set()           # (person, salon) whose bookings turned out different in Booksy
        fetched: dict[Query, list[str] | None] = {}     # None = failed this cycle: nobody asks again until the next one
        # the owner first: in the same cycle their monitors book before friends' (priority on the same barber)
        for m in sorted(self.storage.active_monitors(), key=lambda m: m.chat_id != self.owner):
            if (dry and m.chat_id != self.owner) or (fast and not (m.autobook or dry)) or m.chat_id in expired:
                continue
            if m.chat_id != self.owner and not self.is_friend(m.chat_id):
                continue                                  # kicked during this cycle: no client, no messages
            if fast and Query.of(m) in fetched and fetched[Query.of(m)] is None:
                continue
            if Query.of(m).expired(timezones.today()):
                self.storage.deactivate(m.chat_id, m.id)
                await self.send(m.chat_id, f"⌛ Zakres dat minął – kończę {describe(m)}")
                continue
            client, q = self.client_for(m.chat_id), Query.of(m)
            try:
                if m.autobook and not fast:             # not in the window: no extra requests there
                    if (m.chat_id, m.business_id) in settled or await self.settle(client, m):
                        settled.add((m.chat_id, m.business_id))
                        continue                        # a month may be free again: time until the next check to say no
                if fast and q not in fetched:
                    fetched[q] = await find_slots(client, q, retries=0)
                msg = await check_monitor(client, self.storage, m, slots=fetched.get(q), dry=self._reported if dry else None)
            except SessionExpired:
                self._errors += 1
                expired.add(m.chat_id)                        # one person's token: the others go on
                await self.token_expired(m.chat_id, "Powiadomienia wstrzymane. ")
                continue
            except RateLimited as e:
                self._errors += 1
                log.warning("monitor %s: %s – rest of this cycle skipped", m.id, e)   # do not keep knocking on a 429
                return
            except ApiChanged as e:
                self._errors += 1
                log.error("monitor %s: %s", m.id, e)
                await self.alert(f"changed:{m.id}", m.chat_id, f"⚠️ Booksy zmienił format odpowiedzi – powiadomienie #{m.id} może nie działać. Szczegóły w logu.")
                continue
            except ApiError as e:
                self._errors += 1
                log.warning("monitor %s: %s", m.id, e)  # outage / limit: try next cycle
                if fast:
                    fetched.setdefault(q, None)             # the slot fetch failed: same query, same answer this cycle
                continue
            except Exception:                           # any bug: skip this monitor only
                self._errors += 1
                log.exception("monitor %s", m.id)
                continue
            self._last_ok[m.chat_id] = datetime.now(SERVICE_TZ)
            self._alerted.discard(f"token:{m.chat_id}")
            self._alerted.discard(f"changed:{m.id}")
            if msg:
                text, buttons = msg if isinstance(msg, tuple) else (msg, None)
                await self.send(m.chat_id, text, buttons)
            if not fast:
                await asyncio.sleep(random.uniform(2, 5))  # spread requests

    async def monitor_loop(self, min_s: float, max_s: float, window: "FastWindow | None" = None) -> None:
        self.window = window
        while True:
            now = datetime.now(SERVICE_TZ)
            real = bool(window and window.active(now))
            dry = not real and self.rehearsal_until is not None and now < self.rehearsal_until   # the real window wins
            t0 = time.monotonic()
            try:
                if window and window.precheck_due(now) and self._prechecked != now.date():
                    self._prechecked = now.date()
                    await self.pre_window_check()
                await self.check_all(real or dry, dry=dry)
                if dry:
                    self._rehearsal["cycles"] += 1
                    self._rehearsal["secs"] += time.monotonic() - t0
                if self.rehearsal_until and datetime.now(SERVICE_TZ) >= self.rehearsal_until:
                    await self.end_rehearsal()
            except Exception:                           # the loop must outlive any bug: it is what books on the 1st
                log.exception("monitor loop")
            if dry:
                delay = (window.seconds if window else 10) * random.uniform(0.7, 1.3)
            else:
                delay = next_delay(datetime.now(SERVICE_TZ), min_s, max_s, window)
            await self.nap(delay)

    async def nap(self, seconds: float) -> None:
        """Sleep until the next check; /rehearse wakes the loop at once."""
        self._wake.clear()
        try:
            await asyncio.wait_for(self._wake.wait(), seconds)
        except TimeoutError:
            pass

    def start_rehearsal(self, args: list[str]) -> str:
        if args[:1] == ["stop"]:
            if not self.rehearsal_until:
                return "Próba nie trwa."
            self.rehearsal_until = datetime.now(SERVICE_TZ)
            self._wake.set()
            return "🧪 Kończę próbę – podsumowanie za chwilę."
        minutes = int(args[0]) if args and args[0].isdigit() else 10
        if not 1 <= minutes <= 30:
            raise ValueError("próba trwa 1–30 minut")
        if not self.storage.chat_monitors(self.owner):
            return "Najpierw ustaw powiadomienie dla salonu (wyślij link) – próba sprawdza Twoje aktywne powiadomienia."
        self.rehearsal_until = datetime.now(SERVICE_TZ) + timedelta(minutes=minutes)
        self._rehearsal = {"cycles": 0, "secs": 0.0, "errors": self._errors}
        self._reported = {}
        self._wake.set()
        every = self.window.seconds if self.window else 10
        return (f"🧪 Próba okna zapisów przez {minutes} min: co ~{every:.0f} s sprawdzam Twoje powiadomienia "
                "(wszystkie, także bez 🤖) jak w oknie, ale <b>nic nie rezerwuję</b> – tylko sprawdzam termin (dry_run). "
                "Napiszę, co bym zarezerwował, a na końcu podsumowanie. Przerwiesz: /rehearse stop")

    async def end_rehearsal(self) -> None:
        st, self.rehearsal_until = self._rehearsal, None
        cycles = int(st.get("cycles", 0))
        avg = st.get("secs", 0.0) / cycles if cycles else 0.0
        found = len(self._reported)
        await self.send(self.owner, f"🧪 Próba zakończona: {cycles} cykli, średnio {avg:.1f} s na cykl, "
                                    f"błędy: {self._errors - int(st.get('errors', 0))}. "
                                    + (f"Terminy do rezerwacji znalezione w {found} powiadomieniach." if found
                                       else "Nie było wolnych terminów do rezerwacji."))
