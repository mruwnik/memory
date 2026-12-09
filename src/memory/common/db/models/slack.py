"""
Database models for the Slack integration.

This module provides models for:
- SlackApp: Slack apps registered at api.slack.com (encrypted secrets, multi-tenant)
- SlackWorkspace: Workspace metadata (shared across users)
- SlackChannel: Channels, DMs, group DMs, and MPIMs
- SlackUserCredentials: Per-user OAuth credentials for (app, workspace)

Note: Slack user data is stored in Person.contact_info instead of a separate table.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import TYPE_CHECKING, ClassVar

from sqlalchemy import (
    BigInteger,
    Boolean,
    CheckConstraint,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    LargeBinary,
    String,
    Text,
    UniqueConstraint,
    func,
)
from sqlalchemy.dialects.postgresql import ARRAY
from sqlalchemy.orm import Mapped, mapped_column, relationship

from memory.common.db.models.base import Base
from memory.common.db.models.provider_keys import LLMKeyChoice
from memory.common.encryption import decrypt_value, encrypt_value
from memory.common.db.models.sync_status import PushHealthMixin, SyncStatusMixin

if TYPE_CHECKING:
    from memory.common.db.models.users import User


DEFAULT_SLACK_AUTHORIZE_URL = "https://slack.com/oauth/v2/authorize"
DEFAULT_SLACK_TOKEN_URL = "https://slack.com/api/oauth.v2.access"
# A token counts as expired this long before Slack's expiry, so no call races it.
TOKEN_EXPIRY_MARGIN = timedelta(minutes=5)


def token_expiry(expires_in: object) -> datetime | None:
    """When a token Slack says lasts `expires_in` seconds stops being used; None when it doesn't expire."""
    if not isinstance(expires_in, int) or expires_in <= TOKEN_EXPIRY_MARGIN.total_seconds():
        return None
    return datetime.now(timezone.utc).replace(microsecond=0) + timedelta(seconds=expires_in) - TOKEN_EXPIRY_MARGIN
DEFAULT_SLACK_API_BASE_URL = "https://slack.com/api"


class SlackApp(PushHealthMixin, Base):
    """A Slack app registered at api.slack.com.

    One row per (Slack app, user): each user who uses an app registers it,
    connects workspaces through it via OAuth and is its only user. The app's
    client_secret and signing_secret are stored encrypted. The OAuth and Web
    API URLs default to Slack's and can point at any Slack-compatible server.

    URL routing uses the surrogate id (not client_id), so the URL schema is
    decoupled from Slack's client_id format.
    """

    __tablename__ = "slack_apps"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    client_id: Mapped[str] = mapped_column(Text, nullable=False)
    name: Mapped[str] = mapped_column(Text, nullable=False)

    authorize_url: Mapped[str] = mapped_column(
        Text, nullable=False, default=DEFAULT_SLACK_AUTHORIZE_URL,
        server_default=DEFAULT_SLACK_AUTHORIZE_URL,
    )
    token_url: Mapped[str] = mapped_column(
        Text, nullable=False, default=DEFAULT_SLACK_TOKEN_URL,
        server_default=DEFAULT_SLACK_TOKEN_URL,
    )
    api_base_url: Mapped[str] = mapped_column(
        Text, nullable=False, default=DEFAULT_SLACK_API_BASE_URL,
        server_default=DEFAULT_SLACK_API_BASE_URL,
    )

    client_secret_encrypted: Mapped[bytes | None] = mapped_column(LargeBinary, nullable=True)
    signing_secret_encrypted: Mapped[bytes | None] = mapped_column(LargeBinary, nullable=True)

    setup_state: Mapped[str] = mapped_column(
        String(32), nullable=False, server_default="draft"
    )

    is_active: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    last_event_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )

    created_by_user_id: Mapped[int | None] = mapped_column(
        Integer, ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )

    created_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )
    updated_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now()
    )

    user_credentials: Mapped[list[SlackUserCredentials]] = relationship(
        "SlackUserCredentials", back_populates="slack_app", cascade="all, delete-orphan"
    )

    __table_args__ = (
        CheckConstraint(
            "setup_state IN ('draft', 'signing_verified', 'live', 'degraded')",
            name="valid_slack_app_setup_state",
        ),
        UniqueConstraint(
            "client_id", "created_by_user_id", name="uq_slack_apps_client_id_user"
        ),
        Index("slack_apps_setup_state_idx", "setup_state"),
        Index("slack_apps_created_by_idx", "created_by_user_id"),
    )

    @property
    def client_secret(self) -> str | None:
        if self.client_secret_encrypted is None:
            return None
        return decrypt_value(self.client_secret_encrypted)

    @client_secret.setter
    def client_secret(self, value: str | None) -> None:
        if value is None:
            self.client_secret_encrypted = None
        else:
            self.client_secret_encrypted = encrypt_value(value)

    @property
    def signing_secret(self) -> str | None:
        if self.signing_secret_encrypted is None:
            return None
        return decrypt_value(self.signing_secret_encrypted)

    @signing_secret.setter
    def signing_secret(self, value: str | None) -> None:
        if value is None:
            self.signing_secret_encrypted = None
        else:
            self.signing_secret_encrypted = encrypt_value(value)

    def is_owner(self, user: User) -> bool:
        return user.id is not None and self.created_by_user_id == user.id


class SlackWorkspace(SyncStatusMixin, LLMKeyChoice, Base):
    """A Slack workspace (team) metadata.

    This represents a Slack workspace that one or more Memory users have connected to.
    The workspace itself is shared - any user with credentials can read messages from
    channels they have access to. Message collection is idempotent and user-agnostic.

    OAuth credentials are stored separately in SlackUserCredentials (per-user).
    """

    __tablename__ = "slack_workspaces"
    # source_type key for the access-control reconciliation pipeline.
    data_source_type: ClassVar[str] = "slack_workspace"

    # Use Slack team_id as primary key for deduplication
    id: Mapped[str] = mapped_column(Text, primary_key=True)  # Slack team_id
    name: Mapped[str] = mapped_column(Text, nullable=False)
    domain: Mapped[str | None] = mapped_column(Text, nullable=True)

    # Collection settings (shared across all users of this workspace)
    collect_messages: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    # Default 5 minutes - more conservative to avoid Slack rate limits (tier 3/4)
    sync_interval_seconds: Mapped[int] = mapped_column(Integer, default=300, nullable=False)

    event_reconcile_interval_seconds: Mapped[int] = mapped_column(
        Integer, default=86400, server_default="86400", nullable=False
    )

    # Sync status
    last_sync_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    created_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )
    updated_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now()
    )

    # Access control: channels inherit these unless overridden
    project_id: Mapped[int | None] = mapped_column(
        BigInteger, ForeignKey("projects.id", ondelete="SET NULL"), nullable=True
    )
    sensitivity: Mapped[str] = mapped_column(String(20), nullable=False, server_default="basic")
    config_version: Mapped[int] = mapped_column(Integer, nullable=False, server_default="1")

    # The user who connected the workspace first. Only they or an admin may change its or
    # its channels' settings, and their default key pays for LLM work on its messages.
    # Ownership moves only when the owner or an admin hands it on. It is cleared when the
    # owner is left with no credential for the workspace (they disconnect or delete their
    # app) or their account is deleted; with no owner only admins manage the workspace.
    owner_id: Mapped[int | None] = mapped_column(
        Integer, ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )

    # Relationships
    channels: Mapped[list[SlackChannel]] = relationship(
        "SlackChannel", back_populates="workspace", cascade="all, delete-orphan"
    )
    user_credentials: Mapped[list[SlackUserCredentials]] = relationship(
        "SlackUserCredentials", back_populates="workspace", cascade="all, delete-orphan"
    )

    __table_args__ = (
        CheckConstraint("sensitivity IN ('public', 'basic', 'internal', 'confidential')", name="valid_slack_workspace_sensitivity"),
        Index("slack_workspaces_collect_idx", "collect_messages"),
        Index("slack_workspaces_project_idx", "project_id"),
    )

    @property
    def llm_registrant_id(self) -> int | None:
        return self.owner_id


class SlackUserCredentials(Base):
    """Per-user OAuth credentials for a Slack workspace.

    Each user who connects their Slack account to a workspace gets their own
    credentials. This allows:
    - Multiple users to connect to the same workspace
    - Each user to send messages using their own identity
    - Message collection to use any valid credential

    Tokens are encrypted at rest using the same mechanism as the Secret table.
    """

    __tablename__ = "slack_user_credentials"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    slack_app_id: Mapped[int] = mapped_column(
        BigInteger, ForeignKey("slack_apps.id", ondelete="CASCADE"), nullable=False
    )
    workspace_id: Mapped[str] = mapped_column(
        Text, ForeignKey("slack_workspaces.id", ondelete="CASCADE"), nullable=False
    )
    user_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("users.id", ondelete="CASCADE"), nullable=False
    )

    # Encrypted OAuth tokens
    access_token_encrypted: Mapped[bytes | None] = mapped_column(LargeBinary, nullable=True)
    refresh_token_encrypted: Mapped[bytes | None] = mapped_column(LargeBinary, nullable=True)
    token_expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    # OAuth scopes granted
    scopes: Mapped[list[str] | None] = mapped_column(ARRAY(Text), nullable=True)

    # Slack user info for this credential
    slack_user_id: Mapped[str | None] = mapped_column(Text, nullable=True)
    # The app's bot user in this workspace, which posts made with its bot token come from
    bot_user_id: Mapped[str | None] = mapped_column(Text, nullable=True)

    created_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )
    updated_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now()
    )

    # Relationships
    workspace: Mapped[SlackWorkspace] = relationship("SlackWorkspace", back_populates="user_credentials")
    user: Mapped[User] = relationship("User", back_populates="slack_credentials")
    slack_app: Mapped[SlackApp] = relationship("SlackApp", back_populates="user_credentials")

    __table_args__ = (
        UniqueConstraint(
            "slack_app_id", "workspace_id", "user_id",
            name="unique_slack_credential_per_app_workspace_user",
        ),
        Index("slack_credentials_app_idx", "slack_app_id"),
        Index("slack_credentials_workspace_idx", "workspace_id"),
        Index("slack_credentials_user_idx", "user_id"),
    )

    @property
    def access_token(self) -> str | None:
        """Decrypt and return the access token."""
        if self.access_token_encrypted is None:
            return None
        return decrypt_value(self.access_token_encrypted)

    @access_token.setter
    def access_token(self, value: str | None) -> None:
        """Encrypt and store the access token."""
        if value is None:
            self.access_token_encrypted = None
        else:
            self.access_token_encrypted = encrypt_value(value)

    @property
    def refresh_token(self) -> str | None:
        """Decrypt and return the refresh token."""
        if self.refresh_token_encrypted is None:
            return None
        return decrypt_value(self.refresh_token_encrypted)

    @refresh_token.setter
    def refresh_token(self, value: str | None) -> None:
        """Encrypt and store the refresh token."""
        if value is None:
            self.refresh_token_encrypted = None
        else:
            self.refresh_token_encrypted = encrypt_value(value)

    def is_token_expired(self) -> bool:
        """Check if the access token has expired."""
        if self.token_expires_at is None:
            return False  # No expiration = valid
        now = datetime.now(timezone.utc)
        expires = self.token_expires_at
        # Handle naive datetime (assume UTC)
        if expires.tzinfo is None:
            expires = expires.replace(tzinfo=timezone.utc)
        return now >= expires

    def is_usable(self) -> bool:
        return bool(self.access_token) and not self.is_token_expired()


class SlackChannel(Base):
    """Slack channel, DM, group DM, or MPIM metadata and collection settings."""

    __tablename__ = "slack_channels"
    # source_type key for the access-control reconciliation pipeline.
    data_source_type: ClassVar[str] = "slack_channel"

    id: Mapped[str] = mapped_column(Text, primary_key=True)  # Slack channel_id
    workspace_id: Mapped[str] = mapped_column(
        Text, ForeignKey("slack_workspaces.id", ondelete="CASCADE"), nullable=False
    )
    name: Mapped[str] = mapped_column(Text, nullable=False)

    # Channel type: "channel", "dm", "private_channel", "mpim"
    channel_type: Mapped[str] = mapped_column(Text, nullable=False)
    is_private: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    is_archived: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)

    # Collection setting: null = inherit from workspace, True/False = explicit override
    collect_messages: Mapped[bool | None] = mapped_column(Boolean, nullable=True, default=None)

    # Access control: link to project and sensitivity level
    project_id: Mapped[int | None] = mapped_column(
        BigInteger, ForeignKey("projects.id", ondelete="SET NULL"), nullable=True
    )
    sensitivity: Mapped[str] = mapped_column(String(20), nullable=False, server_default="basic")
    config_version: Mapped[int] = mapped_column(Integer, nullable=False, server_default="1")

    # When push first delivered a message here: the Events API only covers
    # channels the app's bot is in, so only these can show push missing one.
    push_since: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    # Sync cursor for incremental message fetching
    last_message_ts: Mapped[str | None] = mapped_column(Text, nullable=True)

    created_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )
    updated_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now()
    )

    # Relationships
    workspace: Mapped[SlackWorkspace] = relationship("SlackWorkspace", back_populates="channels")

    __table_args__ = (
        Index("slack_channels_workspace_idx", "workspace_id"),
        Index("slack_channels_type_idx", "channel_type"),
        Index("slack_channels_project_idx", "project_id"),
    )

    @property
    def should_collect(self) -> bool:
        """Determine if messages should be collected for this channel.

        Returns the explicit setting if set, otherwise inherits from workspace.
        """
        if self.collect_messages is not None:
            return self.collect_messages
        return self.workspace.collect_messages

    @property
    def llm_key_holder(self) -> SlackWorkspace | None:
        return self.workspace


class SlackChannelMember(Base):
    """A connected user whose own Slack token lists a DM, group DM or private channel.

    Recorded by the channel sync, so a workspace member who isn't its owner can see
    the non-public channels they are in and switch off their collection.
    """

    __tablename__ = "slack_channel_members"

    channel_id: Mapped[str] = mapped_column(
        Text, ForeignKey("slack_channels.id", ondelete="CASCADE"), primary_key=True
    )
    user_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("users.id", ondelete="CASCADE"), primary_key=True
    )

    __table_args__ = (Index("slack_channel_members_user_idx", "user_id"),)
