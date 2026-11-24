import os
from datetime import datetime, timezone
from pathlib import Path
from sqlalchemy import create_engine, String, Text, Integer, DateTime, ForeignKey, URL, Double, select, update, func, text, inspect
from sqlalchemy.engine import make_url
from sqlalchemy.dialects.mysql import LONGTEXT
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, sessionmaker

Path("data").mkdir(exist_ok=True)
url = os.getenv("AGENT_DATABASE_URL")
if not url and os.getenv("AGENT_DB_HOST"):
    url = URL.create("mysql+pymysql", username=os.getenv("AGENT_DB_USER", "wms"), password=os.getenv("AGENT_DB_PASSWORD", ""),
                     host=os.environ["AGENT_DB_HOST"], port=int(os.getenv("AGENT_DB_PORT", "3306")), database=os.getenv("AGENT_DB_NAME", "wms"), query={"charset":"utf8mb4"})
url = url or "sqlite:///./data/agent.db"
is_sqlite = make_url(url).get_backend_name() == "sqlite"
engine = create_engine(url, connect_args={"check_same_thread": False} if is_sqlite else {"connect_timeout":10,"read_timeout":60,"write_timeout":30}, pool_pre_ping=True)
Session = sessionmaker(engine, expire_on_commit=False)


class Base(DeclarativeBase):
    pass


def now():
    return datetime.now(timezone.utc)


class Conversation(Base):
    __tablename__ = "ai_conversation"
    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    user_id: Mapped[int] = mapped_column(Integer, index=True)
    title: Mapped[str] = mapped_column(String(120))
    created_at: Mapped[datetime] = mapped_column(DateTime, default=now)


class Message(Base):
    __tablename__ = "ai_message"
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    conversation_id: Mapped[str] = mapped_column(ForeignKey("ai_conversation.id"), index=True)
    role: Mapped[str] = mapped_column(String(20))
    content: Mapped[str] = mapped_column(Text().with_variant(LONGTEXT(), "mysql"))
    created_at: Mapped[datetime] = mapped_column(DateTime, default=now)


class Event(Base):
    __tablename__ = "ai_event"
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    conversation_id: Mapped[str] = mapped_column(ForeignKey("ai_conversation.id"), index=True)
    request_id: Mapped[str] = mapped_column(String(36), index=True)
    payload: Mapped[str] = mapped_column(Text().with_variant(LONGTEXT(), "mysql"))
    created_at: Mapped[datetime] = mapped_column(DateTime, default=now)


class Lease(Base):
    __tablename__ = "ai_lease"
    conversation_id: Mapped[str] = mapped_column(String(36), primary_key=True)
    owner: Mapped[str] = mapped_column(String(36), default="")
    expires_at: Mapped[float] = mapped_column(Double, default=0)


class Request(Base):
    __tablename__ = "ai_request"
    conversation_id: Mapped[str] = mapped_column(String(36), primary_key=True)
    request_key: Mapped[str] = mapped_column(String(80), primary_key=True)
    content_hash: Mapped[str] = mapped_column(String(64))
    status: Mapped[str] = mapped_column(String(20), default="running")
    answer: Mapped[str] = mapped_column(Text().with_variant(LONGTEXT(), "mysql"), default="")


class Proposal(Base):
    __tablename__ = "ai_proposal"
    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    conversation_id: Mapped[str] = mapped_column(String(36), index=True)
    payload: Mapped[str] = mapped_column(Text().with_variant(LONGTEXT(), "mysql"))
    document_id: Mapped[int | None] = mapped_column(Integer, nullable=True)


def database_time(db):
    # Use the database clock so workers with different system clocks agree.
    return db.scalar(text("SELECT (julianday('now') - 2440587.5)*86400.0" if is_sqlite else "SELECT UNIX_TIMESTAMP(CURRENT_TIMESTAMP(6))"))


def acquire_lease(cid, owner, ttl=60):
    with Session() as db:
        if is_sqlite:
            from sqlalchemy.dialects.sqlite import insert
            statement=insert(Lease).values(conversation_id=cid,owner="",expires_at=0).on_conflict_do_nothing()
        else:
            from sqlalchemy.dialects.mysql import insert
            statement=insert(Lease).values(conversation_id=cid,owner="",expires_at=0).on_duplicate_key_update(conversation_id=cid)
        db.execute(statement)
        current=float(database_time(db))
        acquired=db.execute(update(Lease).where(Lease.conversation_id==cid,Lease.expires_at<=current).values(owner=owner,expires_at=current+ttl)).rowcount==1
        db.commit();return acquired


def renew_lease(cid,owner,ttl=60):
    with Session() as db:
        current=float(database_time(db))
        ok=db.execute(update(Lease).where(Lease.conversation_id==cid,Lease.owner==owner,Lease.expires_at>current).values(expires_at=current+ttl)).rowcount==1
        db.commit();return ok


def release_lease(cid,owner):
    with Session() as db:
        db.execute(update(Lease).where(Lease.conversation_id==cid,Lease.owner==owner).values(expires_at=0,owner=""));db.commit()


def initialize():
    if is_sqlite:
        Base.metadata.create_all(engine);return
    with engine.begin() as connection:
        if connection.scalar(text("SELECT GET_LOCK('wms-agent-schema',30)"))!=1:raise RuntimeError('Agent schema migration lock unavailable')
        try:
            Base.metadata.create_all(connection)
            for table,column in [('ai_message','content'),('ai_event','payload')]:
                definition=next(c for c in inspect(connection).get_columns(table) if c['name']==column)
                if definition['type'].__class__.__name__!='LONGTEXT':connection.execute(text(f'ALTER TABLE {table} MODIFY {column} LONGTEXT NOT NULL'))
        finally:connection.execute(text("SELECT RELEASE_LOCK('wms-agent-schema')"))
