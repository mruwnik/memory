"""GitHub <-> Project sync helpers (refresh state, push due dates)."""

import logging
from datetime import datetime, timezone
from typing import Any

from memory.common.db.models import Project
from memory.common.db.models.sources import GithubAccount, GithubRepo
from memory.common.github import GithubClient, GithubMilestoneData
from memory.common.project.client import account_client
from memory.common.project.errors import (
    GithubMilestoneSyncError,
    MilestoneMissingError,
    ProjectStateInconsistentError,
    RepoArchivedError,
    RepoMissingError,
)


logger = logging.getLogger(__name__)


def mark_repo_inactive(session: Any, repo: GithubRepo) -> None:
    """Persist `repo.active = False` in its own commit.

    Used by callers that want the deactivation to survive even when the
    larger operation returns an error. Kept separate from
    `refresh_from_github` so the refresh can stay mutate-only and let the
    caller control commit boundaries.
    """
    repo.active = False
    session.commit()


def fetch_github_state(
    client: GithubClient, owner: str, name: str, number: int | None
) -> tuple[dict[str, Any] | None, GithubMilestoneData | None]:
    """GitHub's view of a repo and, for a milestone project (``number``), its
    milestone. Network only, so callers can run it with no transaction open."""
    repo_data = client.get_repo(owner, name)
    if repo_data is None or repo_data.get("archived", False) or number is None:
        return repo_data, None
    return repo_data, client.fetch_milestone(owner, name, number)


def apply_github_state(
    project: Project,
    repo_data: dict[str, Any] | None,
    milestone_data: GithubMilestoneData | None,
) -> None:
    """Overlay what `fetch_github_state` returned onto a GitHub-backed project.

    Mutate-only: this function does NOT commit. The caller decides whether
    to commit the overlay (success) or roll back (error). The repo
    deactivation side effect for archived repos is also left
    uncommitted — callers that want it to persist across an error return
    must invoke `mark_repo_inactive` explicitly before commit.

    Side effects (in-memory only):
        - Sets repo.active = False if repo is archived on GitHub. A repo GitHub
          doesn't find stays active: lost access looks just like deletion.
        - Updates project title/description/state/due_on/timestamps for milestones.

    Raises:
        ProjectStateInconsistentError: project has repo_id but no repo row.
        RepoMissingError: GitHub doesn't find the repo.
        RepoArchivedError: repo is archived on GitHub.
        MilestoneMissingError: milestone has been deleted on GitHub.
    """
    repo = project.repo
    if repo is None:
        raise ProjectStateInconsistentError()
    if repo_data is None:
        raise RepoMissingError(repo.owner, repo.name)
    if repo_data.get("archived", False):
        repo.active = False
        raise RepoArchivedError(repo.owner, repo.name)

    if project.number is None:
        # Repo-level project: nothing milestone-shaped to refresh
        return
    if milestone_data is None:
        raise MilestoneMissingError(repo.owner, repo.name, project.number)

    project.title = milestone_data["title"]
    project.description = milestone_data["description"]
    project.state = milestone_data["state"]
    project.due_on = milestone_data["due_on"]
    project.github_created_at = milestone_data["github_created_at"]
    project.github_updated_at = milestone_data["github_updated_at"]
    project.closed_at = milestone_data["closed_at"]


def refresh_from_github(
    session: Any,
    client: GithubClient,
    project: Project,
) -> None:
    """Pull live state from GitHub and overlay it onto a GitHub-backed project:
    `fetch_github_state` then `apply_github_state`, inside the caller's transaction."""
    repo = project.repo
    if repo is None:
        raise ProjectStateInconsistentError()
    apply_github_state(project, *fetch_github_state(client, repo.owner, repo.name, project.number))


def sync_milestone_due_date(
    account: GithubAccount | None,
    owner: str,
    name: str,
    number: int,
    new_due_on: datetime | None,
) -> None:
    """Set a GitHub milestone's due date, or clear it with None.

    Network only, and it writes nothing locally: call it before committing the
    local change, so a refusal leaves the database as it was. Whether a
    transaction is open meanwhile is the caller's choice.

    Raises:
        GithubMilestoneSyncError: if GitHub rejects the update.
    """
    if account is None:
        logger.warning("Cannot sync due_on to GitHub: repo %s/%s has no associated account", owner, name)
        return

    # GitHub keeps only the day as seen in Pacific time, where midnight UTC is
    # the day before; noon UTC is the same day from UTC-12 to UTC+11.
    github_due_on: str | None = None
    if new_due_on is not None:
        github_due_on = new_due_on.astimezone(timezone.utc).strftime("%Y-%m-%dT12:00:00Z")

    try:
        result = account_client(account).update_milestone(
            owner=owner,
            repo=name,
            milestone_number=number,
            due_on=github_due_on,
        )
    except Exception as e:
        logger.exception("Failed to sync due date to GitHub")
        raise GithubMilestoneSyncError(f"Failed to sync due date to GitHub: {e}") from e
    if result is None:
        raise GithubMilestoneSyncError("Failed to update GitHub milestone due date")
