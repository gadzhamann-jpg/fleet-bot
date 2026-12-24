from aiogram import F
from aiogram.types import (
    InlineKeyboardButton as B, InlineKeyboardMarkup, KeyboardButton, ReplyKeyboardMarkup,
)

from .models import EXPENSE_CATEGORIES, Car
from .services import car_label

BTN_PAY = "💰 Оплата"
BTN_EXP = "🔧 Витрата"
BTN_DEBT = "🔴 Боржники"
BTN_CARS = "🚗 Авто"
BTN_INV = "📊 Інвестори"
BTN_MORE = "⚙️ Ще"

MAIN_MENU = ReplyKeyboardMarkup(
    keyboard=[
        [KeyboardButton(text=BTN_PAY), KeyboardButton(text=BTN_EXP)],
        [KeyboardButton(text=BTN_DEBT), KeyboardButton(text=BTN_CARS)],
        [KeyboardButton(text=BTN_INV), KeyboardButton(text=BTN_MORE)],
    ],
    resize_keyboard=True,
    is_persistent=True,
)

# Menu buttons and commands must not be taken for an answer in a dialog.
NOT_MENU = ~F.text.in_({BTN_PAY, BTN_EXP, BTN_DEBT, BTN_CARS, BTN_INV, BTN_MORE}) & ~F.text.startswith("/")


def ikb(rows: list[list[tuple[str, str]]]) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[[B(text=t, callback_data=d) for t, d in row] for row in rows])


CANCEL_ROW = [("✖️ Скасувати", "cancel")]


def car_picker(cars: list[Car], prefix: str, per_row: int = 1) -> InlineKeyboardMarkup:
    rows, row = [], []
    for c in cars:
        row.append((car_label(c), f"{prefix}:{c.id}"))
        if len(row) == per_row:
            rows.append(row)
            row = []
    if row:
        rows.append(row)
    rows.append(CANCEL_ROW)
    return ikb(rows)


def amount_kb(suggest: list[int], currency: str = "UAH",
              extra: tuple[str, str] | None = None) -> InlineKeyboardMarkup:
    seen, row = set(), []
    for a in suggest:
        if a and a not in seen:
            seen.add(a)
            label = f"{a:,}".replace(",", " ")
            row.append((f"${label}" if currency == "USD" else label, f"amt:{a}"))
    rows = [row[:3]] if row else []
    rows.append([("✍️ Інша сума", "amt_other")])
    if extra:
        rows.append([extra])
    rows.append(CANCEL_ROW)
    return ikb(rows)


METHOD_KB = ikb([[("💵 Готівка", "m:cash"), ("💳 Картка", "m:card")], CANCEL_ROW])
DATE_KB = ikb([[("Сьогодні", "d:0"), ("Вчора", "d:1"), ("Позавчора", "d:2")], CANCEL_ROW])

CATEGORY_KB = ikb(
    [[(v, f"cat:{k}") for k, v in list(EXPENSE_CATEGORIES.items())[i:i + 2]]
     for i in range(0, len(EXPENSE_CATEGORIES), 2)] + [CANCEL_ROW]
)

CHARGE_KB = ikb([
    [("👔 Інвестор (з його доходу)", "ch:investor")],
    [("🏢 Автопарк (мої витрати)", "ch:fleet")],
    [("🧑‍✈️ Водій (винен водій)", "ch:driver")],
    CANCEL_ROW,
])

SKIP_KB = ikb([[("Пропустити ➡️", "skip")], CANCEL_ROW])
