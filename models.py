import os
from datetime import datetime, timezone

from sqlalchemy import BigInteger, Boolean, DateTime, ForeignKey, String, Text, create_engine
from sqlalchemy import text as sa_text
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, sessionmaker

url = os.environ["DATABASE_URL"].replace("postgres://", "postgresql://", 1)
engine = create_engine(url, pool_pre_ping=True)
SessionLocal = sessionmaker(engine, expire_on_commit=False)


def now():
    return datetime.now(timezone.utc)


class Base(DeclarativeBase):
    pass


class Checklist(Base):
    __tablename__ = "checklists"
    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(BigInteger, index=True)
    name: Mapped[str] = mapped_column(String(100))
    after_message: Mapped[str | None] = mapped_column(Text, nullable=True)  # sent once a run finishes (trade management)


class Stage(Base):
    __tablename__ = "stages"
    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(BigInteger, index=True)
    checklist_id: Mapped[int] = mapped_column(ForeignKey("checklists.id"))
    name: Mapped[str] = mapped_column(String(100))
    position: Mapped[int]
    hidden: Mapped[bool] = mapped_column(Boolean, default=False, server_default=sa_text("false"))  # retired, never deleted


class Condition(Base):
    __tablename__ = "conditions"
    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(BigInteger, index=True)
    stage_id: Mapped[int] = mapped_column(ForeignKey("stages.id"))
    text: Mapped[str] = mapped_column(Text)
    position: Mapped[int]
    red_flag: Mapped[bool] = mapped_column(Boolean, default=False)  # True: "Present" is the bad answer
    on_fail: Mapped[str] = mapped_column(String(20), default="flag")  # "hard_stop" | "flag"
    image_url: Mapped[str | None] = mapped_column(String(500), nullable=True)
    good_label: Mapped[str | None] = mapped_column(String(30), nullable=True)  # button text, passing answer
    bad_label: Mapped[str | None] = mapped_column(String(30), nullable=True)  # button text, failing answer
    reply_good: Mapped[str | None] = mapped_column(Text, nullable=True)  # message shown after the passing answer
    reply_bad: Mapped[str | None] = mapped_column(Text, nullable=True)  # message shown after the failing answer
    recheck: Mapped[bool] = mapped_column(Boolean, default=False, server_default=sa_text("false"))  # asked again at the end


class RunSession(Base):
    __tablename__ = "sessions"
    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(BigInteger, index=True)
    stage_id: Mapped[int] = mapped_column(ForeignKey("stages.id"))
    status: Mapped[str] = mapped_column(String(20), default="in_progress")  # in_progress|passed|failed|abandoned
    instrument: Mapped[str | None] = mapped_column(String(50), nullable=True)
    started_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)
    ended_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class Answer(Base):
    """Append-only: a changed answer is a NEW row. Latest row per condition wins. passed=None means 'undone with Back'."""
    __tablename__ = "answers"
    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(BigInteger, index=True)
    session_id: Mapped[int] = mapped_column(ForeignKey("sessions.id"), index=True)
    condition_id: Mapped[int] = mapped_column(ForeignKey("conditions.id"))
    passed: Mapped[bool | None] = mapped_column(Boolean, nullable=True)
    answered_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)


class Instrument(Base):
    __tablename__ = "instruments"
    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(BigInteger, index=True)
    name: Mapped[str] = mapped_column(String(50))
    position: Mapped[int]


class Reminder(Base):
    __tablename__ = "reminders"
    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(BigInteger, index=True)
    kind: Mapped[str] = mapped_column(String(20))  # "checklist" (recurring) | "news" (one-off)
    stage_id: Mapped[int | None] = mapped_column(ForeignKey("stages.id"), nullable=True)
    time_of_day: Mapped[str | None] = mapped_column(String(5), nullable=True)  # "06:30", local time
    days: Mapped[str] = mapped_column(String(20), default="0,1,2,3,4")  # Mon=0
    event_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    lead_minutes: Mapped[int] = mapped_column(default=30)
    note: Mapped[str | None] = mapped_column(Text, nullable=True)