import calendar
import datetime as dt
import re

# Cyrillic letters that look like Latin ones on Ukrainian plates
_LOOKALIKE = str.maketrans("АВЕІКМНОРСТХ", "ABEIKMHOPCTX")
_LOOKALIKE_LOWER = str.maketrans("авеікмнорстх", "ABEIKMHOPCTX")

MONTHS_UA = ["", "січень", "лютий", "березень", "квітень", "травень", "червень", "липень",
             "серпень", "вересень", "жовтень", "листопад", "грудень"]


def normalize_plate(s: str) -> str:
    """'КА 3830 ЕС' (Cyrillic) and 'ka3830ec' (Latin) both become 'KA 3830 EC'."""
    s = (s or "").strip().translate(_LOOKALIKE).translate(_LOOKALIKE_LOWER).upper()
    s = re.sub(r"\s+", "", s)
    m = re.match(r"^([A-ZА-ЯІЇЄ]{2})(\d{4})([A-ZА-ЯІЇЄ]{2})$", s)
    return f"{m.group(1)} {m.group(2)} {m.group(3)}" if m else s


def plate_key(s: str) -> str:
    return normalize_plate(s).replace(" ", "")


def money(n: int | float | None, currency: str = "UAH") -> str:
    n = int(n or 0)
    s = f"{abs(n):,}".replace(",", " ")
    sign = "-" if n < 0 else ""
    if currency == "USD":
        return f"{sign}${s}"
    return f"{sign}{s} грн"


def money2(uah: int, usd: int) -> str:
    """'12 000 грн + $500', or just one of them."""
    if usd and uah:
        return f"{money(uah)} + {money(usd, 'USD')}"
    if usd:
        return money(usd, "USD")
    return money(uah)


def month_bounds(month: str) -> tuple[dt.date, dt.date]:
    """'2026-12' -> (2026-12-01, 2027-01-01)"""
    y, m = map(int, month.split("-"))
    start = dt.date(y, m, 1)
    end = dt.date(y + (m == 12), m % 12 + 1, 1)
    return start, end


def add_month(d: dt.date, n: int) -> dt.date:
    """31.01 + 1 month = 28.02 (or 29.02)"""
    idx = d.year * 12 + d.month - 1 + n
    y, m = idx // 12, idx % 12 + 1
    return dt.date(y, m, min(d.day, calendar.monthrange(y, m)[1]))


def month_title(month: str) -> str:
    y, m = map(int, month.split("-"))
    return f"{MONTHS_UA[m].capitalize()} {y}"


def shift_month(month: str, delta: int) -> str:
    y, m = map(int, month.split("-"))
    idx = y * 12 + (m - 1) + delta
    return f"{idx // 12}-{idx % 12 + 1:02d}"


def is_usd(text: str) -> bool:
    t = (text or "").lower()
    return "$" in t or "дол" in t or "usd" in t


def parse_amount(text: str) -> int | None:
    t = (text or "").lower().replace(" ", "").replace("грн", "")
    t = t.replace("k", "000").replace("к", "000")
    t = re.sub(r"[^\d]", "", t)
    return int(t) if t else None


def parse_user_date(text: str, today: dt.date) -> dt.date | None:
    t = (text or "").strip().lower()
    if t in ("сьогодні", "today", ""):
        return today
    if t in ("вчора", "yesterday"):
        return today - dt.timedelta(days=1)
    m = re.match(r"^(\d{1,2})[.\-/](\d{1,2})(?:[.\-/](\d{2,4}))?$", t)
    if not m:
        return None
    d, mo = int(m.group(1)), int(m.group(2))
    y = int(m.group(3)) if m.group(3) else today.year
    if y < 100:
        y += 2000
    try:
        return dt.date(y, mo, d)
    except ValueError:
        return None
