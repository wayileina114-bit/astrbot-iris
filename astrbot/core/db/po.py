import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import TypedDict

from deprecated import deprecated
from sqlalchemy import DateTime, Index, desc
from sqlmodel import JSON, Field, SQLModel, Text, UniqueConstraint


class TimestampMixin(SQLModel):
    # Preserve legacy storage instead of SQLModel's inferred UTCDateTime type.
    created_at: datetime = Field(
        default_factory=lambda: datetime.now(timezone.utc),
        sa_type=DateTime(timezone=False),
    )
    updated_at: datetime = Field(
        default_factory=lambda: datetime.now(timezone.utc),
        sa_type=DateTime(timezone=False),
        sa_column_kwargs={"onupdate": lambda: datetime.now(timezone.utc)},
    )


class PlatformStat(SQLModel, table=True):
    """This class represents the statistics of bot usage across different platforms.

    Note: In astrbot v4, we moved `platform` table to here.
    """

    __tablename__: str = "platform_stats"

    id: int = Field(primary_key=True, sa_column_kwargs={"autoincrement": True})
    timestamp: datetime = Field(nullable=False, sa_type=DateTime(timezone=False))
    platform_id: str = Field(nullable=False)
    platform_type: str = Field(nullable=False)  # such as "aiocqhttp", "slack", etc.
    count: int = Field(default=0, nullable=False)

    __table_args__ = (
        UniqueConstraint(
            "timestamp",
            "platform_id",
            "platform_type",
            name="uix_platform_stats",
        ),
    )


class ProviderStat(TimestampMixin, SQLModel, table=True):
    """Per-response provider stats for internal agent runs."""

    __tablename__: str = "provider_stats"

    id: int | None = Field(
        default=None,
        primary_key=True,
        sa_column_kwargs={"autoincrement": True},
    )
    agent_type: str = Field(default="internal", nullable=False, index=True)
    status: str = Field(default="completed", nullable=False, index=True)
    umo: str = Field(nullable=False, index=True)
    conversation_id: str | None = Field(default=None, index=True)
    provider_id: str = Field(nullable=False, index=True)
    provider_model: str | None = Field(default=None, index=True)
    token_input_other: int = Field(default=0, nullable=False)
    token_input_cached: int = Field(default=0, nullable=False)
    token_output: int = Field(default=0, nullable=False)
    start_time: float = Field(default=0.0, nullable=False)
    end_time: float = Field(default=0.0, nullable=False)
    time_to_first_token: float = Field(default=0.0, nullable=False)

    __table_args__ = (
        Index(
            "ix_provider_stats_agent_type_created_at",
            "agent_type",
            "created_at",
        ),
    )


class ConversationV2(TimestampMixin, SQLModel, table=True):
    __tablename__: str = "conversations"

    inner_conversation_id: int | None = Field(
        default=None,
        primary_key=True,
        sa_column_kwargs={"autoincrement": True},
    )
    conversation_id: str = Field(
        max_length=36,
        nullable=False,
        unique=True,
        default_factory=lambda: str(uuid.uuid4()),
    )
    platform_id: str = Field(nullable=False)
    user_id: str = Field(nullable=False)
    content: list | None = Field(default=None, sa_type=JSON)

    title: str | None = Field(default=None, max_length=255)
    persona_id: str | None = Field(default=None)
    token_usage: int = Field(default=0, nullable=False)
    """content is a list of OpenAI-formated messages in list[dict] format.
    token_usage is the total token value of the messages.
    when 0, will use estimated token counter.
    """

    __table_args__ = (
        Index(
            "ix_conversations_created_at_inner_id",
            desc("created_at"),
            desc("inner_conversation_id"),
        ),
        Index(
            "ix_conversations_platform_created_at_inner_id",
            "platform_id",
            desc("created_at"),
            desc("inner_conversation_id"),
        ),
        UniqueConstraint(
            "conversation_id",
            name="uix_conversation_id",
        ),
    )


class PersonaFolder(TimestampMixin, SQLModel, table=True):
    """Persona 文件夹，支持递归层级结构。

    用于组织和管理多个 Persona，类似于文件系统的目录结构。
    """

    __tablename__: str = "persona_folders"

    id: int | None = Field(
        primary_key=True,
        sa_column_kwargs={"autoincrement": True},
        default=None,
    )
    folder_id: str = Field(
        max_length=36,
        nullable=False,
        unique=True,
        default_factory=lambda: str(uuid.uuid4()),
    )
    name: str = Field(max_length=255, nullable=False)
    parent_id: str | None = Field(default=None, max_length=36)
    """父文件夹ID，NULL表示根目录"""
    description: str | None = Field(default=None, sa_type=Text)
    sort_order: int = Field(default=0)

    __table_args__ = (
        UniqueConstraint(
            "folder_id",
            name="uix_persona_folder_id",
        ),
    )


class Persona(TimestampMixin, SQLModel, table=True):
    """Persona is a set of instructions for LLMs to follow.

    It can be used to customize the behavior of LLMs.
    """

    __tablename__: str = "personas"

    id: int | None = Field(
        primary_key=True,
        sa_column_kwargs={"autoincrement": True},
        default=None,
    )
    persona_id: str = Field(max_length=255, nullable=False)
    system_prompt: str = Field(sa_type=Text, nullable=False)
    begin_dialogs: list | None = Field(default=None, sa_type=JSON)
    """a list of strings, each representing a dialog to start with"""
    tools: list | None = Field(default=None, sa_type=JSON)
    """None means use ALL tools for default, empty list means no tools, otherwise a list of tool names."""
    skills: list | None = Field(default=None, sa_type=JSON)
    """None means use ALL skills for default, empty list means no skills, otherwise a list of skill names."""
    custom_error_message: str | None = Field(default=None, sa_type=Text)
    """Optional custom error message sent to end users when the agent request fails."""
    folder_id: str | None = Field(default=None, max_length=36)
    """所属文件夹ID，NULL 表示在根目录"""
    sort_order: int = Field(default=0)
    """排序顺序"""

    __table_args__ = (
        UniqueConstraint(
            "persona_id",
            name="uix_persona_id",
        ),
    )


class CronJob(TimestampMixin, SQLModel, table=True):
    """Cron job definition for scheduler and WebUI management."""

    __tablename__: str = "cron_jobs"

    id: int | None = Field(
        default=None,
        primary_key=True,
        sa_column_kwargs={"autoincrement": True},
    )
    job_id: str = Field(
        max_length=64,
        nullable=False,
        unique=True,
        default_factory=lambda: str(uuid.uuid4()),
    )
    name: str = Field(max_length=255, nullable=False)
    description: str | None = Field(default=None, sa_type=Text)
    job_type: str = Field(max_length=32, nullable=False)  # basic | active_agent
    cron_expression: str | None = Field(default=None, max_length=255)
    timezone: str | None = Field(default=None, max_length=64)
    payload: dict = Field(default_factory=dict, sa_type=JSON)
    enabled: bool = Field(default=True)
    persistent: bool = Field(default=True)
    run_once: bool = Field(default=False)
    status: str = Field(default="scheduled", max_length=32)
    last_run_at: datetime | None = Field(default=None, sa_type=DateTime(timezone=False))
    next_run_time: datetime | None = Field(
        default=None, sa_type=DateTime(timezone=False)
    )
    last_error: str | None = Field(default=None, sa_type=Text)


class Preference(TimestampMixin, SQLModel, table=True):
    """This class represents preferences for bots."""

    __tablename__: str = "preferences"

    id: int | None = Field(
        default=None,
        primary_key=True,
        sa_column_kwargs={"autoincrement": True},
    )
    scope: str = Field(nullable=False)
    """Scope of the preference, such as 'global', 'umo', 'plugin'."""
    scope_id: str = Field(nullable=False)
    """ID of the scope, such as 'global', 'umo', 'plugin_name'."""
    key: str = Field(nullable=False)
    value: dict = Field(sa_type=JSON, nullable=False)

    __table_args__ = (
        UniqueConstraint(
            "scope",
            "scope_id",
            "key",
            name="uix_preference_scope_scope_id_key",
        ),
    )


class SourceHead(SQLModel, table=True):
    """Current access and ambiguity for an exact account/window platform source."""

    __tablename__: str = "source_heads"
    scope: str = Field(primary_key=True)
    source_id: str = Field(primary_key=True)
    revision: str | None = Field(default=None)
    allowed: bool = Field(default=True)
    conflicted: bool = Field(default=False)


class SourceRevision(SQLModel, table=True):
    """Immutable original source data, distinct from model interpretations."""

    __tablename__: str = "source_revisions"
    scope: str = Field(primary_key=True)
    source_id: str = Field(primary_key=True)
    revision: str = Field(primary_key=True)
    content: str = Field(sa_type=Text)


class ExternalSourceHead(SQLModel, table=True):
    """Current revision of an external post in a real viewing window."""

    __tablename__: str = "external_source_heads"
    scope: str = Field(primary_key=True)
    namespace: str = Field(primary_key=True)
    source_id: str = Field(primary_key=True)
    revision: str | None = Field(default=None)
    allowed: bool = Field(default=True)
    fetch_generation: int = Field(default=0)


class ExternalSourceRevision(SQLModel, table=True):
    """Immutable external post payload; it never becomes a fake chat message."""

    __tablename__: str = "external_source_revisions"
    scope: str = Field(primary_key=True)
    namespace: str = Field(primary_key=True)
    source_id: str = Field(primary_key=True)
    revision: str = Field(primary_key=True)
    payload: str = Field(sa_type=Text)


class ExternalSourceObservation(SQLModel, table=True):
    """Immutable full API data attached to an exact authorized content revision."""

    __tablename__: str = "external_source_observations"
    scope: str = Field(primary_key=True)
    namespace: str = Field(primary_key=True)
    source_id: str = Field(primary_key=True)
    source_revision: str = Field(primary_key=True)
    revision: str = Field(primary_key=True)
    payload: str = Field(sa_type=Text)
    observed_at: float = Field(
        default_factory=lambda: datetime.now(timezone.utc).timestamp()
    )


class ExternalSourceFetch(SQLModel, table=True):
    """Durable acquisition generation for one exact external read identity."""

    __tablename__: str = "external_source_fetches"
    scope: str = Field(primary_key=True)
    namespace: str = Field(primary_key=True)
    source_id: str = Field(primary_key=True)
    generation: int = Field(default=0)
    updated_at: float = Field(
        default_factory=lambda: datetime.now(timezone.utc).timestamp()
    )


class ExternalSourceGrant(SQLModel, table=True):
    """Persona/window access backed by an actual currently authorized chat source."""

    __tablename__: str = "external_source_grants"
    scope: str = Field(primary_key=True)
    namespace: str = Field(primary_key=True)
    source_id: str = Field(primary_key=True)
    persona_id: str = Field(primary_key=True)
    origin_id: str = Field(primary_key=True)
    origin_revision: str
    granted_by: str
    source_revision: str | None = Field(default=None)


class ExternalVisualJob(SQLModel, table=True):
    """One scoped charged image interpretation, including uncertain outcomes."""

    __tablename__: str = "external_visual_jobs"
    domain: str = Field(primary_key=True)
    identity: str = Field(primary_key=True)
    namespace: str
    source_id: str
    source_revision: str
    state: str
    view_key: str = Field(
        default="source_images", sa_column_kwargs={"server_default": "source_images"}
    )
    result: str | None = Field(default=None, sa_type=Text, repr=False)
    provider_id: str | None = Field(default=None)
    provider_model: str | None = Field(default=None)
    claim_token: str | None = Field(default=None, repr=False)
    usage: str | None = Field(default=None, sa_type=Text, repr=False)


class SourceAudioJob(SQLModel, table=True):
    """One original-source speech request with durable acknowledged task identity."""

    __tablename__: str = "source_audio_jobs"
    domain: str = Field(primary_key=True)
    identity: str = Field(primary_key=True)
    namespace: str
    source_id: str
    source_revision: str
    position: int
    kind: str
    state: str
    provider_id: str
    provider_model: str
    provider_signature: str = Field(repr=False)
    claim_token: str = Field(repr=False)
    task_id: str | None = Field(default=None, repr=False)
    audio_metadata: str | None = Field(default=None, sa_type=Text, repr=False)
    result: str | None = Field(default=None, sa_type=Text, repr=False)
    usage: str | None = Field(default=None, sa_type=Text, repr=False)


class ExternalSourceMedia(SQLModel, table=True):
    """Complete owned media bound to one exact external source revision."""

    __tablename__: str = "external_source_media"
    scope: str = Field(primary_key=True)
    namespace: str = Field(primary_key=True)
    source_id: str = Field(primary_key=True)
    revision: str = Field(primary_key=True)
    position: int = Field(primary_key=True)
    sha256: str
    media_type: str
    owned_path: str


class CompanionHead(SQLModel, table=True):
    """Current revision and availability of one persona-scoped interpretation."""

    __tablename__: str = "companion_heads"
    domain: str = Field(primary_key=True)
    kind: str = Field(primary_key=True)
    entry_id: str = Field(primary_key=True)
    revision: int
    allowed: bool = True

    __table_args__ = (
        Index("ix_companion_heads_kind_entry", "kind", "entry_id"),
    )


class CompanionRevision(SQLModel, table=True):
    """Immutable interpretation and exact source revisions supporting it."""

    __tablename__: str = "companion_revisions"
    domain: str = Field(primary_key=True)
    kind: str = Field(primary_key=True)
    entry_id: str = Field(primary_key=True)
    revision: int = Field(primary_key=True)
    payload: str = Field(sa_type=Text)
    source_refs: str = Field(sa_type=Text)
    created_at: float


class CompanionPendingAffect(SQLModel, table=True):
    """Unsynchronized owner observations, without a second copy of their content."""

    __tablename__: str = "companion_pending_affect"
    domain: str = Field(primary_key=True)
    entry_id: str = Field(primary_key=True)
    revision: int
    created_at: float

    __table_args__ = (Index("ix_pending_affect_domain_time", "domain", "created_at"),)


class CompanionCursor(SQLModel, table=True):
    """Persisted evolution time is separate from contact and checkpoint time."""

    __tablename__: str = "companion_cursors"
    domain: str = Field(primary_key=True)
    kind: str = Field(primary_key=True)
    evaluated_at: float


class CompanionVectorJob(SQLModel, table=True):
    """One source-bound embedding intent and its complete or uncertain outcome."""

    __tablename__: str = "companion_vector_jobs"
    domain: str = Field(primary_key=True)
    identity: str = Field(primary_key=True)
    memory_id: str
    memory_revision: int
    provider_id: str
    configuration_hash: str
    text_hash: str
    state: str
    values: str | bytes | None = Field(default=None, sa_type=Text)
    created_at: float
    updated_at: float

    __table_args__ = (
        Index(
            "ix_companion_vector_jobs_lookup",
            "domain",
            "configuration_hash",
            "state",
            desc("updated_at"),
        ),
        Index("ix_companion_vector_jobs_state", "state"),
    )


class ExternalActionJob(SQLModel, table=True):
    """Actual source-bound external effects, with unresolved outcomes kept durable."""

    __tablename__: str = "external_action_jobs"
    job_id: str = Field(primary_key=True)
    parent_job_id: str | None = Field(default=None, index=True)
    account: str
    namespace: str
    domain: str
    fingerprint: str
    source_refs: str = Field(sa_type=Text, repr=False)
    request: str = Field(sa_type=Text, repr=False)
    claim_token: str = Field(repr=False)
    state: str
    receipt: str | None = Field(default=None, sa_type=Text, repr=False)
    created_at: float
    updated_at: float

    __table_args__ = (
        Index(
            "ix_external_action_uncertainty",
            "account",
            "namespace",
            "fingerprint",
            "state",
        ),
        Index(
            "ix_external_action_jobs_state_updated",
            "state",
            "updated_at",
        ),
    )


class QzonePatrolReceipt(SQLModel, table=True):
    """Keep one content-free result for each account, persona and patrol type."""

    __tablename__: str = "qzone_patrol_receipts"
    audience: str = Field(primary_key=True)
    operation: str = Field(primary_key=True)
    manual: bool = Field(primary_key=True)
    started_at: float
    finished_at: float
    confirmed: int
    unknown: int
    failed: int
    skipped_unresolved: int
    unreadable: int
    status: str


class QzonePatrolReceiptDetail(SQLModel, table=True):
    """Optional content-free breakdown paired to QzonePatrolReceipt by exact timestamps."""

    __tablename__: str = "qzone_patrol_receipt_details"
    audience: str = Field(primary_key=True)
    operation: str = Field(primary_key=True)
    manual: bool = Field(primary_key=True)
    started_at: float
    finished_at: float
    detail_json: str


class DrawingUsageDay(SQLModel, table=True):
    """Actual image count per account/user/day."""

    __tablename__: str = "drawing_usage_days"
    account: str = Field(primary_key=True)
    user_id: str = Field(primary_key=True)
    day: str = Field(primary_key=True)
    generated: int = 0


class DrawingReservation(SQLModel, table=True):
    """One durable creation reservation, including unresolved paid outcomes."""

    __tablename__: str = "drawing_reservations"
    job_id: str = Field(primary_key=True)
    account: str
    user_id: str
    day: str
    requested_count: int
    state: str
    actual_count: int = 0

    __table_args__ = (
        Index("ix_drawing_reserved_user_day", "account", "user_id", "day", "state"),
    )


class PixivDeliveryClaim(SQLModel, table=True):
    """One request's actual image claim, retained across delivery uncertainty."""

    __tablename__: str = "pixiv_delivery_claims"
    scope: str = Field(primary_key=True)
    request_id: str = Field(primary_key=True)
    item_id: str = Field(primary_key=True)
    source_key: str
    origin_id: str
    origin_revision: str
    sender_id: str
    domain: str
    configuration: str
    day: str
    state: str
    updated_at: float

    __table_args__ = (
        Index(
            "ix_pixiv_claim_duplicate", "scope", "source_key", "item_id", "day", "state"
        ),
    )


class PixivPageCursor(SQLModel, table=True):
    """Scoped source page position with last-activity expiry."""

    __tablename__: str = "pixiv_page_cursors"
    scope: str = Field(primary_key=True)
    source_key: str = Field(primary_key=True)
    offset: int = 0
    updated_at: float


class HistorySummaryPart(SQLModel, table=True):
    """One exact native history range and its bounded summary generation outcome."""

    __tablename__: str = "history_summary_parts"
    domain: str = Field(primary_key=True)
    part_id: str = Field(primary_key=True)
    conversation_id: str = Field(index=True)
    start: int
    stop: int
    configuration_hash: str
    input_hash: str
    source_refs: str = Field(sa_type=Text, repr=False)
    state: str
    result: str | None = Field(default=None, sa_type=Text, repr=False)
    usage: str | None = Field(default=None, sa_type=Text, repr=False)
    chunk_ids: str | None = Field(default=None, sa_type=Text, repr=False)
    claim_token: str = Field(repr=False)
    created_at: float
    updated_at: float

    __table_args__ = (
        Index(
            "ix_history_summary_uncertainty",
            "domain",
            "conversation_id",
            "input_hash",
            "state",
        ),
        Index(
            "ix_history_summary_domain_conv_state",
            "domain",
            "conversation_id",
            "state",
            "start",
            "stop",
        ),
    )


class HistorySummaryChunk(SQLModel, table=True):
    """One exact source fragment and its actual paid generation outcome."""

    __tablename__: str = "history_summary_chunks"
    domain: str = Field(primary_key=True)
    part_id: str = Field(primary_key=True)
    conversation_id: str = Field(index=True)
    start: int
    stop: int
    configuration_hash: str
    input_hash: str
    source_refs: str = Field(sa_type=Text, repr=False)
    slice_spec: str = Field(sa_type=Text, repr=False)
    state: str
    result: str | None = Field(default=None, sa_type=Text, repr=False)
    usage: str | None = Field(default=None, sa_type=Text, repr=False)
    claim_token: str = Field(repr=False)
    created_at: float
    updated_at: float

    __table_args__ = (
        Index(
            "ix_history_summary_chunk_uncertainty",
            "domain",
            "conversation_id",
            "input_hash",
            "state",
        ),
    )


class PlatformNotice(SQLModel, table=True):
    """Attributed platform restrictions, independent of persona interpretations."""

    __tablename__: str = "platform_notices"
    seq: int | None = Field(default=None, primary_key=True)
    identity: str = Field(unique=True)
    scope: str = Field(index=True)
    kind: str
    target_id: str
    occurred_at: float
    payload: str = Field(sa_type=Text)
    __table_args__ = (
        Index(
            "ix_platform_notice_latest",
            "scope",
            "kind",
            "target_id",
            "occurred_at",
            "seq",
        ),
    )


class PlatformMessageHistory(TimestampMixin, SQLModel, table=True):
    """This class represents the message history for a specific platform.

    It stores user, bot, and platform-specific messages independently from LLM
    conversation checkpoints.
    """

    __tablename__: str = "platform_message_history"

    id: int | None = Field(
        primary_key=True,
        sa_column_kwargs={"autoincrement": True},
        default=None,
    )
    platform_id: str = Field(nullable=False)
    user_id: str = Field(nullable=False)  # An id of group, user in platform
    sender_id: str | None = Field(default=None)  # ID of the sender in the platform
    sender_name: str | None = Field(
        default=None,
    )  # Name of the sender in the platform
    content: dict = Field(sa_type=JSON, nullable=False)  # a message chain list
    llm_checkpoint_id: str | None = Field(default=None, index=True)

    __table_args__ = (
        Index(
            "ix_platform_message_history_platform_user_id",
            "platform_id",
            "user_id",
            "id",
        ),
    )


class WebChatThread(TimestampMixin, SQLModel, table=True):
    """A side thread created from a selected WebChat assistant response."""

    __tablename__: str = "webchat_threads"

    id: int | None = Field(
        primary_key=True,
        sa_column_kwargs={"autoincrement": True},
        default=None,
    )
    thread_id: str = Field(
        max_length=36,
        nullable=False,
        unique=True,
        default_factory=lambda: str(uuid.uuid4()),
    )
    creator: str = Field(nullable=False, index=True)
    parent_session_id: str = Field(nullable=False, index=True)
    parent_message_id: int = Field(nullable=False, index=True)
    base_checkpoint_id: str = Field(nullable=False, index=True)
    selected_text: str = Field(sa_type=Text, nullable=False)

    __table_args__ = (
        UniqueConstraint(
            "thread_id",
            name="uix_webchat_thread_id",
        ),
    )


class PlatformSession(TimestampMixin, SQLModel, table=True):
    """Platform session table for managing user sessions across different platforms.

    A session represents a chat window for a specific user on a specific platform.
    Each session can have multiple conversations (对话) associated with it.
    """

    __tablename__: str = "platform_sessions"

    inner_id: int | None = Field(
        primary_key=True,
        sa_column_kwargs={"autoincrement": True},
        default=None,
    )
    session_id: str = Field(
        max_length=100,
        nullable=False,
        unique=True,
        default_factory=lambda: str(uuid.uuid4()),
    )
    platform_id: str = Field(default="webchat", nullable=False)
    """Platform identifier (e.g., 'webchat', 'qq', 'discord')"""
    creator: str = Field(nullable=False)
    """Username of the session creator"""
    display_name: str | None = Field(default=None, max_length=255)
    """Display name for the session"""
    is_group: int = Field(default=0, nullable=False)
    """0 for private chat, 1 for group chat (not implemented yet)"""

    __table_args__ = (
        UniqueConstraint(
            "session_id",
            name="uix_platform_session_id",
        ),
    )


class UmoAlias(TimestampMixin, SQLModel, table=True):
    """User-facing names for unified message origins."""

    __tablename__: str = "umo_aliases"

    id: int | None = Field(
        primary_key=True,
        sa_column_kwargs={"autoincrement": True},
        default=None,
    )
    umo: str = Field(nullable=False, max_length=512)
    creator_sender_id: str = Field(nullable=False, max_length=255)
    auto_name: str | None = Field(default=None, max_length=255)
    user_alias: str | None = Field(default=None, max_length=255)

    __table_args__ = (
        UniqueConstraint(
            "umo",
            name="uix_umo_alias_umo",
        ),
    )


class UmoSender(TimestampMixin, SQLModel, table=True):
    """Latest sender names observed within each unified message origin."""

    __tablename__: str = "umo_senders"

    id: int | None = Field(default=None, primary_key=True)
    umo: str = Field(nullable=False, max_length=512)
    sender_id: str = Field(nullable=False, max_length=255)
    sender_name: str = Field(default="", nullable=False, max_length=255)

    __table_args__ = (UniqueConstraint("umo", "sender_id", name="uix_umo_sender"),)


class Attachment(TimestampMixin, SQLModel, table=True):
    """This class represents attachments for messages in AstrBot.

    Attachments can be images, files, or other media types.
    """

    __tablename__: str = "attachments"

    inner_attachment_id: int | None = Field(
        primary_key=True,
        sa_column_kwargs={"autoincrement": True},
        default=None,
    )
    attachment_id: str = Field(
        max_length=36,
        nullable=False,
        unique=True,
        default_factory=lambda: str(uuid.uuid4()),
    )
    path: str = Field(nullable=False)  # Path to the file on disk
    type: str = Field(nullable=False)  # Type of the file (e.g., 'image', 'file')
    mime_type: str = Field(nullable=False)  # MIME type of the file

    __table_args__ = (
        UniqueConstraint(
            "attachment_id",
            name="uix_attachment_id",
        ),
    )


class ApiKey(TimestampMixin, SQLModel, table=True):
    """API keys used by external developers to access Open APIs."""

    __tablename__: str = "api_keys"

    inner_id: int | None = Field(
        primary_key=True,
        sa_column_kwargs={"autoincrement": True},
        default=None,
    )
    key_id: str = Field(
        max_length=36,
        nullable=False,
        unique=True,
        default_factory=lambda: str(uuid.uuid4()),
    )
    name: str = Field(max_length=255, nullable=False)
    key_hash: str = Field(max_length=128, nullable=False, unique=True)
    key_prefix: str = Field(max_length=24, nullable=False)
    scopes: list | None = Field(default=None, sa_type=JSON)
    created_by: str = Field(max_length=255, nullable=False)
    last_used_at: datetime | None = Field(
        default=None, sa_type=DateTime(timezone=False)
    )
    expires_at: datetime | None = Field(default=None, sa_type=DateTime(timezone=False))
    revoked_at: datetime | None = Field(default=None, sa_type=DateTime(timezone=False))

    __table_args__ = (
        UniqueConstraint(
            "key_id",
            name="uix_api_key_id",
        ),
        UniqueConstraint(
            "key_hash",
            name="uix_api_key_hash",
        ),
    )


class DashboardTrustedDevice(TimestampMixin, SQLModel, table=True):
    """Trusted dashboard device token used to skip TOTP for a limited time."""

    __tablename__: str = "dashboard_trusted_devices"

    id: int | None = Field(
        default=None,
        primary_key=True,
        sa_column_kwargs={"autoincrement": True},
    )
    token_hash: str = Field(max_length=64, nullable=False, unique=True, index=True)
    totp_secret_hash: str = Field(max_length=64, nullable=False, index=True)
    expires_at: datetime = Field(
        nullable=False, index=True, sa_type=DateTime(timezone=False)
    )


class ChatUIProject(TimestampMixin, SQLModel, table=True):
    """This class represents projects for organizing ChatUI conversations.

    Projects allow users to group related conversations together.
    """

    __tablename__: str = "chatui_projects"

    inner_id: int | None = Field(
        primary_key=True,
        sa_column_kwargs={"autoincrement": True},
        default=None,
    )
    project_id: str = Field(
        max_length=36,
        nullable=False,
        unique=True,
        default_factory=lambda: str(uuid.uuid4()),
    )
    creator: str = Field(nullable=False)
    """Username of the project creator"""
    emoji: str | None = Field(default="📁", max_length=10)
    """Emoji icon for the project"""
    title: str = Field(nullable=False, max_length=255)
    """Title of the project"""
    description: str | None = Field(default=None, max_length=1000)
    """Description of the project"""
    workspace_type: str = Field(default="session", nullable=False, max_length=32)
    """Workspace mode: session, project, or custom"""
    workspace_path: str | None = Field(default=None, max_length=1024)
    """Custom workspace path"""

    __table_args__ = (
        UniqueConstraint(
            "project_id",
            name="uix_chatui_project_id",
        ),
    )


class SessionProjectRelation(SQLModel, table=True):
    """This class represents the relationship between platform sessions and ChatUI projects."""

    __tablename__: str = "session_project_relations"

    id: int | None = Field(
        primary_key=True,
        sa_column_kwargs={"autoincrement": True},
        default=None,
    )
    session_id: str = Field(nullable=False, max_length=100)
    """Session ID from PlatformSession"""
    project_id: str = Field(nullable=False, max_length=36)
    """Project ID from ChatUIProject"""

    __table_args__ = (
        UniqueConstraint(
            "session_id",
            name="uix_session_project_relation",
        ),
    )


class CommandConfig(TimestampMixin, SQLModel, table=True):
    """Per-command configuration overrides for dashboard management."""

    __tablename__ = "command_configs"  # type: ignore

    handler_full_name: str = Field(
        primary_key=True,
        max_length=512,
    )
    plugin_name: str = Field(nullable=False, max_length=255)
    module_path: str = Field(nullable=False, max_length=255)
    original_command: str = Field(nullable=False, max_length=255)
    resolved_command: str | None = Field(default=None, max_length=255)
    enabled: bool = Field(default=True, nullable=False)
    keep_original_alias: bool = Field(default=False, nullable=False)
    conflict_key: str | None = Field(default=None, max_length=255)
    resolution_strategy: str | None = Field(default=None, max_length=64)
    note: str | None = Field(default=None, sa_type=Text)
    extra_data: dict | None = Field(default=None, sa_type=JSON)
    auto_managed: bool = Field(default=False, nullable=False)


class CommandConflict(TimestampMixin, SQLModel, table=True):
    """Conflict tracking for duplicated command names."""

    __tablename__ = "command_conflicts"  # type: ignore

    id: int | None = Field(
        default=None, primary_key=True, sa_column_kwargs={"autoincrement": True}
    )
    conflict_key: str = Field(nullable=False, max_length=255)
    handler_full_name: str = Field(nullable=False, max_length=512)
    plugin_name: str = Field(nullable=False, max_length=255)
    status: str = Field(default="pending", max_length=32)
    resolution: str | None = Field(default=None, max_length=64)
    resolved_command: str | None = Field(default=None, max_length=255)
    note: str | None = Field(default=None, sa_type=Text)
    extra_data: dict | None = Field(default=None, sa_type=JSON)
    auto_generated: bool = Field(default=False, nullable=False)

    __table_args__ = (
        UniqueConstraint(
            "conflict_key",
            "handler_full_name",
            name="uix_conflict_handler",
        ),
    )


@dataclass
class Conversation:
    """LLM 对话类

    对于 WebChat，history 存储了包括指令、回复、图片等在内的所有消息。
    对于其他平台的聊天，不存储非 LLM 的回复（因为考虑到已经存储在各自的平台上）。

    在 v4.0.0 版本及之后，WebChat 的历史记录被迁移至 `PlatformMessageHistory` 表中，
    """

    platform_id: str
    user_id: str
    cid: str
    """对话 ID, 是 uuid 格式的字符串"""
    history: str = ""
    """字符串格式的对话列表。"""
    title: str | None = ""
    persona_id: str | None = ""
    created_at: int = 0
    updated_at: int = 0
    token_usage: int = 0
    """对话的总 token 数量。AstrBot 会保留最近一次 LLM 请求返回的总 token 数，方便统计。token_usage 可能为 0，表示未知。"""


class Personality(TypedDict):
    """LLM 人格类。

    在 v4.0.0 版本及之后，推荐使用上面的 Persona 类。并且， mood_imitation_dialogs 字段已被废弃。
    """

    prompt: str
    name: str
    begin_dialogs: list[str]
    mood_imitation_dialogs: list[str]
    """情感模拟对话预设。在 v4.0.0 版本及之后，已被废弃。"""
    tools: list[str] | None
    """工具列表。None 表示使用所有工具，空列表表示不使用任何工具"""
    skills: list[str] | None
    """Skills 列表。None 表示使用所有 Skills，空列表表示不使用任何 Skills"""
    custom_error_message: str | None
    """可选的人格自定义报错回复信息。配置后将优先发送给最终用户。"""

    # cache
    _begin_dialogs_processed: list[dict]
    _mood_imitation_dialogs_processed: str


# ====
# Deprecated, and will be removed in future versions.
# ====


@deprecated(version="4.0.0", reason="Use PlatformStat instead.")
@dataclass
class Platform:
    """平台使用统计数据"""

    name: str
    count: int
    timestamp: int


@deprecated(version="4.0.0", reason="Use get_platform_stats() instead.")
@dataclass
class Stats:
    platform: list[Platform] = field(default_factory=list)
