from aiogram import Bot, F, Router
from aiogram.filters import Command
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import CallbackQuery, Message

from ..db import Session
from ..importer import import_sheet, read_rows
from ..keyboards import CANCEL_ROW, ikb
from ..models import Role, User

router = Router(name="admin")


class ImportFlow(StatesGroup):
    file = State()


@router.message(Command("import"))
async def import_cmd(m: Message, state: FSMContext):
    await state.set_state(ImportFlow.file)
    await m.answer(
        "📥 Надішліть файл таблиці.\n\n"
        "У Google Таблиці: Файл → Завантажити → Microsoft Excel (.xlsx) "
        "або CSV (поточний аркуш «Авто»).\n\n"
        "⚠️ Якщо в базі вже є дані, імпорт <b>замінить</b> їх (авто, водіїв, оплати, витрати).",
        reply_markup=ikb([CANCEL_ROW]))


@router.message(ImportFlow.file, F.document)
async def import_file(m: Message, state: FSMContext, bot: Bot):
    name = m.document.file_name or "file.csv"
    if not name.lower().endswith((".csv", ".xlsx", ".xlsm")):
        return await m.answer("Потрібен файл .xlsx або .csv")
    f = await bot.download(m.document)
    await state.update_data(data=f.read().hex(), name=name)
    await m.answer("Файл отримав. Замінити поточні дані в базі даними з файлу?",
                   reply_markup=ikb([[("✅ Так, імпортувати", "imp_go")], CANCEL_ROW]))


@router.callback_query(ImportFlow.file, F.data == "imp_go")
async def import_go(c: CallbackQuery, state: FSMContext, fleet_id: int):
    await c.answer()
    d = await state.get_data()
    await state.clear()
    if "data" not in d:
        return await c.message.edit_text("Спершу надішліть файл.")
    await c.message.edit_text("⏳ Імпортую…")
    try:
        rows = read_rows(bytes.fromhex(d["data"]), d["name"])
        async with Session() as s:
            report = await import_sheet(s, fleet_id, rows, replace=True)
        await c.message.edit_text(report.text())
    except Exception as ex:  # show the problem to the user instead of silence
        await c.message.edit_text(f"❌ Не вдалося імпортувати: {ex}")


class AddUser(StatesGroup):
    tg_id = State()


@router.message(Command("adduser"))
async def adduser(m: Message, state: FSMContext):
    await state.set_state(AddUser.tg_id)
    await m.answer("Хай помічник напише боту /myid і перешле вам номер.\n"
                   "Надішліть цей номер (і через пробіл ім'я), напр. <code>123456789 Олег</code>",
                   reply_markup=ikb([CANCEL_ROW]))


@router.message(AddUser.tg_id, F.text)
async def adduser_id(m: Message, state: FSMContext, fleet_id: int):
    parts = m.text.split(maxsplit=1)
    if not parts or not parts[0].isdigit():
        return await m.answer("Перше має бути число — Telegram ID")
    await state.clear()
    async with Session() as s:
        s.add(User(fleet_id=fleet_id, tg_id=int(parts[0]), name=parts[1] if len(parts) > 1 else None,
                   role=Role.MANAGER))
        await s.commit()
    await m.answer("✅ Доступ надано. Хай натисне /start у боті.")


@router.message(Command("rate"))
async def rate(m: Message, fleet_id: int):
    """/rate 41.5 — dollar rate used for payback estimates only."""
    from ..models import Fleet
    parts = (m.text or "").split()
    async with Session() as s:
        fleet = await s.get(Fleet, fleet_id)
        if len(parts) > 1:
            try:
                fleet.usd_rate = float(parts[1].replace(",", "."))
            except ValueError:
                return await m.answer("Приклад: /rate 41.5")
            await s.commit()
            return await m.answer(f"✅ Курс долара: {fleet.usd_rate}")
        await m.answer(f"Курс долара для розрахунку окупності: {fleet.usd_rate}\n"
                       "Змінити: /rate 41.5")
