"""Message formatting (HTML)."""
import datetime as dt
from html import escape as e

from .models import EXPENSE_CATEGORIES, Car, CarStatus, ChargeTo, PayMethod, RentPeriod
from .services import CarStats, DebtRow, Statement, current_rental
from .util import money, money2, month_title

STATUS = {
    CarStatus.ACTIVE: "🟢 в оренді",
    CarStatus.IDLE: "⚪️ простій",
    CarStatus.REPAIR: "🔧 на СТО",
    CarStatus.SOLD: "⚫️ продано",
}
METHOD = {PayMethod.CASH: "💵", PayMethod.CARD: "💳", PayMethod.UNKNOWN: "▫️"}
CHARGE = {ChargeTo.INVESTOR: "інвестор", ChargeTo.FLEET: "автопарк", ChargeTo.DRIVER: "водій"}
PERIOD = {RentPeriod.WEEK: "тиж", RentPeriod.MONTH: "міс"}

HELP = (
    "<b>Як користуватися</b>\n\n"
    "💰 <b>Оплата</b> — водій приніс гроші за оренду.\n"
    "   Швидко: напишіть <code>4600 6000</code> (цифри номера і сума), у доларах: <code>3830 500$</code>.\n"
    "🔧 <b>Витрата</b> — ремонт, ТО, запчастини. Можна просто надіслати фото чека з підписом "
    "<code>4600 2500 масло</code>.\n"
    "🔴 <b>Боржники</b> — хто ще не заплатив.\n"
    "🚗 <b>Авто</b> — картка авто: водій, оренда, страховка, доходи й витрати.\n"
    "   Або просто напишіть номер: <code>4600</code>.\n"
    "📊 <b>Інвестори</b> — скільки виплатити кожному за місяць, відмітка виплати.\n\n"
    "Щодня о 10:00 бот нагадує про страховки, що закінчуються, і про прострочені оплати.\n"
    "Скасувати будь-яку дію: /cancel"
)


def fmt_date(d: dt.date | None) -> str:
    return d.strftime("%d.%m.%Y") if d else "—"


def car_card(car: Car, st: CarStats, month: str, today: dt.date, usd_rate: float = 45.0) -> str:
    r = current_rental(car)
    lines = [f"🚗 <b>{e(car.plate)}</b> · {e(car.model)}{f' · {car.year}' if car.year else ''}",
             f"Статус: {STATUS.get(car.status, car.status)}"]
    if car.investor:
        lines.append(f"Власник: {e(car.investor.name)}{' (свої)' if car.investor.is_own else ''}")
    if r:
        phone = f" · {e(r.driver.phone)}" if r.driver.phone else ""
        lines.append(f"Водій: {e(r.driver.name)}{phone}")
        lines.append(f"Оренда: {money(r.rent_amount, r.currency)}/{PERIOD.get(r.period, r.period)}"
                     + (f" · застава {money(r.deposit)}" if r.deposit else ""))
    if car.insurance_until:
        left = (car.insurance_until - today).days
        warn = " ❗️" if left <= 14 else ""
        lines.append(f"Страховка до: {fmt_date(car.insurance_until)} ({left} дн){warn}")
    else:
        lines.append("Страховка: не вказана ❗️")
    lines.append(f"Остання оплата: {fmt_date(st.last_paid)}")
    lines.append("")
    lines.append(f"<b>{month_title(month)}</b>: дохід {money2(st.income_month, st.usd_month)}, "
                 f"витрати {money(st.expense_month)}")
    lines.append(f"<b>За весь час</b>: дохід {money2(st.income_total, st.usd_total)}, "
                 f"витрати {money(st.expense_total)}")
    if car.purchase_uah:
        net = st.income_total + round(st.usd_total * usd_rate) - st.expense_total
        pct = round(net / car.purchase_uah * 100)
        lines.append(f"Окупність: {pct}% від {money(car.purchase_uah)}"
                     + (f" (${car.purchase_usd:,})".replace(",", " ") if car.purchase_usd else ""))
    if st.last_payments:
        lines.append("\nОстанні оплати:")
        for p in st.last_payments:
            lines.append(f"  {METHOD.get(p.method, '')} {fmt_date(p.date)} — {money(p.amount, p.currency)}")
    if st.last_expenses:
        lines.append("Останні витрати:")
        for x in st.last_expenses:
            cat = EXPENSE_CATEGORIES.get(x.category, x.category)
            photo = " 📎" if x.photo_file_id else ""
            lines.append(f"  {fmt_date(x.date)} — {money(x.amount)} · {e(cat)}"
                         f"{': ' + e(x.description) if x.description else ''}{photo}")
    if car.vin or car.tracker_phone or car.keys_note:
        lines.append("")
        if car.vin:
            lines.append(f"VIN: <code>{e(car.vin)}</code>")
        if car.tracker_phone:
            lines.append(f"Трекер: {e(car.tracker_phone)}")
        if car.keys_note:
            lines.append(f"Ключі: {e(car.keys_note)}")
    return "\n".join(lines)


def debtors_text(rows: list[DebtRow], today: dt.date) -> str:
    if not rows:
        return "✅ Боржників немає. Усі заплатили."
    red = [r for r in rows if r.level == "red"]
    yellow = [r for r in rows if r.level == "yellow"]
    out = [f"<b>Оплати на {fmt_date(today)}</b>"]
    if red:
        out.append(f"\n🔴 <b>Прострочено ({len(red)})</b>")
        for r in red:
            out.append(_debt_line(r))
    if yellow:
        out.append(f"\n🟡 <b>Час платити (тиждень минув) ({len(yellow)})</b>")
        for r in yellow:
            out.append(_debt_line(r))
    return "\n".join(out)


def _debt_line(r: DebtRow) -> str:
    phone = f" · {e(r.rental.driver.phone)}" if r.rental.driver.phone else ""
    since = f"остання {fmt_date(r.last_paid)} ({r.days} дн тому)" if r.last_paid else "оплат ще не було"
    return (f"• <b>{e(r.car.plate)}</b> {e(r.car.model)} — {e(r.rental.driver.name)}{phone}\n"
            f"   {money(r.rental.rent_amount, r.rental.currency)}/{PERIOD.get(r.rental.period, '')}, {since}")


def statement_text(st: Statement) -> str:
    inv = st.investor
    out = [f"📊 <b>{e(inv.name)}</b> · {month_title(st.month)}"]
    if inv.is_own:
        out.append("<i>Власні авто — без комісії</i>")
    if not st.lines:
        out.append("\nАвто немає.")
        return "\n".join(out)
    for ln in st.lines:
        out.append(f"\n🚗 <b>{e(ln.car.plate)}</b> {e(ln.car.model)}")
        out.append(f"   дохід {money2(ln.income, ln.income_usd)}")
        if ln.expenses:
            out.append(f"   − ремонт/ТО {money(ln.expenses)}")
        if ln.fee:
            out.append(f"   − управління {money(ln.fee)}")
        out.append(f"   = <b>{money2(ln.net, ln.net_usd)}</b>")
    out.append("\n━━━━━━━━━━")
    out.append(f"Дохід: {money2(st.income, st.income_usd)}")
    out.append(f"Ремонт/ТО: −{money(st.expenses)}")
    if st.fee:
        out.append(f"Управління: −{money(st.fee)}")
    out.append(f"<b>До виплати: {money2(st.payable, st.payable_usd)}</b>")
    if st.paid or st.paid_usd:
        out.append(f"Вже виплачено: {money2(st.paid, st.paid_usd)}")
        out.append(f"<b>Залишок: {money2(st.remaining, st.remaining_usd)}</b>")
    if st.payable_usd:
        out.append("<i>Долари виплачуються доларами; ремонт і комісія — з гривневої частини.</i>")
    return "\n".join(out)
