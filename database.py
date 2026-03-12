"""
CricLive v7 — Database Engine
SQLite (via aiosqlite) for Termux compatibility; swap DATABASE_URL for PostgreSQL in production.
"""
import os
from sqlalchemy.ext.asyncio import create_async_engine, AsyncSession, async_sessionmaker
from sqlalchemy.orm import DeclarativeBase

DATABASE_URL = os.getenv("DATABASE_URL", "sqlite+aiosqlite:///./criclive.db")

engine = create_async_engine(DATABASE_URL, echo=False, future=True)

AsyncSessionLocal = async_sessionmaker(
    bind=engine,
    class_=AsyncSession,
    expire_on_commit=False,
)

class Base(DeclarativeBase):
    pass

async def get_db():
    async with AsyncSessionLocal() as session:
        yield session

async def init_db():
    from models import Base  # noqa: F401 – import all models so metadata is populated
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
