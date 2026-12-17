import logging

from sqlalchemy import inspect, select, text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from . import config
from .models import Base, Fleet

log = logging.getLogger(__name__)

engine = create_async_engine(config.DATABASE_URL, pool_pre_ping=True)
Session = async_sessionmaker(engine, expire_on_commit=False, class_=AsyncSession)


def _add_missing_columns(conn) -> list[str]:
    """Tiny migration: new columns added to models.py appear in an existing database
    (e.g. the one already running on Railway) without losing data.
    New columns must have a server_default or be nullable."""
    insp = inspect(conn)
    added = []
    for table in Base.metadata.sorted_tables:
        if not insp.has_table(table.name):
            continue
        have = {c["name"] for c in insp.get_columns(table.name)}
        for col in table.columns:
            if col.name in have:
                continue
            ddl = f'ALTER TABLE {table.name} ADD COLUMN {col.name} {col.type.compile(conn.dialect)}'
            if col.server_default is not None:
                ddl += f" DEFAULT '{col.server_default.arg}'"
            conn.execute(text(ddl))
            added.append(f"{table.name}.{col.name}")
    return added


async def init_db() -> int:
    """Create tables if missing, add new columns, make sure the default fleet exists.
    Returns the fleet id."""
    async with engine.begin() as conn:
        added = await conn.run_sync(_add_missing_columns)
        await conn.run_sync(Base.metadata.create_all)
    if added:
        log.info("Added columns: %s", ", ".join(added))
    async with Session() as s:
        fleet = (await s.execute(select(Fleet).order_by(Fleet.id))).scalars().first()
        if fleet is None:
            fleet = Fleet(name=config.FLEET_NAME)
            s.add(fleet)
            await s.commit()
        return fleet.id
