"""Booking a slot from a Telegram message: check with dry_run/, the user confirms, then book exactly once.

Safety rules (booking-flow-safety): fresh dry_run right before the real POST, stop on any payment/deposit,
one attempt per person (and per staffer) at a start time, stored in SQLite before sending, never resent after an
unknown outcome until Booksy's own list shows there is no such visit (reconcile).
Booksy has no slot lock, so there is nothing to roll back.
"""
import html
import logging
from dataclasses import dataclass
from datetime import datetime

from booksy_bot.api.client import VISITS_PAGE, BooksyClient
from booksy_bot.api.http import ApiError, RateLimited, SessionExpired
from booksy_bot.api.models import AppointmentDetails, AppointmentResponse, BookingItem
from booksy_bot.storage import Storage
from booksy_bot.timezones import SERVICE_TZ, local_slot

log = logging.getLogger("booking")
SLOT_FMT = "%Y%m%d%H%M"      # local wall-clock in button commands (callback_data max 64 bytes)
TAKEN = "ten termin jest już zajęty albo niedostępny"
FREE_AGAIN = ("Jeśli w tym miesiącu nie masz innej wizyty w tym salonie, włączona autorezerwacja może zająć nowy termin "
              "(zakończysz ją w /list).")


def now() -> datetime:
    return datetime.now(SERVICE_TZ)


@dataclass(frozen=True)
class BookArgs:
    business_id: int
    variant_id: int
    staffer_id: int
    start: datetime          # aware, Europe/Warsaw

    @classmethod
    def parse(cls, args: list[str]) -> "BookArgs":
        local = datetime.strptime(args[3], SLOT_FMT)
        return cls(int(args[0]), int(args[1]), int(args[2]), local_slot(local.date(), local.time()))

    @classmethod
    def of(cls, business_id: int, variant_id: int, staffer_id: int, iso: str) -> "BookArgs":
        return cls(business_id, variant_id, staffer_id, datetime.fromisoformat(iso).astimezone(SERVICE_TZ))

    def encode(self) -> str:
        return f"{self.business_id} {self.variant_id} {self.staffer_id} {self.start:{SLOT_FMT}}"


async def check(client: BooksyClient, b: BookArgs) -> AppointmentResponse:
    """dry_run for exactly this slot; ValueError with a readable reason when it can no longer be booked."""
    if b.start <= now():
        raise ValueError("ten termin już minął")
    try:
        r = await client.dry_run(b.business_id, b.variant_id, b.staffer_id, b.start)
    except SessionExpired:
        raise
    except ApiError as e:
        if e.status == 400:      # e.g. matcher_conflict: "usługa nie jest dostępna w wybranym czasie"
            raise ValueError(TAKEN) from e
        raise
    if r.appointment.booked_from != b.start.replace(tzinfo=None):
        raise ValueError(f"Booksy zwrócił inną godzinę ({r.appointment.booked_from:%d.%m %H:%M}) – nie rezerwuję")
    return r


async def book(client: BooksyClient, storage: Storage, b: BookArgs, chat_id: int | None = None) -> str:
    """Re-check and book once. Returns the message (HTML) for the user; ApiError before sending propagates.
    ValueError = the slot is gone, nothing booked: the caller may try another one."""
    claim = b.business_id, b.staffer_id, b.start.isoformat()
    blocked = storage.start_booking(*claim, chat_id)
    if blocked:                                   # maybe only an outdated record: compare with Booksy, claim again
        try:
            await reconcile(client, storage, b.business_id, chat_id)
        except ApiError as e:
            log.warning("cannot compare bookings with Booksy: %s", e)
        blocked = storage.start_booking(*claim, chat_id)
    if blocked == "confirmed":
        return "✅ Ten termin jest już zarezerwowany przez bota."   # by this person or a friend: one slot, one visit
    if blocked:  # pending / unknown: an earlier attempt may have booked it
        return ("⚠️ Wcześniejsza próba rezerwacji tego terminu nie dała pewnej odpowiedzi. "
                "Sprawdź wizyty w aplikacji Booksy – nie ponawiam, żeby nie zarezerwować dwa razy. "
                "Jeśli wizyty tam nie ma, spróbuj ponownie po 30 minutach.")
    sent, status, uid = False, "unknown", None   # pessimistic default for anything unexpected after sending
    try:
        r = await check(client, b)                # the slot may have gone since the user saw the message
        if r.needs_payment:
            return "💳 Ten termin wymaga przedpłaty albo kaucji – bot nie płaci. Zarezerwuj ręcznie w Booksy."
        sent = True
        try:
            res = await client.book(b.business_id, b.variant_id, b.staffer_id, b.start)
        except (SessionExpired, RateLimited):
            status = "failed"                     # 401/403/429: the server did not act
            raise
        except ApiError as e:
            if e.status is not None and 400 <= e.status < 500:
                status = "failed"                 # refused by the server, nothing booked
                log.warning("booking refused: %s", e)
                if e.status == 400:               # taken between the dry_run and this POST (the usual race at the opening)?
                    if any(x.get("code") == "matcher_conflict" for x in e.errors):
                        raise ValueError(TAKEN) from e
                    await check(client, b)        # that code was seen only from dry_run: under another one, dry_run tells
                return f"❌ Booksy odrzucił rezerwację: {html.escape(e.reason)}"
            uid = await visit_at(client, b)               # unknown outcome: Booksy's own list says whether it happened
            if uid is None:
                return ("⚠️ Brak pewnej odpowiedzi od Booksy – rezerwacja mogła się udać. Sprawdź wizyty w aplikacji Booksy. "
                        "Nie ponawiam, żeby nie zarezerwować dwa razy.")
        else:
            uid = res.appointment.appointment_uid or await visit_at(client, b)
            if uid is None:
                return "⚠️ Booksy odpowiedział bez numeru wizyty – sprawdź w aplikacji Booksy, czy rezerwacja jest."
        status = "confirmed"
        return (f"✅ Zarezerwowano {b.start:%d.%m %H:%M}" + (f", {html.escape(r.appointment.total)}" if r.appointment.total else "")
                + ". Odwołać możesz w /visits.")
    finally:
        storage.finish_booking(*claim, status if sent else "failed", None if uid is None else str(uid))


def find_visit(visits: list[BookingItem], business_id: int, start: datetime) -> str | None:
    """uid of the active visit at exactly this salon and start."""
    local = start.replace(tzinfo=None)                # the list has naive local wall-clock times
    return next((str(v.appointment_uid) for v in visits
                 if v.active and v.business.id == business_id and v.booked_from == local), None)


async def visit_at(client: BooksyClient, b: BookArgs) -> str | None:
    """uid of my active visit at exactly this salon and start, from Booksy's list; None if absent or the list fails."""
    try:
        visits = (await client.my_bookings()).bookings
    except ApiError:
        return None
    return find_visit(visits, b.business_id, b.start)


async def reconcile(client: BooksyClient, storage: Storage, business_id: int, chat_id: int | None) -> list[str]:
    """Bring the bot's records of this person's future visits in line with Booksy; otherwise an attempt without a clear
    outcome (timeout, killed process) or a visit cancelled in the app blocks its slot and month for good.
    Returns what changed, for the user. Sends nothing when there is nothing to compare."""
    attempts = [a for a in storage.unsettled(business_id, chat_id) if datetime.fromisoformat(a.slot) > now()]
    if not attempts:
        return []
    unclear = any(a.status != "confirmed" for a in attempts)
    visits = (await client.my_bookings(max_age=0 if unclear else 1800)).bookings
    notes = []
    for a in attempts:
        start = datetime.fromisoformat(a.slot)
        when = f"{start:%d.%m %H:%M}"
        uid = find_visit(visits, business_id, start)
        if a.status == "confirmed":
            if uid or not a.appointment_uid:
                continue
            try:                                           # not on the list: ask about this very visit
                visit = (await client.appointment(a.appointment_uid)).appointment
            except ApiError as e:
                log.warning("visit %s of %s: %s", when, chat_id, e)      # cannot tell: the record stays
                continue
            if visit.booked_from == start.replace(tzinfo=None) and visit.status != "C":
                if visit.status != "A":            # maybe waiting for the salon: freeing it could end in a second visit
                    log.warning("visit %s of %s has unknown status %r, keeping it", when, chat_id, visit.status)
                continue
            storage.settle(business_id, a, "cancelled", a.appointment_uid)
            notes.append(f"ℹ️ Wizyta {when} ({html.escape(visit.business.name)}) została odwołana albo przełożona poza botem. {FREE_AGAIN}")
        elif uid:
            storage.settle(business_id, a, "confirmed", uid)
            notes.append(f"✅ Sprawdzone: wizyta {when} jest w Booksy – wcześniejsza próba rezerwacji się udała.")
        elif len(visits) < VISITS_PAGE:                    # the whole list, and it is not there
            storage.settle(business_id, a, "failed", None)
            notes.append(f"ℹ️ Sprawdzone: rezerwacja {when} nie doszła do skutku. {FREE_AGAIN}")
    for n in notes:
        log.info("salon %s, chat %s: %s", business_id, chat_id, n)
    return notes


async def visit_months(client: BooksyClient, business_id: int, max_age: float = 300) -> set[str]:
    """'YYYY-MM' of my active visits in this salon, also those booked by hand in the app.
    A list up to 5 min old is fine for skipping months (the bot's own bookings reset it); max_age=0 for final decisions."""
    visits = (await client.my_bookings(max_age=max_age)).bookings
    return {f"{v.booked_from:%Y-%m}" for v in visits if v.active and v.business.id == business_id}


async def cancellable(client: BooksyClient, uid: str) -> AppointmentDetails:
    """Fresh state of one of my visits (the token's account: Booksy refuses other people's); ValueError if not cancellable."""
    a = (await client.appointment(uid)).appointment
    if a.status != "A":
        raise ValueError("ta wizyta nie jest już aktywna (może została odwołana)")
    if not a.actions.cancel:
        raise ValueError("Booksy nie pozwala już odwołać tej wizyty (minął termin salonu) – zadzwoń do salonu")
    return a


async def cancel(client: BooksyClient, storage: Storage, chat_id: int, uid: str) -> str:
    """Cancel once, then confirm with a fresh GET: the POST's own answer is not trusted (unknown outcome is possible)."""
    a = await cancellable(client, uid)                    # fresh _version; a double click finds it already cancelled
    try:
        await client.cancel(uid, a.version)
    except SessionExpired:
        raise
    except ApiError as e:
        if e.status is not None and 400 <= e.status < 500:
            log.warning("cancel refused: %s", e)
            return f"❌ Booksy odrzucił odwołanie: {html.escape(e.reason)}"
        # unknown outcome or unexpected body: the GET below says what happened
    if (await client.appointment(uid)).appointment.status == "A":
        return "⚠️ Booksy nie potwierdził odwołania – sprawdź wizytę w aplikacji Booksy."
    storage.cancelled(chat_id, uid)                         # the bot's own record, if it booked this visit
    return f"✅ Odwołano wizytę {a.booked_from:%d.%m %H:%M} – {html.escape(a.business.name)}."
