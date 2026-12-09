"""
Database models for the knowledge base system.
"""

from __future__ import annotations

from datetime import datetime
from typing import TYPE_CHECKING, Any, ClassVar

from sqlalchemy import (
    BigInteger,
    Boolean,
    CheckConstraint,
    Column,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    LargeBinary,
    String,
    Table,
    Text,
    UniqueConstraint,
    event,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import ARRAY, JSONB
from sqlalchemy.ext.hybrid import hybrid_property
from sqlalchemy.orm import Mapped, Session, backref, mapped_column, relationship, validates

from memory.common.db.models.base import Base
from memory.common.db.models.provider_keys import LLMKeyChoice
from memory.common.encryption import decrypt_value, encrypt_value
from memory.common.db.models.sync_status import PolledSource, PushHealthMixin, SyncStatusMixin
from memory.common.scopes import SCOPE_ADMIN, STORABLE_SENSITIVITY_CHECK_SQL

if TYPE_CHECKING:
    from memory.common.db.models.discord import DiscordUser
    from memory.common.db.models.people import PersonTidbit
    from memory.common.db.models.source_items import (
        BookSection,
        GithubItem,
        MailMessage,
    )
    from memory.common.db.models.users import User


class Book(Base):
    """Book-level metadata table"""

    __tablename__ = "book"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)

    sections: Mapped[list["BookSection"]] = relationship(
        "BookSection", back_populates="book"
    )
    isbn: Mapped[str | None] = mapped_column(Text, unique=True)
    title: Mapped[str] = mapped_column(Text, nullable=False)
    author: Mapped[str | None] = mapped_column(Text)
    publisher: Mapped[str | None] = mapped_column(Text)
    published: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    language: Mapped[str | None] = mapped_column(Text)
    edition: Mapped[str | None] = mapped_column(Text)
    series: Mapped[str | None] = mapped_column(Text)
    series_number: Mapped[int | None] = mapped_column(Integer)
    total_pages: Mapped[int | None] = mapped_column(Integer)
    file_path: Mapped[str | None] = mapped_column(Text)
    tags: Mapped[list[str]] = mapped_column(
        ARRAY(Text), nullable=False, server_default="{}"
    )

    # Metadata from ebook parser
    book_metadata: Mapped[dict[str, Any] | None] = mapped_column(JSONB, name="metadata")

    created_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )

    __table_args__ = (
        Index("book_isbn_idx", "isbn"),
        Index("book_author_idx", "author"),
        Index("book_title_idx", "title"),
    )

    def as_payload(self) -> dict:
        return (self.book_metadata or {}) | {
            "id": self.id,
            "isbn": self.isbn,
            "title": self.title,
            "author": self.author,
            "publisher": self.publisher,
            "published": self.published,
            "language": self.language,
            "edition": self.edition,
            "series": self.series,
            "series_number": self.series_number,
            "total_pages": self.total_pages,
            "file_path": self.file_path,
            "tags": self.tags,
        }


class ArticleFeed(PolledSource, SyncStatusMixin, LLMKeyChoice, Base):
    __tablename__ = "article_feeds"
    # source_type key for the access-control reconciliation pipeline.
    data_source_type: ClassVar[str] = "article_feed"

    @property
    def content_owner_id(self) -> int | None:
        """User who owns content synced from this source."""
        return self.user_id

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    # Owner. Nullable for legacy rows that pre-date ownership tracking;
    # such rows are admin-only via list/get/update/delete (secure default).
    user_id: Mapped[int | None] = mapped_column(
        Integer,
        ForeignKey("users.id", ondelete="CASCADE"),
        nullable=True,
    )
    url: Mapped[str] = mapped_column(Text, nullable=False, unique=True)
    title: Mapped[str | None] = mapped_column(Text)
    description: Mapped[str | None] = mapped_column(Text)
    tags: Mapped[list[str]] = mapped_column(
        ARRAY(Text), nullable=False, server_default="{}"
    )
    ingest_delay: Mapped[int] = mapped_column(
        Integer,
        nullable=False,
        default=0,
        server_default="0",
        doc="Minutes after publication before an entry is fetched, e.g. to wait out a paywall",
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now(), onupdate=func.now()
    )

    # Access control: items inherit these unless overridden (default public for blogs)
    project_id: Mapped[int | None] = mapped_column(
        BigInteger, ForeignKey("projects.id", ondelete="SET NULL"), nullable=True
    )
    sensitivity: Mapped[str] = mapped_column(
        String(20), nullable=False, server_default="public"
    )
    config_version: Mapped[int] = mapped_column(
        Integer, nullable=False, server_default="1"
    )

    project: Mapped["Project | None"] = relationship(
        "Project", foreign_keys=[project_id]
    )
    user: Mapped["User | None"] = relationship(
        "User", foreign_keys=[user_id], backref=backref("article_feeds", passive_deletes="all")
    )

    # Add indexes
    __table_args__ = (
        CheckConstraint(
            "sensitivity IN ('public', 'basic', 'internal', 'confidential')",
            name="valid_article_feed_sensitivity",
        ),
        Index("article_feeds_active_idx", "active", "last_sync_at"),
        Index("article_feeds_tags_idx", "tags", postgresql_using="gin"),
        Index("article_feeds_project_idx", "project_id"),
        Index("article_feeds_user_idx", "user_id"),
    )


class DelayedFeedItem(Base):
    """A feed entry waiting out its feed's ingest_delay; it is fetched fresh once due."""

    __tablename__ = "delayed_feed_items"

    url: Mapped[str] = mapped_column(Text, primary_key=True)
    feed_id: Mapped[int] = mapped_column(
        BigInteger, ForeignKey("article_feeds.id", ondelete="CASCADE"), nullable=False, index=True
    )
    due_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)


def setting(type_: Any, default: Any, doc: str | None = None) -> Any:
    return mapped_column(
        type_, nullable=False, default=default, server_default=text(repr(default).lower()), doc=doc
    )


LESSWRONG = "lesswrong"


class ForumSyncConfig(PolledSource, SyncStatusMixin, Base):
    """How often and how much one forum is fetched, keyed by forum."""

    __tablename__ = "forum_sync_configs"

    forum: Mapped[str] = mapped_column(Text, primary_key=True)
    check_interval: Mapped[int] = setting(Integer, 60 * 24, "Minutes between syncs")
    last_sync_result: Mapped[dict | None] = mapped_column(JSONB)

    days_back: Mapped[int] = setting(Integer, 30, "How far back each sync lists posts")
    max_items: Mapped[int] = setting(Integer, 1000, "Most posts listed per sync")
    # Posts are listed once their karma has had time to settle.
    ingest_delay: Mapped[int] = setting(Integer, 8 * 60, "Minutes after posting before a post is listed")
    min_karma: Mapped[int] = setting(Integer, 10)
    af: Mapped[bool] = setting(Boolean, False, "Alignment Forum posts only")

    comments_enabled: Mapped[bool] = setting(Boolean, True)
    min_comment_karma: Mapped[int] = setting(Integer, 5)
    comment_recheck_divisor: Mapped[int] = setting(
        Integer, 10, "A post is rechecked for comments every age/divisor"
    )
    comment_recheck_max_days: Mapped[int] = setting(
        Integer, 30, "Longest gap between comment rechecks"
    )
    comment_max_age_days: Mapped[int] = setting(
        Integer, 365, "Posts older than this are no longer rechecked for comments"
    )
    max_comment_fetches: Mapped[int] = setting(
        Integer, 200, "Most posts whose comments are fetched per sync"
    )

    @classmethod
    def load(cls, session: Session, forum: str) -> ForumSyncConfig:
        """The forum's config, created switched off if it has none: syncing a forum is opt-in."""
        if config := session.get(cls, forum):
            return config
        config = cls(forum=forum, active=False)
        session.add(config)
        session.flush()
        return config


class EmailAccount(PolledSource, SyncStatusMixin, LLMKeyChoice, Base):
    __tablename__ = "email_accounts"
    # source_type key for the access-control reconciliation pipeline.
    data_source_type: ClassVar[str] = "email_account"

    @property
    def content_owner_id(self) -> int | None:
        """User who owns content synced from this source."""
        return self.user_id

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    user_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("users.id", ondelete="CASCADE"), nullable=False
    )
    name: Mapped[str] = mapped_column(Text, nullable=False)
    email_address: Mapped[str] = mapped_column(Text, nullable=False, unique=True)

    # Account type: 'imap' or 'gmail'
    account_type: Mapped[str] = mapped_column(
        Text, nullable=False, server_default="imap"
    )

    # IMAP fields (nullable for Gmail accounts)
    imap_server: Mapped[str | None] = mapped_column(Text, nullable=True)
    imap_port: Mapped[int | None] = mapped_column(Integer, nullable=True)
    username: Mapped[str | None] = mapped_column(Text, nullable=True)
    password_encrypted: Mapped[bytes | None] = mapped_column(LargeBinary, nullable=True)
    use_ssl: Mapped[bool | None] = mapped_column(Boolean, nullable=True)

    @property
    def password(self) -> str | None:
        """Decrypt and return the IMAP password."""
        if self.password_encrypted is None:
            return None
        return decrypt_value(self.password_encrypted)

    @password.setter
    def password(self, value: str | None) -> None:
        """Encrypt and store the IMAP password."""
        if value is None:
            self.password_encrypted = None
        else:
            self.password_encrypted = encrypt_value(value)

    # SMTP fields (optional - inferred from IMAP if not set)
    smtp_server: Mapped[str | None] = mapped_column(Text, nullable=True)
    smtp_port: Mapped[int | None] = mapped_column(Integer, nullable=True)

    # Gmail fields (nullable for IMAP accounts)
    google_account_id: Mapped[int | None] = mapped_column(
        BigInteger, ForeignKey("google_accounts.id"), nullable=True
    )

    # Common fields
    folders: Mapped[list[str]] = mapped_column(
        ARRAY(Text), nullable=False, server_default="{}"
    )
    tags: Mapped[list[str]] = mapped_column(
        ARRAY(Text), nullable=False, server_default="{}"
    )
    # Gmail ids of messages the sync fetched but did not store (a copy this
    # account already stored, password-reset mail, a worker killer), so later
    # syncs don't fetch them again. An id is dropped once its message leaves
    # the mailbox. A copy stored by another account isn't remembered, so this
    # account stores its own once that copy is gone.
    gmail_declined_ids: Mapped[list[str]] = mapped_column(
        ARRAY(Text), nullable=False, server_default="{}"
    )
    # UIDVALIDITY of each IMAP folder at its last complete delete pass. When
    # it changes, the folder's old UIDs may name other messages, so every stored
    # mail of the folder is looked up again by Message-ID.
    imap_uidvalidity: Mapped[dict[str, str]] = mapped_column(
        JSONB, nullable=False, server_default="{}"
    )
    send_enabled: Mapped[bool] = mapped_column(
        Boolean, nullable=False, server_default="false"
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now(), onupdate=func.now()
    )

    # Access control: items inherit these unless overridden
    project_id: Mapped[int | None] = mapped_column(
        BigInteger, ForeignKey("projects.id", ondelete="SET NULL"), nullable=True
    )
    sensitivity: Mapped[str] = mapped_column(
        String(20), nullable=False, server_default="basic"
    )
    config_version: Mapped[int] = mapped_column(
        Integer, nullable=False, server_default="1"
    )

    user: Mapped[User] = relationship(
        "User", foreign_keys=[user_id], backref=backref("email_accounts", passive_deletes="all")
    )
    google_account: Mapped[GoogleAccount | None] = relationship(
        "GoogleAccount", foreign_keys=[google_account_id]
    )
    messages: Mapped[list[MailMessage]] = relationship(
        "MailMessage",
        back_populates="email_account",
        cascade="all, delete-orphan",
        passive_deletes=True,
    )
    project: Mapped["Project | None"] = relationship(
        "Project", foreign_keys=[project_id]
    )

    __table_args__ = (
        CheckConstraint("account_type IN ('imap', 'gmail')"),
        CheckConstraint(
            STORABLE_SENSITIVITY_CHECK_SQL,
            name="valid_email_account_sensitivity",
        ),
        Index("email_accounts_address_idx", "email_address", unique=True),
        Index("email_accounts_active_idx", "active", "last_sync_at"),
        Index("email_accounts_tags_idx", "tags", postgresql_using="gin"),
        Index("email_accounts_type_idx", "account_type"),
        Index("email_accounts_user_idx", "user_id"),
        Index("email_accounts_project_idx", "project_id"),
    )

    @validates("smtp_port")
    def validate_smtp_port(self, key: str, value: int | None) -> int | None:
        """Validate SMTP port is in valid range if set."""
        if value is not None:
            if not (1 <= value <= 65535):
                raise ValueError(f"SMTP port must be between 1 and 65535, got {value}")
        return value

    @validates("smtp_server")
    def validate_smtp_config(self, key: str, value: str | None) -> str | None:
        """Warn if smtp_port is set without smtp_server."""
        # Note: Can't easily enforce smtp_server when port is set due to
        # validation order uncertainty. The email_sender module handles
        # runtime validation of SMTP configuration.
        return value


class GithubAccount(LLMKeyChoice, Base):
    """GitHub authentication credentials for API access."""

    __tablename__ = "github_accounts"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    user_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("users.id", ondelete="CASCADE"), nullable=False
    )
    name: Mapped[str] = mapped_column(Text, nullable=False)  # Self-attested display name

    # Login GitHub itself reports for the stored credentials. Unlike
    # ``name`` this is never taken from user input, so it is the only
    # field safe to use for identity decisions. NULL until verified.
    verified_login: Mapped[str | None] = mapped_column(Text, nullable=True)
    # GitHub's numeric id of the PAT's owner, which unlike a login is never
    # reused. NULL for App auth, which has no user, and until verified.
    verified_github_id: Mapped[int | None] = mapped_column(BigInteger, nullable=True)

    # Authentication - support both PAT and GitHub App
    auth_type: Mapped[str] = mapped_column(Text, nullable=False)  # 'pat' or 'app'

    # For Personal Access Token auth (encrypted at rest)
    access_token_encrypted: Mapped[bytes | None] = mapped_column(
        LargeBinary, nullable=True
    )

    # For GitHub App auth
    app_id: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    installation_id: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    private_key_encrypted: Mapped[bytes | None] = mapped_column(
        LargeBinary, nullable=True
    )  # PEM key

    @property
    def content_owner_id(self) -> int | None:
        """User who owns content synced from this source."""
        return self.user_id

    @property
    def access_token(self) -> str | None:
        """Decrypt and return the GitHub PAT."""
        if self.access_token_encrypted is None:
            return None
        return decrypt_value(self.access_token_encrypted)

    @access_token.setter
    def access_token(self, value: str | None) -> None:
        """Encrypt and store the GitHub PAT."""
        if value is None:
            self.access_token_encrypted = None
        else:
            self.access_token_encrypted = encrypt_value(value)

    @property
    def private_key(self) -> str | None:
        """Decrypt and return the GitHub App private key."""
        if self.private_key_encrypted is None:
            return None
        return decrypt_value(self.private_key_encrypted)

    @private_key.setter
    def private_key(self, value: str | None) -> None:
        """Encrypt and store the GitHub App private key."""
        if value is None:
            self.private_key_encrypted = None
        else:
            self.private_key_encrypted = encrypt_value(value)

    # Signs the account's webhook deliveries (X-Hub-Signature-256).
    webhook_secret_encrypted: Mapped[bytes | None] = mapped_column(
        LargeBinary, nullable=True
    )

    @property
    def webhook_secret(self) -> str | None:
        if self.webhook_secret_encrypted is None:
            return None
        return decrypt_value(self.webhook_secret_encrypted)

    @webhook_secret.setter
    def webhook_secret(self, value: str | None) -> None:
        if value is None:
            self.webhook_secret_encrypted = None
        else:
            self.webhook_secret_encrypted = encrypt_value(value)

    # Status
    active: Mapped[bool] = mapped_column(Boolean, nullable=False, server_default="true")
    last_sync_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )

    # Relationships
    user: Mapped[User] = relationship(
        "User", foreign_keys=[user_id], backref=backref("github_accounts", passive_deletes="all")
    )
    repos: Mapped[list[GithubRepo]] = relationship(
        "GithubRepo", back_populates="account", cascade="all, delete-orphan"
    )

    __table_args__ = (
        CheckConstraint("auth_type IN ('pat', 'app')"),
        Index("github_accounts_active_idx", "active", "last_sync_at"),
        Index("github_accounts_user_idx", "user_id"),
    )


# GithubRepo.content_mode: "full" stores and indexes bodies, comments and diffs;
# "metadata" stores titles, state and activity (authors, branch names, labels,
# assignees, milestone, project fields, SHAs, timestamps, review and comment ids)
# but not issue or PR text, comments, review text or code, so subscriptions still
# see every change but nothing is indexed.
CONTENT_FULL, CONTENT_METADATA = "full", "metadata"
CONTENT_MODES = (CONTENT_FULL, CONTENT_METADATA)


class GithubRepo(PolledSource, SyncStatusMixin, PushHealthMixin, Base):
    """Tracked GitHub repository configuration."""

    __tablename__ = "github_repos"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    account_id: Mapped[int] = mapped_column(
        BigInteger, ForeignKey("github_accounts.id", ondelete="CASCADE"), nullable=False
    )

    # Repository identification
    github_id: Mapped[int | None] = mapped_column(
        BigInteger, nullable=True
    )  # GitHub's numeric repo ID
    owner: Mapped[str] = mapped_column(Text, nullable=False)  # org or user
    name: Mapped[str] = mapped_column(Text, nullable=False)  # repo name

    # What to track
    track_issues: Mapped[bool] = mapped_column(
        Boolean, nullable=False, server_default="true"
    )
    track_prs: Mapped[bool] = mapped_column(
        Boolean, nullable=False, server_default="true"
    )
    track_comments: Mapped[bool] = mapped_column(
        Boolean, nullable=False, server_default="true"
    )
    track_project_fields: Mapped[bool] = mapped_column(
        Boolean, nullable=False, server_default="true"
    )
    # How much of each item is stored (CONTENT_FULL or CONTENT_METADATA); a
    # change applies to what syncs store from then on.
    content_mode: Mapped[str] = mapped_column(
        Text, nullable=False, default=CONTENT_FULL, server_default=CONTENT_FULL
    )

    # Filtering
    labels_filter: Mapped[list[str]] = mapped_column(
        ARRAY(Text), nullable=False, server_default="{}"
    )  # Empty = all labels
    state_filter: Mapped[str | None] = mapped_column(
        Text, nullable=True
    )  # 'open', 'closed', or None for all

    # Tags to apply to all items from this repo
    tags: Mapped[list[str]] = mapped_column(
        ARRAY(Text), nullable=False, server_default="{}"
    )

    # Full sync interval for catching project field changes (minutes, 0 = disabled)
    full_sync_interval: Mapped[int] = mapped_column(
        Integer, nullable=False, server_default="1440"
    )  # Daily
    last_full_sync_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    # Items GitHub updated since then may be stored without fields it withheld;
    # the first sync that gets every field re-fetches them and clears it.
    incomplete_since: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    # Whether sync_error is only some data GitHub refused, with items still synced.
    sync_incomplete: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default="false"
    )
    # When a signed webhook delivery for this repo last arrived.
    last_event_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    # Outcome of the last attempt to install our webhook (see ensure_github_webhooks).
    webhook_status: Mapped[str | None] = mapped_column(Text, nullable=True)
    webhook_checked_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )

    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )

    # Relationships
    account: Mapped[GithubAccount] = relationship(
        "GithubAccount", back_populates="repos"
    )

    __table_args__ = (
        # Global uniqueness on repo (case-insensitive)
        # A repo should only be tracked once regardless of account
        # Functional index: CREATE UNIQUE INDEX unique_github_repo_owner_name
        #   ON github_repos (LOWER(owner), LOWER(name))
        Index("github_repos_active_idx", "active", "last_sync_at"),
        Index("github_repos_owner_name_idx", "owner", "name"),
        CheckConstraint(
            "content_mode IN ({})".format(", ".join(f"'{m}'" for m in CONTENT_MODES)),
            name="github_repos_content_mode_check",
        ),
    )

    @property
    def repo_path(self) -> str:
        return f"{self.owner}/{self.name}"

    def record_sync(self, error: BaseException | str | None, partial: bool = False) -> None:
        super().record_sync(error)
        self.sync_incomplete = partial and error is not None

    @property
    def stores_content(self) -> bool:
        return self.content_mode == CONTENT_FULL

    @property
    def content_owner_id(self) -> int | None:
        """User who owns content synced from this source."""
        return self.account.user_id

    @property
    def llm_key_holder(self) -> GithubAccount:
        return self.account


class Project(Base):
    """Project for access control and tracking (backed by GitHub milestones).

    Projects are the central entity for access control. Each project has:
    - Collaborators with roles (contributor, manager, admin)
    - Optional parent for hierarchical organization
    - Link to GitHub milestone for sync
    """

    __tablename__ = "projects"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    # repo_id is nullable to support standalone projects (not backed by GitHub)
    repo_id: Mapped[int | None] = mapped_column(
        BigInteger, ForeignKey("github_repos.id", ondelete="CASCADE"), nullable=True
    )

    # GitHub identifiers (nullable for standalone projects)
    github_id: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    number: Mapped[int | None] = mapped_column(Integer, nullable=True)

    # Data
    title: Mapped[str] = mapped_column(Text, nullable=False)
    description: Mapped[str | None] = mapped_column(Text, nullable=True)
    state: Mapped[str] = mapped_column(Text, nullable=False)  # 'open' or 'closed'
    due_on: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    doc_url: Mapped[str | None] = mapped_column(Text, nullable=True)

    # Hierarchical projects
    parent_id: Mapped[int | None] = mapped_column(
        BigInteger, ForeignKey("projects.id", ondelete="SET NULL"), nullable=True
    )
    parent: Mapped["Project | None"] = relationship(
        "Project", remote_side="Project.id", backref="children"
    )

    # Project owner (person responsible for this project)
    owner_id: Mapped[int | None] = mapped_column(
        BigInteger, ForeignKey("people.id", ondelete="SET NULL"), nullable=True
    )
    owner: Mapped["Person | None"] = relationship("Person", foreign_keys=[owner_id])

    # Timestamps from GitHub
    github_created_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    github_updated_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    closed_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )

    # Local timestamps
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )

    # Relationships
    repo: Mapped[GithubRepo | None] = relationship(
        "GithubRepo", backref=backref("milestones", passive_deletes=True)
    )
    # foreign_keys needed because SourceItem.project_id also references projects
    items: Mapped[list[GithubItem]] = relationship(
        "GithubItem",
        back_populates="milestone_rel",
        foreign_keys="[GithubItem.milestone_id]",
    )
    # Teams assigned to this project (for access control)
    teams: Mapped[list["Team"]] = relationship(
        "Team", secondary="project_teams", back_populates="projects"
    )

    __table_args__ = (
        # Partial unique index for GitHub-synced projects (repo_id IS NOT NULL)
        # Standalone projects don't need this constraint
        Index(
            "unique_github_milestone_per_repo",
            "repo_id",
            "number",
            unique=True,
            postgresql_where=text("repo_id IS NOT NULL"),
        ),
        Index("projects_repo_idx", "repo_id"),
        Index("projects_due_idx", "due_on"),
        Index("projects_parent_idx", "parent_id"),
        Index("projects_owner_idx", "owner_id"),
        CheckConstraint("id != parent_id", name="ck_milestone_not_self_parent"),
    )

    @hybrid_property
    def slug(self) -> str | None:
        """Project slug in format owner/repo:number."""
        if self.repo is None:
            return None
        return f"{self.repo.owner}/{self.repo.name}:{self.number}"


class GithubUser(Base):
    """GitHub user account linked to a Person."""

    __tablename__ = "github_users"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)  # GitHub user ID
    username: Mapped[str] = mapped_column(String(100), unique=True, nullable=False)
    display_name: Mapped[str | None] = mapped_column(String(255), nullable=True)
    avatar_url: Mapped[str | None] = mapped_column(Text, nullable=True)
    email: Mapped[str | None] = mapped_column(String(255), nullable=True)

    # Link to Person
    person_id: Mapped[int | None] = mapped_column(
        BigInteger, ForeignKey("people.id", ondelete="SET NULL"), nullable=True
    )
    person: Mapped["Person | None"] = relationship(
        "Person", back_populates="github_accounts"
    )
    # Whether the link came from the account itself (ingest made the Person for
    # this id), not from a login someone typed into a Person's contact_info.
    # Only such a link lets a verified GitHub id prove the Person.
    linked_by_id: Mapped[bool] = mapped_column(
        Boolean, nullable=False, server_default=text("false"), default=False
    )

    # Timestamps
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )

    __table_args__ = (
        Index("github_users_username_idx", "username"),
        Index("github_users_person_idx", "person_id"),
    )

    def __repr__(self) -> str:
        return f"<GithubUser(id={self.id}, username={self.username!r})>"


class GithubProject(Base):
    """GitHub Project (v2) for tracking work across repos."""

    __tablename__ = "github_projects"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    account_id: Mapped[int] = mapped_column(
        BigInteger, ForeignKey("github_accounts.id", ondelete="CASCADE"), nullable=False
    )

    # GitHub identifiers
    node_id: Mapped[str] = mapped_column(Text, nullable=False)  # GraphQL node ID
    number: Mapped[int] = mapped_column(
        Integer, nullable=False
    )  # Project number (shown in URL)

    # Owner info
    owner_type: Mapped[str] = mapped_column(
        Text, nullable=False
    )  # 'organization' or 'user'
    owner_login: Mapped[str] = mapped_column(Text, nullable=False)  # org or user name

    # Project data
    title: Mapped[str] = mapped_column(Text, nullable=False)
    short_description: Mapped[str | None] = mapped_column(Text, nullable=True)
    readme: Mapped[str | None] = mapped_column(Text, nullable=True)
    url: Mapped[str] = mapped_column(Text, nullable=False)

    # Status
    public: Mapped[bool] = mapped_column(
        Boolean, nullable=False, server_default="false"
    )
    closed: Mapped[bool] = mapped_column(
        Boolean, nullable=False, server_default="false"
    )

    # Field definitions stored as JSONB
    # Format: [{"id": "...", "name": "Status", "data_type": "SINGLE_SELECT", "options": {...}}]
    fields: Mapped[list[dict[str, Any]]] = mapped_column(
        JSONB, nullable=False, server_default="[]"
    )

    # Stats
    items_total_count: Mapped[int] = mapped_column(
        Integer, nullable=False, server_default="0"
    )

    # Timestamps from GitHub
    github_created_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    github_updated_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )

    # Local timestamps
    last_sync_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )

    # Relationships
    account: Mapped[GithubAccount] = relationship(
        "GithubAccount", backref=backref("projects", passive_deletes=True)
    )

    __table_args__ = (
        UniqueConstraint(
            "account_id", "owner_login", "number", name="unique_project_per_account"
        ),
        Index("github_projects_owner_idx", "owner_login", "number"),
        Index("github_projects_title_idx", "title"),
    )

    def as_payload(self) -> dict:
        """Serialize for API response."""
        return {
            "id": self.id,
            "account_id": self.account_id,
            "node_id": self.node_id,
            "number": self.number,
            "owner_type": self.owner_type,
            "owner_login": self.owner_login,
            "title": self.title,
            "short_description": self.short_description,
            "readme": self.readme,
            "url": self.url,
            "public": self.public,
            "closed": self.closed,
            "fields": self.fields,
            "items_total_count": self.items_total_count,
            "created_at": self.created_at.isoformat() if self.created_at else None,
            "github_created_at": (
                self.github_created_at.isoformat() if self.github_created_at else None
            ),
            "github_updated_at": (
                self.github_updated_at.isoformat() if self.github_updated_at else None
            ),
            "last_sync_at": self.last_sync_at.isoformat()
            if self.last_sync_at
            else None,
        }


class GoogleOAuthConfig(Base):
    """OAuth client configuration for Google APIs (from credentials JSON)."""

    __tablename__ = "google_oauth_config"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    name: Mapped[str] = mapped_column(
        Text, nullable=False, unique=True, default="default"
    )
    client_id: Mapped[str] = mapped_column(Text, nullable=False)
    client_secret_encrypted: Mapped[bytes | None] = mapped_column(
        LargeBinary, nullable=True
    )
    project_id: Mapped[str | None] = mapped_column(Text, nullable=True)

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

    auth_uri: Mapped[str] = mapped_column(
        Text, nullable=False, server_default="https://accounts.google.com/o/oauth2/auth"
    )
    token_uri: Mapped[str] = mapped_column(
        Text, nullable=False, server_default="https://oauth2.googleapis.com/token"
    )
    redirect_uris: Mapped[list[str]] = mapped_column(
        ARRAY(Text), nullable=False, server_default="{}"
    )
    javascript_origins: Mapped[list[str]] = mapped_column(
        ARRAY(Text), nullable=False, server_default="{}"
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
        onupdate=func.now(),
    )

    @classmethod
    def from_json(cls, json_data: dict, name: str = "default") -> GoogleOAuthConfig:
        """Create from Google credentials JSON file content."""
        # Handle both "web" and "installed" credential types
        creds = json_data.get("web") or json_data.get("installed") or json_data
        return cls(
            name=name,
            client_id=creds["client_id"],
            client_secret=creds["client_secret"],
            project_id=creds.get("project_id"),
            auth_uri=creds.get("auth_uri", "https://accounts.google.com/o/oauth2/auth"),
            token_uri=creds.get("token_uri", "https://oauth2.googleapis.com/token"),
            redirect_uris=creds.get("redirect_uris", []),
            javascript_origins=creds.get("javascript_origins", []),
        )

    def to_client_config(self) -> dict:
        """Convert to format expected by google_auth_oauthlib.flow.Flow."""
        return {
            "web": {
                "client_id": self.client_id,
                "client_secret": self.client_secret,
                "project_id": self.project_id,
                "auth_uri": self.auth_uri,
                "token_uri": self.token_uri,
                "redirect_uris": list(self.redirect_uris or []),
            }
        }


class GoogleAccount(SyncStatusMixin, Base):
    """Google authentication credentials for Drive API access."""

    __tablename__ = "google_accounts"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    user_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("users.id", ondelete="CASCADE"), nullable=False
    )
    name: Mapped[str] = mapped_column(Text, nullable=False)  # Display name
    email: Mapped[str] = mapped_column(
        Text, nullable=False, unique=True
    )  # Google account email
    # Whether Google's userinfo says it verified ``email``; only then is it proof of identity.
    email_verified: Mapped[bool] = mapped_column(
        Boolean, nullable=False, server_default=text("false"), default=False
    )

    # OAuth2 tokens (encrypted at rest)
    access_token_encrypted: Mapped[bytes | None] = mapped_column(
        LargeBinary, nullable=True
    )
    refresh_token_encrypted: Mapped[bytes | None] = mapped_column(
        LargeBinary, nullable=True
    )
    token_expires_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )

    @property
    def access_token(self) -> str | None:
        if self.access_token_encrypted is None:
            return None
        return decrypt_value(self.access_token_encrypted)

    @access_token.setter
    def access_token(self, value: str | None) -> None:
        if value is None:
            self.access_token_encrypted = None
        else:
            self.access_token_encrypted = encrypt_value(value)

    @property
    def refresh_token(self) -> str | None:
        if self.refresh_token_encrypted is None:
            return None
        return decrypt_value(self.refresh_token_encrypted)

    @refresh_token.setter
    def refresh_token(self, value: str | None) -> None:
        if value is None:
            self.refresh_token_encrypted = None
        else:
            self.refresh_token_encrypted = encrypt_value(value)

    # Scopes granted
    scopes: Mapped[list[str]] = mapped_column(
        ARRAY(Text), nullable=False, server_default="{}"
    )

    # Status
    active: Mapped[bool] = mapped_column(Boolean, nullable=False, server_default="true")
    last_sync_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )

    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )

    # Relationships
    user: Mapped[User] = relationship(
        "User", foreign_keys=[user_id], backref=backref("google_accounts", passive_deletes="all")
    )
    folders: Mapped[list[GoogleFolder]] = relationship(
        "GoogleFolder", back_populates="account", cascade="all, delete-orphan"
    )

    __table_args__ = (
        Index("google_accounts_active_idx", "active", "last_sync_at"),
        Index("google_accounts_email_idx", "email"),
        Index("google_accounts_user_idx", "user_id"),
    )


class GoogleFolder(PolledSource, SyncStatusMixin, LLMKeyChoice, Base):
    """Tracked Google Drive folder configuration."""

    __tablename__ = "google_folders"
    # source_type key for the access-control reconciliation pipeline.
    data_source_type: ClassVar[str] = "google_folder"

    @property
    def content_owner_id(self) -> int | None:
        """User who owns content synced from this source."""
        return self.account.user_id

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    account_id: Mapped[int] = mapped_column(
        BigInteger, ForeignKey("google_accounts.id", ondelete="CASCADE"), nullable=False
    )

    # Folder identification
    folder_id: Mapped[str] = mapped_column(
        Text, nullable=False
    )  # Google Drive folder ID
    folder_name: Mapped[str] = mapped_column(Text, nullable=False)  # Display name
    folder_path: Mapped[str | None] = mapped_column(
        Text, nullable=True
    )  # Full path for display

    # Sync options
    recursive: Mapped[bool] = mapped_column(
        Boolean, nullable=False, server_default="true"
    )  # Include subfolders
    include_shared: Mapped[bool] = mapped_column(
        Boolean, nullable=False, server_default="false"
    )  # Include shared files

    # File type filters (empty = all text documents)
    mime_type_filter: Mapped[list[str]] = mapped_column(
        ARRAY(Text), nullable=False, server_default="{}"
    )

    # Excluded subfolder IDs (skip these when syncing recursively)
    exclude_folder_ids: Mapped[list[str]] = mapped_column(
        ARRAY(Text), nullable=False, server_default="{}"
    )

    # Tags to apply to all documents from this folder
    tags: Mapped[list[str]] = mapped_column(
        ARRAY(Text), nullable=False, server_default="{}"
    )

    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now(), onupdate=func.now()
    )

    # Access control: items inherit these unless overridden
    project_id: Mapped[int | None] = mapped_column(
        BigInteger, ForeignKey("projects.id", ondelete="SET NULL"), nullable=True
    )
    sensitivity: Mapped[str] = mapped_column(
        String(20), nullable=False, server_default="basic"
    )
    config_version: Mapped[int] = mapped_column(
        Integer, nullable=False, server_default="1"
    )

    # Relationships
    account: Mapped[GoogleAccount] = relationship(
        "GoogleAccount", back_populates="folders"
    )
    project: Mapped["Project | None"] = relationship(
        "Project", foreign_keys=[project_id]
    )

    __table_args__ = (
        CheckConstraint(
            "sensitivity IN ('public', 'basic', 'internal', 'confidential')",
            name="valid_google_folder_sensitivity",
        ),
        UniqueConstraint("account_id", "folder_id", name="unique_folder_per_account"),
        Index("google_folders_active_idx", "active", "last_sync_at"),
        Index("google_folders_project_idx", "project_id"),
    )


class CalendarAccount(PolledSource, SyncStatusMixin, LLMKeyChoice, Base):
    """Calendar source for syncing events (CalDAV, Google Calendar, etc.)."""

    __tablename__ = "calendar_accounts"
    # source_type key for the access-control reconciliation pipeline.
    data_source_type: ClassVar[str] = "calendar_account"

    @property
    def content_owner_id(self) -> int | None:
        """User who owns content synced from this source."""
        return self.user_id

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    # Owner. Nullable only because a backfill migration cannot infer the owner
    # for legacy CalDAV rows (no google_account link). The API always sets this
    # on creation, and get_user_account(...) gates access to NULL-owner rows
    # to admins only — keeping the secure default until an admin reassigns.
    user_id: Mapped[int | None] = mapped_column(
        Integer, ForeignKey("users.id", ondelete="CASCADE"), nullable=True
    )
    name: Mapped[str] = mapped_column(Text, nullable=False)  # Display name

    # Calendar type
    calendar_type: Mapped[str] = mapped_column(
        Text, nullable=False
    )  # 'caldav', 'google'

    # For CalDAV (Radicale, etc.)
    caldav_url: Mapped[str | None] = mapped_column(
        Text, nullable=True
    )  # CalDAV server URL
    caldav_username: Mapped[str | None] = mapped_column(Text, nullable=True)
    caldav_password_encrypted: Mapped[bytes | None] = mapped_column(
        LargeBinary, nullable=True
    )

    @property
    def caldav_password(self) -> str | None:
        """Decrypt and return the CalDAV password."""
        if self.caldav_password_encrypted is None:
            return None
        return decrypt_value(self.caldav_password_encrypted)

    @caldav_password.setter
    def caldav_password(self, value: str | None) -> None:
        """Encrypt and store the CalDAV password."""
        if value is None:
            self.caldav_password_encrypted = None
        else:
            self.caldav_password_encrypted = encrypt_value(value)

    # For Google Calendar - link to existing GoogleAccount
    google_account_id: Mapped[int | None] = mapped_column(
        BigInteger, ForeignKey("google_accounts.id", ondelete="SET NULL"), nullable=True
    )

    # Which calendars to sync (empty = all)
    calendar_ids: Mapped[list[str]] = mapped_column(
        ARRAY(Text), nullable=False, server_default="{}"
    )

    # Tags to apply to all events from this account
    tags: Mapped[list[str]] = mapped_column(
        ARRAY(Text), nullable=False, server_default="{}"
    )

    # Sync configuration
    check_interval: Mapped[int] = mapped_column(
        Integer, nullable=False, default=15, server_default="15", doc="Minutes between syncs"
    )
    days_back: Mapped[int] = mapped_column(Integer, nullable=False, server_default="30")
    sync_future_days: Mapped[int] = mapped_column(
        Integer, nullable=False, server_default="90"
    )  # How far ahead
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now(), onupdate=func.now()
    )

    # Access control: items inherit these unless overridden
    project_id: Mapped[int | None] = mapped_column(
        BigInteger, ForeignKey("projects.id", ondelete="SET NULL"), nullable=True
    )
    sensitivity: Mapped[str] = mapped_column(
        String(20), nullable=False, server_default="basic"
    )
    config_version: Mapped[int] = mapped_column(
        Integer, nullable=False, server_default="1"
    )

    # Relationships
    user: Mapped["User | None"] = relationship(
        "User", foreign_keys=[user_id], backref=backref("calendar_accounts", passive_deletes="all")
    )
    google_account: Mapped[GoogleAccount | None] = relationship(
        "GoogleAccount", foreign_keys=[google_account_id]
    )
    project: Mapped["Project | None"] = relationship(
        "Project", foreign_keys=[project_id]
    )

    __table_args__ = (
        CheckConstraint("calendar_type IN ('caldav', 'google')"),
        CheckConstraint(
            "sensitivity IN ('public', 'basic', 'internal', 'confidential')",
            name="valid_calendar_account_sensitivity",
        ),
        Index("calendar_accounts_active_idx", "active", "last_sync_at"),
        Index("calendar_accounts_type_idx", "calendar_type"),
        Index("calendar_accounts_project_idx", "project_id"),
        Index("calendar_accounts_user_idx", "user_id"),
    )


# The people a transcript account makes action item tasks for.
transcript_account_task_people = Table(
    "transcript_account_task_people",
    Base.metadata,
    Column(
        "transcript_account_id",
        BigInteger,
        ForeignKey("transcript_accounts.id", ondelete="CASCADE"),
        primary_key=True,
    ),
    Column(
        "person_id",
        BigInteger,
        ForeignKey("people.id", ondelete="CASCADE"),
        primary_key=True,
    ),
    Index("transcript_account_task_people_person_idx", "person_id"),
)


class TranscriptAccount(SyncStatusMixin, LLMKeyChoice, Base):
    """A meeting-transcript provider account (Fireflies, Granola, Otter, ...).

    Stores per-user credentials and sync state for transcript ingestion.
    Polling providers drive the periodic poll in workers/tasks/transcripts.py;
    any account with a webhook secret also accepts pushes at
    /transcripts/ingest/{id}. Both produce Meeting source items via the
    process_meeting pipeline.
    """

    __tablename__ = "transcript_accounts"
    # source_type key for the access-control reconciliation pipeline.
    data_source_type: ClassVar[str] = "transcript_account"

    @property
    def content_owner_id(self) -> int | None:
        """User who owns content synced from this source."""
        return self.user_id

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    user_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("users.id", ondelete="CASCADE"), nullable=False
    )
    name: Mapped[str] = mapped_column(Text, nullable=False)
    provider: Mapped[str] = mapped_column(Text, nullable=False)

    # NULL for push-only providers, which never call the provider's API.
    api_key_encrypted: Mapped[bytes | None] = mapped_column(LargeBinary, nullable=True)
    # Authenticates pushes to /transcripts/ingest/{id}.
    webhook_secret_encrypted: Mapped[bytes | None] = mapped_column(
        LargeBinary, nullable=True
    )

    @property
    def api_key(self) -> str | None:
        if self.api_key_encrypted is None:
            return None
        return decrypt_value(self.api_key_encrypted)

    @api_key.setter
    def api_key(self, value: str) -> None:
        self.api_key_encrypted = encrypt_value(value)

    @property
    def webhook_secret(self) -> str | None:
        if self.webhook_secret_encrypted is None:
            return None
        return decrypt_value(self.webhook_secret_encrypted)

    @webhook_secret.setter
    def webhook_secret(self, value: str | None) -> None:
        if value is None:
            self.webhook_secret_encrypted = None
        else:
            self.webhook_secret_encrypted = encrypt_value(value)

    sync_state: Mapped[dict[str, Any]] = mapped_column(
        JSONB, nullable=False, server_default="{}"
    )
    tags: Mapped[list[str]] = mapped_column(
        ARRAY(Text), nullable=False, server_default="{}"
    )

    last_sync_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    active: Mapped[bool] = mapped_column(Boolean, nullable=False, server_default="true")
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now(), onupdate=func.now()
    )

    project_id: Mapped[int | None] = mapped_column(
        BigInteger, ForeignKey("projects.id", ondelete="SET NULL"), nullable=True
    )
    sensitivity: Mapped[str] = mapped_column(
        String(20), nullable=False, server_default="basic"
    )
    config_version: Mapped[int] = mapped_column(
        Integer, nullable=False, server_default="1"
    )
    # Whether action items in this account's meetings become Tasks.
    create_tasks: Mapped[bool] = mapped_column(
        Boolean, nullable=False, server_default=text("true")
    )

    user: Mapped[User] = relationship(
        "User", foreign_keys=[user_id], backref=backref("transcript_accounts", passive_deletes="all")
    )
    # When set, only action items assigned to one of these people become Tasks.
    task_people: Mapped[list[Person]] = relationship(
        "Person", secondary=transcript_account_task_people, order_by="Person.display_name"
    )
    project: Mapped["Project | None"] = relationship(
        "Project", foreign_keys=[project_id]
    )

    # NOTE: provider validation is enforced at sync time via the PROVIDERS
    # dispatch dict in workers/tasks/transcripts.py (asserted to match the
    # canonical memory.common.transcripts.SUPPORTED_PROVIDERS) rather than
    # a DB-level CHECK constraint. Adding a new provider only requires
    # updating those two, not a schema migration.
    __table_args__ = (
        CheckConstraint(
            "sensitivity IN ('public', 'basic', 'internal', 'confidential')",
            name="valid_transcript_account_sensitivity",
        ),
        UniqueConstraint(
            "user_id", "provider", "name", name="unique_transcript_account_per_user"
        ),
        Index("transcript_accounts_user_idx", "user_id"),
        Index("transcript_accounts_active_idx", "active", "last_sync_at"),
        Index("transcript_accounts_provider_idx", "provider"),
        Index("transcript_accounts_project_idx", "project_id"),
        Index("transcript_accounts_tags_idx", "tags", postgresql_using="gin"),
    )


class Person(Base):
    """A person you know or want to track.

    This is a thin identity record - actual information about the person
    is stored in PersonTidbit records which extend SourceItem.
    """

    __tablename__ = "people"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    identifier: Mapped[str] = mapped_column(
        Text, unique=True, nullable=False, index=True
    )
    display_name: Mapped[str] = mapped_column(Text, nullable=False)
    aliases: Mapped[list[str]] = mapped_column(
        ARRAY(Text), server_default="{}", nullable=False
    )
    contact_info: Mapped[dict[str, Any]] = mapped_column(
        JSONB, server_default="{}", nullable=False
    )

    # Optional link to system user account
    user_id: Mapped[int | None] = mapped_column(
        BigInteger, ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
    user: Mapped["User | None"] = relationship(
        "User", back_populates="person", foreign_keys=[user_id]
    )

    # Who made the record; NULL for ingest and records that predate the column.
    creator_id: Mapped[int | None] = mapped_column(
        BigInteger, ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
    creator: Mapped["User | None"] = relationship("User", foreign_keys=[creator_id])
    # Whether ingest or an admin made it, fixed at insert so deleting the
    # creator or changing their scopes later doesn't change it. Only these
    # Persons are trusted to match a new user's email: a non-admin could plant
    # one with someone else's.
    creator_trusted: Mapped[bool] = mapped_column(
        Boolean, nullable=False, server_default=text("true")
    )

    # Timestamps
    created_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )
    updated_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now()
    )

    # Relationship to linked Discord accounts
    discord_accounts: Mapped[list["DiscordUser"]] = relationship(
        "DiscordUser", back_populates="person"
    )

    # Relationship to linked GitHub accounts
    github_accounts: Mapped[list["GithubUser"]] = relationship(
        "GithubUser", back_populates="person"
    )

    # Teams this person belongs to
    teams: Mapped[list["Team"]] = relationship(
        "Team", secondary="team_members", back_populates="members"
    )

    # Contributor status/tier
    contributor_status: Mapped[str] = mapped_column(
        String(50), nullable=False, server_default="contractor"
    )

    # Tidbits of information about this person
    tidbits: Mapped[list["PersonTidbit"]] = relationship(
        "PersonTidbit", back_populates="person", cascade="all, delete-orphan"
    )

    # Note: Slack user data is stored in contact_info["slack"] as:
    # {"<workspace_id>": {"user_id": "U123", "username": "...", "display_name": "..."}}
    # This avoids a separate table since Slack IDs are workspace-specific

    __table_args__ = (
        Index("person_identifier_idx", "identifier"),
        Index("person_display_name_idx", "display_name"),
        Index("person_aliases_idx", "aliases", postgresql_using="gin"),
        Index(
            "person_user_idx",
            "user_id",
            unique=True,
            postgresql_where=text("user_id IS NOT NULL"),
        ),
    )

    @property
    def display_contents(self) -> dict:
        result = {
            "identifier": self.identifier,
            "display_name": self.display_name,
            "aliases": self.aliases,
            "contact_info": self.contact_info,
        }
        if self.user_id:
            result["user_id"] = self.user_id
            if self.user:
                result["user_email"] = self.user.email
                result["user_name"] = self.user.name
        return result


@event.listens_for(Person, "before_insert")
def snapshot_creator_trust(mapper, connection, target: Person) -> None:
    scopes = (
        connection.scalar(
            text("SELECT scopes FROM users WHERE id = :id"), {"id": target.creator_id}
        )
        if target.creator_id is not None
        else None
    )
    target.creator_trusted = target.creator_id is None or SCOPE_ADMIN in (scopes or [])


# ============== Team Model ==============


# Junction table for team members
team_members = Table(
    "team_members",
    Base.metadata,
    Column(
        "team_id",
        BigInteger,
        ForeignKey("teams.id", ondelete="CASCADE"),
        primary_key=True,
    ),
    Column(
        "person_id",
        BigInteger,
        ForeignKey("people.id", ondelete="CASCADE"),
        primary_key=True,
    ),
    Column("role", String(50), nullable=False, server_default="member"),
    Column("added_at", DateTime(timezone=True), server_default=func.now()),
    CheckConstraint(
        "role IN ('member', 'lead', 'admin')", name="valid_team_member_role"
    ),
    Index("team_members_team_idx", "team_id"),
    Index("team_members_person_idx", "person_id"),
)


# Junction table for project-team assignments
project_teams = Table(
    "project_teams",
    Base.metadata,
    Column(
        "project_id",
        BigInteger,
        ForeignKey("projects.id", ondelete="CASCADE"),
        primary_key=True,
    ),
    Column(
        "team_id",
        BigInteger,
        ForeignKey("teams.id", ondelete="CASCADE"),
        primary_key=True,
    ),
    Column("assigned_at", DateTime(timezone=True), server_default=func.now()),
    Index("project_teams_project_idx", "project_id"),
    Index("project_teams_team_idx", "team_id"),
)


class Team(Base):
    """A team of people for access control and organization.

    Teams are flat (no hierarchy). A person can access a project if they are
    in ANY of the project's assigned teams.
    """

    __tablename__ = "teams"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    name: Mapped[str] = mapped_column(Text, nullable=False)
    slug: Mapped[str] = mapped_column(Text, unique=True, nullable=False)
    description: Mapped[str | None] = mapped_column(Text, nullable=True)

    # Team owner (person responsible for this team)
    owner_id: Mapped[int | None] = mapped_column(
        BigInteger, ForeignKey("people.id", ondelete="SET NULL"), nullable=True
    )
    owner: Mapped["Person | None"] = relationship("Person", foreign_keys=[owner_id])

    # Categorization via tags (for queries like "all engineering teams")
    tags: Mapped[list[str]] = mapped_column(
        ARRAY(Text), server_default="{}", nullable=False
    )

    # Lifecycle
    is_active: Mapped[bool] = mapped_column(
        Boolean, nullable=False, server_default="true"
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    archived_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )

    # Relationships
    members: Mapped[list["Person"]] = relationship(
        "Person", secondary=team_members, back_populates="teams"
    )
    projects: Mapped[list["Project"]] = relationship(
        "Project", secondary=project_teams, back_populates="teams"
    )

    __table_args__ = (
        Index("teams_slug_idx", "slug"),
        Index("teams_tags_idx", "tags", postgresql_using="gin"),
        Index("teams_is_active_idx", "is_active"),
        Index("teams_owner_idx", "owner_id"),
    )

    @property
    def display_contents(self) -> dict:
        result = {
            "id": self.id,
            "name": self.name,
            "slug": self.slug,
            "description": self.description,
            "owner_id": self.owner_id,
            "tags": self.tags,
            "member_count": len(self.members) if self.members else 0,
            "is_active": self.is_active,
        }
        if self.owner:
            result["owner"] = self.owner.identifier
        return result
