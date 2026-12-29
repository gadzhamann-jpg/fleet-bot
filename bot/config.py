"""Settings come from environment variables (set them in Railway → Variables)."""
import os
from zoneinfo import ZoneInfo


def _ids(value: str | None) -> set[int]:
    out = set()
    for part in (value or "").replace(";", ",").split(","):
        part = part.strip()
        if part.lstrip("-").isdigit():
            out.add(int(part))
    return out


BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN", "")

# Railway gives "postgresql://..."; SQLAlchemy async needs "postgresql+asyncpg://..."
_db = os.getenv("DATABASE_URL", "sqlite+aiosqlite:///fleet.db")
if _db.startswith("postgres://"):
    _db = "postgresql://" + _db[len("postgres://"):]
if _db.startswith("postgresql://"):
    _db = "postgresql+asyncpg://" + _db[len("postgresql://"):]
DATABASE_URL = _db

# Telegram ids of people with full access (Andriy, Mykola). Comma-separated.
ADMIN_IDS = _ids(os.getenv("ADMIN_IDS"))

FLEET_NAME = os.getenv("FLEET_NAME", "Автопарк Андрія")
TZ = ZoneInfo(os.getenv("TZ_NAME", "Europe/Kyiv"))
ALERT_HOUR = int(os.getenv("ALERT_HOUR", "10"))           # daily alerts at 10:00 Kyiv
INSURANCE_WARN_DAYS = int(os.getenv("INSURANCE_WARN_DAYS", "14"))
# Web panel. On Railway the domain appears by itself after Settings → Networking → Generate Domain.
_domain = os.getenv("RAILWAY_PUBLIC_DOMAIN", "").strip()
WEB_URL = (os.getenv("WEB_URL") or (f"https://{_domain}" if _domain else "")).rstrip("/")
PORT = int(os.getenv("PORT") or "8080")

# On the 1st of the month send each linked investor last month's report
INVESTOR_MONTHLY_REPORT = os.getenv("INVESTOR_MONTHLY_REPORT", "1") not in ("0", "false", "no")
