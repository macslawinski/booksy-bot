"""Response models. Fields the bot relies on are required, so a renamed/removed field raises ApiChanged instead of a silent None."""
import datetime as dt
import logging
from typing import Any

from pydantic import BaseModel, ConfigDict, Field

from booksy_bot.timezones import NonexistentLocalTime, local_slot

log = logging.getLogger("api")


class _Model(BaseModel):
    model_config = ConfigDict(extra="ignore", populate_by_name=True)


class Slot(_Model):
    at: dt.time = Field(alias="t")      # local wall-clock time (Europe/Warsaw)
    p: str | None = None                # meaning unknown; always "" in observed traffic


class Day(_Model):
    day: dt.date = Field(alias="date")
    slots: list[Slot]
    working_day: Any = None             # only null observed so far

    def starts(self) -> list[dt.datetime]:
        """Slot start times as timezone-aware datetimes; DST handled in one place.
        A time skipped by the March jump cannot be booked: left out, so it does not hide the other slots."""
        out = []
        for s in self.slots:
            try:
                out.append(local_slot(self.day, s.at))
            except NonexistentLocalTime as e:
                log.warning("slot skipped: %s", e)
        return out


class TimeSlotsResponse(_Model):
    days: list[Day] = Field(alias="time_slots")


class Staffer(_Model):
    id: int
    name: str
    visible: bool = True
    active: bool = True


class Variant(_Model):
    id: int                                                    # = service_variant_id for time_slots / booking
    duration: int | None = None                                # minutes
    price: float | None = None
    service_price: str | None = None                           # display text, e.g. "60,00 zł"
    prepayment: float = 0.0
    deposit: float = 0.0
    staffer_ids: list[int] = Field(default_factory=list, alias="staffer_id")

    @property
    def needs_payment(self) -> bool:
        """Prepayment or deposit required: the bot must not auto-book these (booking-flow-safety #4)."""
        return self.prepayment > 0 or self.deposit > 0


class Service(_Model):
    id: int
    name: str
    active: bool = True
    is_available_for_customer_booking: bool = True
    variants: list[Variant]


class ServiceCategory(_Model):
    name: str = ""
    services: list[Service]


class Business(_Model):
    id: int
    name: str
    staff: list[Staffer]
    service_categories: list[ServiceCategory]
    url: str | None = None                                     # slug part after booksy.com/pl-pl/

    @property
    def page_url(self) -> str:
        return f"https://booksy.com/pl-pl/{self.url or self.id}"

    def bookable_services(self) -> list[Service]:
        return [s for c in self.service_categories for s in c.services if s.active and s.is_available_for_customer_booking]


class BusinessResponse(_Model):
    business: Business


# ---------- booking (dry_run/ and the real POST share this shape) ----------

class Subbooking(_Model):
    staffer_id: int
    booked_from: dt.datetime                                   # naive local wall-clock (Europe/Warsaw)


class Appointment(_Model):
    appointment_uid: int | str | None = None                   # null in dry_run, set once really booked
    booked_from: dt.datetime
    total: str | None = None                                   # display text, e.g. "330,00 zł"
    payment_info: dict[str, Any] = Field(default_factory=dict)
    subbookings: list[Subbooking]


class AppointmentPayment(_Model):
    prepayment_total: float                                    # sent as strings ("0.00"); pydantic converts
    cancellation_fee_total: float


class AppointmentResponse(_Model):
    appointment: Appointment
    payment: AppointmentPayment | None = Field(default=None, alias="appointment_payment")

    @property
    def needs_payment(self) -> bool:
        """Anything to pay or pre-authorise now: the bot must stop and leave it to a human (booking-flow-safety #4).
        Missing payment data counts as 'needs payment' — fail safe."""
        p = self.payment
        return p is None or p.prepayment_total > 0 or p.cancellation_fee_total > 0 or bool(self.appointment.payment_info.get("payable"))


# ---------- one booked appointment: GET me/appointments/{uid}/ (real response 2026-11-26) ----------

class AppointmentActions(_Model):
    cancel: bool                                               # false once the salon's cancel deadline has passed


class BusinessRef(_Model):
    id: int
    name: str


class AppointmentDetails(_Model):
    appointment_uid: int | str
    version: int = Field(alias="_version")                     # sent back with the cancel action
    status: str                                                # "A" = active (observed); other codes unknown
    booked_from: dt.datetime                                   # naive local wall-clock (Europe/Warsaw)
    total: str | None = None
    actions: AppointmentActions
    business: BusinessRef


class AppointmentDetailsResponse(_Model):
    appointment: AppointmentDetails
    payment: AppointmentPayment | None = Field(default=None, alias="appointment_payment")


class Ack(_Model):
    """Response body we do not use (the result is checked with a fresh GET)."""


# ---------- my visits: GET me/bookings?state=active (real response 2026-11-26) ----------

class BookingItem(_Model):
    appointment_uid: int | str
    status: str
    active: bool
    booked_from: dt.datetime                                   # naive local wall-clock (Europe/Warsaw)
    business: BusinessRef
    total: str | None = None


class BookingsResponse(_Model):
    bookings: list[BookingItem]
