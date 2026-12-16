from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from . import config
from .models import Base, Fleet

engine = create_async_engine(config.DATABASE_URL, pool_pre_ping=True)
Session = async_sessionmaker(engine, expire_on_commit=False, class_=AsyncSession)


async def init_db() -> int:
    """Create tables if missing and make sure the default fleet exists. Returns its id."""
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    async with Session() as s:
        fleet = (await s.execute(select(Fleet).order_by(Fleet.id))).scalars().first()
        if fleet is None:
            fleet = Fleet(name=config.FLEET_NAME)
            s.add(fleet)
            await s.commit()
        return fleet.id
