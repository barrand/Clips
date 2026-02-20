import enum
from datetime import datetime, timezone

from sqlalchemy import (
    Column,
    DateTime,
    Enum,
    Float,
    ForeignKey,
    Integer,
    String,
    Text,
    UniqueConstraint,
    create_engine,
)
from sqlalchemy.orm import DeclarativeBase, Session, relationship, sessionmaker


class Base(DeclarativeBase):
    pass


class ContentStatus(str, enum.Enum):
    IDEA_GENERATED = "idea_generated"
    SCRIPT_DRAFTED = "script_drafted"
    SCRIPT_APPROVED = "script_approved"
    SCRIPT_REJECTED = "script_rejected"
    CLIPS_ASSEMBLED = "clips_assembled"
    PREVIEW_APPROVED = "preview_approved"
    LEGAL_REVIEW_PASSED = "legal_review_passed"
    PUBLISH_SCHEDULED = "publish_scheduled"
    POSTED = "posted"
    FAILED = "failed"


class ApprovalDecision(str, enum.Enum):
    APPROVED = "approved"
    REJECTED = "rejected"
    REVISE = "revise"


class ContentItem(Base):
    """A single piece of content moving through the pipeline."""

    __tablename__ = "content_items"

    id = Column(Integer, primary_key=True, autoincrement=True)
    idempotency_key = Column(String, unique=True, nullable=False)
    status = Column(Enum(ContentStatus), nullable=False, default=ContentStatus.IDEA_GENERATED)

    idea_title = Column(String, nullable=False)
    idea_concept = Column(Text)
    idea_source = Column(String)  # e.g. "internal_prompt", "reddit", "trend"
    idea_provenance = Column(Text)  # source URL or reference

    script_body = Column(Text)
    script_hook = Column(Text)
    script_caption = Column(Text)
    script_hashtags = Column(Text)
    script_shot_list = Column(Text)

    source_episodes = Column(Text)  # JSON list of episode references
    clip_timeline = Column(Text)  # JSON timeline edit decisions
    preview_path = Column(String)
    final_render_path = Column(String)

    platform = Column(String, default="tiktok")
    platform_post_id = Column(String)
    posted_at = Column(DateTime)

    strategy_directives = Column(Text)  # JSON directives that influenced this script
    rejection_reasons = Column(Text)  # accumulated rejection feedback

    created_at = Column(DateTime, default=lambda: datetime.now(timezone.utc))
    updated_at = Column(DateTime, default=lambda: datetime.now(timezone.utc), onupdate=lambda: datetime.now(timezone.utc))

    approvals = relationship("ApprovalEvent", back_populates="content_item", order_by="ApprovalEvent.created_at")
    audit_events = relationship("AuditEvent", back_populates="content_item", order_by="AuditEvent.created_at")


class ApprovalEvent(Base):
    """Records a human approval/rejection decision."""

    __tablename__ = "approval_events"

    id = Column(Integer, primary_key=True, autoincrement=True)
    content_item_id = Column(Integer, ForeignKey("content_items.id"), nullable=False)
    gate = Column(String, nullable=False)  # "gate1_script", "gate2_preview", "gate3_publish"
    decision = Column(Enum(ApprovalDecision), nullable=False)
    reason = Column(Text)
    decided_by = Column(String)  # telegram user id
    created_at = Column(DateTime, default=lambda: datetime.now(timezone.utc))

    content_item = relationship("ContentItem", back_populates="approvals")


class AuditEvent(Base):
    """Immutable log of every state transition and significant action."""

    __tablename__ = "audit_events"

    id = Column(Integer, primary_key=True, autoincrement=True)
    content_item_id = Column(Integer, ForeignKey("content_items.id"), nullable=True)
    event_type = Column(String, nullable=False)
    from_status = Column(String)
    to_status = Column(String)
    details = Column(Text)
    created_at = Column(DateTime, default=lambda: datetime.now(timezone.utc))

    content_item = relationship("ContentItem", back_populates="audit_events")


class DailyRunStats(Base):
    """Tracks daily generation counts for enforcing caps."""

    __tablename__ = "daily_run_stats"

    id = Column(Integer, primary_key=True, autoincrement=True)
    run_date = Column(String, nullable=False)  # YYYY-MM-DD
    scripts_generated = Column(Integer, default=0)
    scripts_approved = Column(Integer, default=0)
    scripts_rejected = Column(Integer, default=0)
    created_at = Column(DateTime, default=lambda: datetime.now(timezone.utc))
    updated_at = Column(DateTime, default=lambda: datetime.now(timezone.utc), onupdate=lambda: datetime.now(timezone.utc))

    __table_args__ = (UniqueConstraint("run_date"),)


class PerformanceMetric(Base):
    """Stores per-post platform metrics for the feedback loop."""

    __tablename__ = "performance_metrics"

    id = Column(Integer, primary_key=True, autoincrement=True)
    content_item_id = Column(Integer, ForeignKey("content_items.id"), nullable=False)
    platform = Column(String, nullable=False)
    views = Column(Integer, default=0)
    likes = Column(Integer, default=0)
    shares = Column(Integer, default=0)
    comments = Column(Integer, default=0)
    avg_watch_time_seconds = Column(Float)
    fetched_at = Column(DateTime, default=lambda: datetime.now(timezone.utc))


class StrategyDirective(Base):
    """Recommendations from PerformanceStrategistAgent for future scripts."""

    __tablename__ = "strategy_directives"

    id = Column(Integer, primary_key=True, autoincrement=True)
    directive_date = Column(String, nullable=False)  # YYYY-MM-DD
    topic = Column(String, nullable=False)
    format_type = Column(String)  # "ranking", "comparison", "best_of", etc.
    action = Column(String, nullable=False)  # "increase", "decrease", "hold", "experiment"
    reasoning = Column(Text)
    created_at = Column(DateTime, default=lambda: datetime.now(timezone.utc))


def init_db(database_url: str) -> sessionmaker[Session]:
    engine = create_engine(database_url)
    Base.metadata.create_all(engine)
    return sessionmaker(bind=engine)
