"""Database tables.

Designed for several fleets (multi-tenant) from day one: every main table has
fleet_id. Stage 1 uses one fleet (Andriy's), later stages add investor cabinet,
driver bot and web panel on top of the same tables.
"""
from __future__ import annotations

import datetime as dt
from enum import StrEnum

from sqlalchemy import (
    BigInteger, Boolean, Date, DateTime, Float, ForeignKey, Integer, String, Text, func,
)
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, relationship


class Base(DeclarativeBase):
    pass


class RentPeriod(StrEnum):
    WEEK = "week"
    MONTH = "month"


class CarStatus(StrEnum):
    ACTIVE = "active"      # rented to a driver
    IDLE = "idle"          # standing, no driver
    REPAIR = "repair"      # in the garage (STO)
    SOLD = "sold"          # no longer in the fleet


class PayMethod(StrEnum):
    CASH = "cash"
    CARD = "card"
    UNKNOWN = "unknown"    # imported history, method not recorded


class ChargeTo(StrEnum):
    INVESTOR = "investor"  # deducted from investor income (default: ТО, repairs)
    FLEET = "fleet"        # paid by the fleet manager himself
    DRIVER = "driver"      # driver's fault, to be collected from the driver


class Currency(StrEnum):
    UAH = "UAH"
    USD = "USD"


class Remind(StrEnum):
    """When drivers get the rent reminder."""
    DAY = "day"            # on the payment day
    EVE = "eve"            # the day before
    OFF = "off"


class ClaimStatus(StrEnum):
    PENDING = "pending"
    CONFIRMED = "confirmed"
    REJECTED = "rejected"
    CANCELLED = "cancelled"  # withdrawn by the driver, or the confirmed payment was undone


class IssueStatus(StrEnum):
    NEW = "new"
    SEEN = "seen"
    DONE = "done"


class Role(StrEnum):
    OWNER = "owner"        # fleet owner/manager (Andriy)
    MANAGER = "manager"    # helper with full rights
    INVESTOR = "investor"
    DRIVER = "driver"


EXPENSE_CATEGORIES = {
    "to": "ТО / масло",
    "repair": "Ремонт",
    "parts": "Запчастини",
    "tires": "Шини",
    "insurance": "Страховка",
    "fine": "Штраф",
    "wash": "Мийка",
    "other": "Інше",
}


class Fleet(Base):
    __tablename__ = "fleets"
    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(120))
    default_fee_per_car: Mapped[int] = mapped_column(Integer, default=1000)  # UAH / month
    # Used only for estimates (payback, "≈" totals). Money itself is kept in its own currency.
    usd_rate: Mapped[float] = mapped_column(Float, default=45.0, server_default="45")
    # Driver bot settings (changed by the manager in the bot)
    driver_show_debt: Mapped[bool] = mapped_column(Boolean, default=True, server_default="1")
    driver_card: Mapped[str | None] = mapped_column(String(200))  # card number shown to drivers
    driver_remind: Mapped[str] = mapped_column(String(10), default=Remind.DAY, server_default="day")
    created_at: Mapped[dt.datetime] = mapped_column(DateTime, server_default=func.now())


class User(Base):
    """A Telegram account with a role in a fleet."""
    __tablename__ = "users"
    id: Mapped[int] = mapped_column(primary_key=True)
    fleet_id: Mapped[int] = mapped_column(ForeignKey("fleets.id"))
    tg_id: Mapped[int] = mapped_column(BigInteger, index=True)
    name: Mapped[str | None] = mapped_column(String(120))
    role: Mapped[str] = mapped_column(String(20))
    investor_id: Mapped[int | None] = mapped_column(ForeignKey("investors.id"))
    driver_id: Mapped[int | None] = mapped_column(ForeignKey("drivers.id"))
    active: Mapped[bool] = mapped_column(Boolean, default=True)


class Investor(Base):
    __tablename__ = "investors"
    id: Mapped[int] = mapped_column(primary_key=True)
    fleet_id: Mapped[int] = mapped_column(ForeignKey("fleets.id"), index=True)
    name: Mapped[str] = mapped_column(String(120))
    phone: Mapped[str | None] = mapped_column(String(32))
    is_own: Mapped[bool] = mapped_column(Boolean, default=False)  # the manager's own cars
    fee_per_car: Mapped[int | None] = mapped_column(Integer)      # None -> fleet default
    invite_code: Mapped[str | None] = mapped_column(String(32), index=True)  # one-time Telegram invite
    notes: Mapped[str | None] = mapped_column(Text)
    cars: Mapped[list[Car]] = relationship(back_populates="investor")


class Driver(Base):
    __tablename__ = "drivers"
    id: Mapped[int] = mapped_column(primary_key=True)
    fleet_id: Mapped[int] = mapped_column(ForeignKey("fleets.id"), index=True)
    name: Mapped[str] = mapped_column(String(120))
    phone: Mapped[str | None] = mapped_column(String(32))
    invite_code: Mapped[str | None] = mapped_column(String(32))  # one-time Telegram invite
    active: Mapped[bool] = mapped_column(Boolean, default=True)
    notes: Mapped[str | None] = mapped_column(Text)


class Car(Base):
    __tablename__ = "cars"
    id: Mapped[int] = mapped_column(primary_key=True)
    fleet_id: Mapped[int] = mapped_column(ForeignKey("fleets.id"), index=True)
    investor_id: Mapped[int | None] = mapped_column(ForeignKey("investors.id"))
    plate: Mapped[str] = mapped_column(String(20), index=True)
    model: Mapped[str] = mapped_column(String(80))
    year: Mapped[int | None] = mapped_column(Integer)
    vin: Mapped[str | None] = mapped_column(String(32))
    keys_note: Mapped[str | None] = mapped_column(String(60))
    purchase_usd: Mapped[int | None] = mapped_column(Integer)
    purchase_uah: Mapped[int | None] = mapped_column(Integer)
    insurance_until: Mapped[dt.date | None] = mapped_column(Date)
    tracker_phone: Mapped[str | None] = mapped_column(String(32))
    status: Mapped[str] = mapped_column(String(20), default=CarStatus.IDLE)
    notes: Mapped[str | None] = mapped_column(Text)
    investor: Mapped[Investor | None] = relationship(back_populates="cars")
    rentals: Mapped[list[Rental]] = relationship(back_populates="car", order_by="Rental.start_date")


class Rental(Base):
    """Which driver has which car, from when, for how much."""
    __tablename__ = "rentals"
    id: Mapped[int] = mapped_column(primary_key=True)
    fleet_id: Mapped[int] = mapped_column(ForeignKey("fleets.id"), index=True)
    car_id: Mapped[int] = mapped_column(ForeignKey("cars.id"), index=True)
    driver_id: Mapped[int] = mapped_column(ForeignKey("drivers.id"), index=True)
    start_date: Mapped[dt.date] = mapped_column(Date)
    end_date: Mapped[dt.date | None] = mapped_column(Date)  # None = still renting
    rent_amount: Mapped[int] = mapped_column(Integer)       # UAH per period
    period: Mapped[str] = mapped_column(String(10), default=RentPeriod.WEEK)
    currency: Mapped[str] = mapped_column(String(3), default=Currency.UAH, server_default="UAH")
    deposit: Mapped[int | None] = mapped_column(Integer)    # "Залог", UAH
    car: Mapped[Car] = relationship(back_populates="rentals")
    driver: Mapped[Driver] = relationship()


class Payment(Base):
    """Money received from a driver for rent."""
    __tablename__ = "payments"
    id: Mapped[int] = mapped_column(primary_key=True)
    fleet_id: Mapped[int] = mapped_column(ForeignKey("fleets.id"), index=True)
    car_id: Mapped[int] = mapped_column(ForeignKey("cars.id"), index=True)
    driver_id: Mapped[int | None] = mapped_column(ForeignKey("drivers.id"))
    date: Mapped[dt.date] = mapped_column(Date, index=True)
    amount: Mapped[int] = mapped_column(Integer)
    currency: Mapped[str] = mapped_column(String(3), default=Currency.UAH, server_default="UAH")
    method: Mapped[str] = mapped_column(String(10), default=PayMethod.CASH)
    note: Mapped[str | None] = mapped_column(Text)
    source: Mapped[str] = mapped_column(String(20), default="bot")  # bot / import
    created_by: Mapped[int | None] = mapped_column(BigInteger)       # tg id
    created_at: Mapped[dt.datetime] = mapped_column(DateTime, server_default=func.now())
    car: Mapped[Car] = relationship()
    driver: Mapped[Driver | None] = relationship()


class Expense(Base):
    """Repair, service, parts etc. for a car."""
    __tablename__ = "expenses"
    id: Mapped[int] = mapped_column(primary_key=True)
    fleet_id: Mapped[int] = mapped_column(ForeignKey("fleets.id"), index=True)
    car_id: Mapped[int] = mapped_column(ForeignKey("cars.id"), index=True)
    date: Mapped[dt.date] = mapped_column(Date, index=True)
    amount: Mapped[int] = mapped_column(Integer)
    category: Mapped[str] = mapped_column(String(20), default="other")
    description: Mapped[str | None] = mapped_column(Text)
    charge_to: Mapped[str] = mapped_column(String(10), default=ChargeTo.INVESTOR)
    photo_file_id: Mapped[str | None] = mapped_column(String(255))  # Telegram file id of receipt
    created_by: Mapped[int | None] = mapped_column(BigInteger)
    created_at: Mapped[dt.datetime] = mapped_column(DateTime, server_default=func.now())
    car: Mapped[Car] = relationship()


class Payout(Base):
    """Money paid out to an investor for a month."""
    __tablename__ = "payouts"
    id: Mapped[int] = mapped_column(primary_key=True)
    fleet_id: Mapped[int] = mapped_column(ForeignKey("fleets.id"), index=True)
    investor_id: Mapped[int] = mapped_column(ForeignKey("investors.id"), index=True)
    month: Mapped[str] = mapped_column(String(7))  # "2026-12"
    income: Mapped[int] = mapped_column(Integer)
    expenses: Mapped[int] = mapped_column(Integer)
    fee: Mapped[int] = mapped_column(Integer)
    amount: Mapped[int] = mapped_column(Integer)  # actually paid
    currency: Mapped[str] = mapped_column(String(3), default=Currency.UAH, server_default="UAH")
    paid_at: Mapped[dt.date] = mapped_column(Date)
    note: Mapped[str | None] = mapped_column(Text)
    created_by: Mapped[int | None] = mapped_column(BigInteger)
    investor: Mapped[Investor] = relationship()


class PaymentClaim(Base):
    """'I have paid' from a driver. Becomes a Payment only after the manager confirms it."""
    __tablename__ = "payment_claims"
    id: Mapped[int] = mapped_column(primary_key=True)
    fleet_id: Mapped[int] = mapped_column(ForeignKey("fleets.id"), index=True)
    car_id: Mapped[int] = mapped_column(ForeignKey("cars.id"), index=True)
    driver_id: Mapped[int] = mapped_column(ForeignKey("drivers.id"), index=True)
    tg_id: Mapped[int] = mapped_column(BigInteger)          # who to notify about the decision
    date: Mapped[dt.date] = mapped_column(Date)
    amount: Mapped[int] = mapped_column(Integer)
    currency: Mapped[str] = mapped_column(String(3), default=Currency.UAH)
    method: Mapped[str] = mapped_column(String(10), default=PayMethod.CASH)
    receipt: Mapped[str | None] = mapped_column(String(255))  # "p:<file id>" photo / "d:<file id>" document
    status: Mapped[str] = mapped_column(String(10), default=ClaimStatus.PENDING, index=True)
    payment_id: Mapped[int | None] = mapped_column(Integer)   # no FK: a payment can be undone
    decided_by: Mapped[int | None] = mapped_column(BigInteger)
    created_at: Mapped[dt.datetime] = mapped_column(DateTime, server_default=func.now())
    car: Mapped[Car] = relationship()
    driver: Mapped[Driver] = relationship()


class CarIssue(Base):
    """A problem with the car reported by its driver."""
    __tablename__ = "car_issues"
    id: Mapped[int] = mapped_column(primary_key=True)
    fleet_id: Mapped[int] = mapped_column(ForeignKey("fleets.id"), index=True)
    car_id: Mapped[int] = mapped_column(ForeignKey("cars.id"), index=True)
    driver_id: Mapped[int] = mapped_column(ForeignKey("drivers.id"), index=True)
    tg_id: Mapped[int] = mapped_column(BigInteger)
    date: Mapped[dt.date] = mapped_column(Date)
    text: Mapped[str] = mapped_column(Text)
    photos: Mapped[str | None] = mapped_column(Text)          # same format as receipt, one per line
    status: Mapped[str] = mapped_column(String(10), default=IssueStatus.NEW, index=True)
    created_at: Mapped[dt.datetime] = mapped_column(DateTime, server_default=func.now())
    car: Mapped[Car] = relationship()
    driver: Mapped[Driver] = relationship()


class WebLogin(Base):
    """One-time login to the web panel, issued by the bot. Only hashes are stored."""
    __tablename__ = "web_logins"
    id: Mapped[int] = mapped_column(primary_key=True)
    fleet_id: Mapped[int] = mapped_column(ForeignKey("fleets.id"))
    tg_id: Mapped[int] = mapped_column(BigInteger, index=True)
    name: Mapped[str | None] = mapped_column(String(120))
    token_hash: Mapped[str] = mapped_column(String(64), index=True)  # link
    code_hash: Mapped[str] = mapped_column(String(64), index=True)   # 8 digits typed on another device
    expires_at: Mapped[dt.datetime] = mapped_column(DateTime)        # UTC


class WebSession(Base):
    """A browser signed in to the web panel."""
    __tablename__ = "web_sessions"
    id: Mapped[int] = mapped_column(primary_key=True)
    fleet_id: Mapped[int] = mapped_column(ForeignKey("fleets.id"))
    tg_id: Mapped[int] = mapped_column(BigInteger, index=True)
    name: Mapped[str | None] = mapped_column(String(120))
    token_hash: Mapped[str] = mapped_column(String(64), index=True)
    csrf: Mapped[str] = mapped_column(String(64))
    expires_at: Mapped[dt.datetime] = mapped_column(DateTime)        # UTC


class Meta(Base):
    """Key-value flags, e.g. which one-time data fixes already ran."""
    __tablename__ = "meta"
    key: Mapped[str] = mapped_column(String(80), primary_key=True)
    value: Mapped[str | None] = mapped_column(Text)
