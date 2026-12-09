"""GitHub API client for fetching issues, PRs, comments, and project fields.

This package provides a unified GithubClient composed of specialized mixins:
- IssuesMixin: Issue/PR fetching, parsing, and mutations
- ProjectsMixin: GitHub Projects (v2) management

Example:
    from memory.common.github import GithubClient, GithubCredentials

    credentials = GithubCredentials(auth_type="pat", access_token="...")
    client = GithubClient(credentials)

    # Fetch issues
    for issue in client.fetch_issues("owner", "repo"):
        print(issue["title"])
"""

from .core import GithubClientCore, GithubQueryError, GithubRateLimited, access_message, not_found_message
from .hooks import HOOK_EVENTS, HooksMixin, hook_config, installed_hooks, org_hooks, our_hook, repo_hooks, webhook_url
from .issues import IssuesMixin
from .projects import ProjectsMixin, extract_status_priority
from .types import (
    GITHUB_API_URL,
    WORKER_MAX_RATE_LIMIT_WAIT,
    GITHUB_GRAPHQL_URL,
    GithubComment,
    GithubCredentials,
    GithubFileChange,
    GithubIssueData,
    GithubMilestoneData,
    GithubPRDataDict,
    GithubProjectData,
    GithubProjectFieldDef,
    GithubReview,
    GithubReviewComment,
    compute_content_hash,
    parse_github_date,
    parse_required_github_date,
    serialize_issue_data,
)


class GithubClient(IssuesMixin, ProjectsMixin, HooksMixin, GithubClientCore):
    """Complete GitHub API client combining all functionality.

    Inherits from:
    - GithubClientCore: Authentication, GraphQL, rate limiting
    - IssuesMixin: Issue/PR fetching, parsing, mutations
    - ProjectsMixin: GitHub Projects (v2) management
    - HooksMixin: org and repo webhooks
    """

    pass


__all__ = [
    # Main client
    "GithubClient",
    # Types
    "GithubCredentials",
    "GithubQueryError",
    "GithubRateLimited",
    "GithubComment",
    "GithubReviewComment",
    "GithubReview",
    "GithubFileChange",
    "GithubPRDataDict",
    "GithubMilestoneData",
    "GithubProjectFieldDef",
    "GithubProjectData",
    "GithubIssueData",
    # Utilities
    "parse_github_date",
    "parse_required_github_date",
    "compute_content_hash",
    "access_message",
    "not_found_message",
    "serialize_issue_data",
    "extract_status_priority",
    "hook_config",
    "installed_hooks",
    "org_hooks",
    "our_hook",
    "repo_hooks",
    "webhook_url",
    # Constants
    "GITHUB_API_URL",
    "WORKER_MAX_RATE_LIMIT_WAIT",
    "GITHUB_GRAPHQL_URL",
    "HOOK_EVENTS",
]
