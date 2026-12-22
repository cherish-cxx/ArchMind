"""用内存 SQLite 验证仓库选轮 SQL，MySQL 锁与时区另由集成测试验证。"""

from contextlib import asynccontextmanager
from datetime import timedelta

import pytest
from sqlalchemy import DateTime, Integer, MetaData, Text, create_engine
from sqlalchemy.dialects.mysql import MEDIUMTEXT
from sqlalchemy.orm import Session

from app.store.orm import Conversation


class LocalSession:
    """仅供离线测试，将同步 SQLite Session 适配为仓库使用的异步接口。"""

    def __init__(self, session):
        self.session = session

    @asynccontextmanager
    async def begin(self):
        with self.session.begin():
            yield

    def add(self, row):
        self.session.add(row)

    async def execute(self, *args, **kwargs):
        return self.session.execute(*args, **kwargs)

    async def flush(self):
        self.session.flush()

    async def get(self, *args, **kwargs):
        return self.session.get(*args, **kwargs)


class LocalDB:
    @asynccontextmanager
    async def session(self):
        with Session(self.engine, expire_on_commit=False) as s:
            yield LocalSession(s)


@pytest.fixture
def sqlite_db():
    db = LocalDB()
    db.engine = create_engine("sqlite://")
    metadata = MetaData()
    for table in Conversation.metadata.sorted_tables:
        copy = table.to_metadata(metadata)
        for col in copy.columns:
            if isinstance(col.type, MEDIUMTEXT):
                col.type = Text()
            if col.name == "id" and isinstance(col.type, Integer):
                col.type = Integer()
            if isinstance(col.type, DateTime):
                col.type = DateTime()
    metadata.create_all(db.engine)
    try:
        yield db
    finally:
        db.engine.dispose()
