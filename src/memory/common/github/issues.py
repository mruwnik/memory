"""GitHub issue and PR fetching mixin."""

from __future__ import annotations
import logging
from datetime import datetime
from typing import Any, Generator, TYPE_CHECKING

from .core import UNREADABLE, GithubQueryError
from .types import (
    GITHUB_API_URL,
    GithubComment,
    GithubFileChange,
    GithubIssueData,
    GithubMilestoneData,
    GithubPRDataDict,
    GithubReview,
    GithubReviewComment,
    compute_content_hash,
    parse_github_date,
    parse_required_github_date,
)

if TYPE_CHECKING:
    from .core import GithubClientCore

logger = logging.getLogger(__name__)


class IssuesMixin(GithubClientCore if TYPE_CHECKING else object):
    """Mixin providing issue and PR fetching methods."""

    # Sentinel default: don't change the field. Pass None to clear, or a value to set.
    UNCHANGED = "__UNCHANGED__"

    # GraphQL fragment for fetching project item field VALUES (actual data)
    _PROJECT_ITEM_VALUES_FRAGMENT = """
    fragment ProjectFieldValues on ProjectV2ItemConnection {
      nodes {
        project { title }
        fieldValues(first: 20) {
          nodes {
            ... on ProjectV2ItemFieldTextValue {
              text
              field { ... on ProjectV2Field { name } }
            }
            ... on ProjectV2ItemFieldNumberValue {
              number
              field { ... on ProjectV2Field { name } }
            }
            ... on ProjectV2ItemFieldDateValue {
              date
              field { ... on ProjectV2Field { name } }
            }
            ... on ProjectV2ItemFieldSingleSelectValue {
              name
              field { ... on ProjectV2SingleSelectField { name } }
            }
            ... on ProjectV2ItemFieldIterationValue {
              title
              field { ... on ProjectV2IterationField { name } }
            }
          }
        }
      }
    }
    """

    # GraphQL fragment for issue fields
    _ISSUE_FRAGMENT = """
        number
        title
        body
        state
        author { login ... on User { databaseId } }
        labels(first: 100) { nodes { name } }
        assignees(first: 50) { nodes { login } }
        milestone { number }
        createdAt
        closedAt
        updatedAt
        comments(first: 100) {
          nodes {
            databaseId
            author { login }
            body
            createdAt
            updatedAt
          }
          pageInfo { hasNextPage endCursor }
        }
    """

    # GraphQL fragment for PR fields (includes issue fields + PR-specific)
    _PR_FRAGMENT = """
        number
        title
        body
        state
        author { login ... on User { databaseId } }
        labels(first: 100) { nodes { name } }
        assignees(first: 50) { nodes { login } }
        milestone { number }
        createdAt
        closedAt
        mergedAt
        updatedAt
        additions
        deletions
        changedFiles
        headRefOid
        isDraft
        baseRefOid
        headRefName
        headRepository { nameWithOwner }
        commits(last: 1) {
          nodes {
            commit {
              author { user { login } }
              statusCheckRollup {
                state
                contexts(first: 100) {
                  nodes {
                    ... on CheckRun { name status conclusion }
                    ... on StatusContext { context state }
                  }
                }
              }
            }
          }
        }
        comments(first: 100) {
          nodes {
            databaseId
            author { login }
            body
            createdAt
            updatedAt
          }
          pageInfo { hasNextPage endCursor }
        }
        reviews(first: 100) {
          nodes {
            databaseId
            author { login }
            state
            body
            submittedAt
            commit { oid }
          }
        }
        reviewThreads(first: 100) {
          nodes {
            comments(first: 50) {
              nodes {
                databaseId
                author { login }
                body
                path
                line
                diffHunk
                createdAt
              }
            }
          }
        }
        files(first: 100) {
          nodes {
            path
            additions
            deletions
            changeType
          }
          pageInfo { hasNextPage endCursor }
        }
    """

    def fetch_issues(
        self,
        owner: str,
        repo: str,
        since: datetime | None = None,
        state: str = "all",
        labels: list[str] | None = None,
    ) -> Generator[GithubIssueData, None, None]:
        """Fetch issues from a repository with pagination via GraphQL.

        This uses a single GraphQL query per page to fetch issues with all their
        comments, eliminating the N+1 API calls problem of the REST approach.
        """
        # Map state to GraphQL enum
        states = None
        if state == "open":
            states = ["OPEN"]
        elif state == "closed":
            states = ["CLOSED"]
        # state="all" means no filter

        # Build label filter
        label_filter = ""
        if labels:
            label_list = ", ".join(f'"{label}"' for label in labels)
            label_filter = f", labels: [{label_list}]"

        cursor = None
        while True:
            # Build pagination
            after_clause = f', after: "{cursor}"' if cursor else ""

            # Build filter clause
            filter_clause = (
                f'filterBy: {{since: "{since.isoformat()}"}}' if since else ""
            )
            if states:
                state_filter = f"states: [{states[0]}]"
                if filter_clause:
                    filter_clause = f"{filter_clause}, {state_filter}"
                else:
                    filter_clause = state_filter

            query = f"""
            query($owner: String!, $repo: String!) {{
              repository(owner: $owner, name: $repo) {{
                issues(first: 50, orderBy: {{field: UPDATED_AT, direction: DESC}}{after_clause}{label_filter}{", " + filter_clause if filter_clause else ""}) {{
                  nodes {{
                    {self._ISSUE_FRAGMENT}
                  }}
                  pageInfo {{
                    hasNextPage
                    endCursor
                  }}
                }}
              }}
            }}
            """

            data, errors = self._graphql(
                query,
                {"owner": owner, "repo": repo},
                operation_name=f"fetch_issues({owner}/{repo})",
            )
            # repository.issues.nodes.<i>
            data = self.checked(f"{owner}/{repo}", data, errors, item_depth=4)
            issues_data = self._extract_nested(data, "repository", "issues")
            if not issues_data:
                return

            nodes = issues_data.get("nodes", [])
            if not nodes:
                return

            for issue in nodes:
                if issue is None:
                    continue
                yield self._parse_issue_graphql(issue)

            page_info = issues_data.get("pageInfo", {})
            if not page_info.get("hasNextPage"):
                return
            cursor = page_info.get("endCursor")

    def fetch_prs(
        self,
        owner: str,
        repo: str,
        since: datetime | None = None,
        state: str = "all",
        with_diff: bool = True,
    ) -> Generator[GithubIssueData, None, None]:
        """Fetch pull requests from a repository with pagination via GraphQL.

        This uses a single GraphQL query per page to fetch PRs with all their
        comments, reviews, review comments, and file changes - eliminating the
        5+ API calls per PR that the REST approach required.

        The full diff takes a separate REST call per PR, skipped when
        ``with_diff`` is False.
        """
        # Map state to GraphQL enum
        states = None
        if state == "open":
            states = ["OPEN"]
        elif state == "closed":
            states = ["CLOSED", "MERGED"]

        cursor = None
        while True:
            after_clause = f', after: "{cursor}"' if cursor else ""
            states_clause = f", states: [{', '.join(states)}]" if states else ""

            query = f"""
            query($owner: String!, $repo: String!) {{
              repository(owner: $owner, name: $repo) {{
                pullRequests(first: 20, orderBy: {{field: UPDATED_AT, direction: DESC}}{after_clause}{states_clause}) {{
                  nodes {{
                    {self._PR_FRAGMENT}
                  }}
                  pageInfo {{
                    hasNextPage
                    endCursor
                  }}
                }}
              }}
            }}
            """

            data, errors = self._graphql(
                query,
                {"owner": owner, "repo": repo},
                operation_name=f"fetch_prs({owner}/{repo})",
                timeout=60,  # PRs can be larger
            )
            # repository.pullRequests.nodes.<i>
            data = self.checked(f"{owner}/{repo}", data, errors, item_depth=4)
            prs_data = self._extract_nested(data, "repository", "pullRequests")
            if not prs_data:
                return

            nodes = prs_data.get("nodes", [])
            if not nodes:
                return

            for pr in nodes:
                if pr is None:
                    continue

                # Check since filter (GraphQL doesn't have filterBy for PRs)
                if since:
                    updated_at = parse_github_date(pr.get("updatedAt"))
                    if updated_at and updated_at < since:
                        return  # Stop iteration - PRs are ordered by updated desc

                yield self._parse_pr_graphql(owner, repo, pr, with_diff)

            page_info = prs_data.get("pageInfo", {})
            if not page_info.get("hasNextPage"):
                return
            cursor = page_info.get("endCursor")

    def _parse_issue_graphql(self, issue: dict[str, Any]) -> GithubIssueData:
        """Parse GraphQL issue response into GithubIssueData."""
        raw_comments = self._extract_nested(issue, "comments", "nodes", default=[])
        comments = [
            GithubComment(
                id=c.get("databaseId", 0),
                author=self._extract_nested(c, "author", "login", default="ghost"),
                body=c.get("body", ""),
                created_at=c.get("createdAt", ""),
                updated_at=c.get("updatedAt", ""),
            )
            for c in raw_comments
            if c is not None
        ]

        body = issue.get("body") or ""
        return GithubIssueData(
            kind="issue",
            number=issue["number"],
            title=issue["title"],
            body=body,
            state=issue["state"].lower(),  # GraphQL returns OPEN/CLOSED
            author=self._extract_nested(issue, "author", "login", default="ghost"),
            author_id=self._extract_nested(issue, "author", "databaseId"),
            labels=[
                label["name"]
                for label in self._extract_nested(issue, "labels", "nodes", default=[])
                if label is not None
            ],
            assignees=[
                a["login"]
                for a in self._extract_nested(issue, "assignees", "nodes", default=[])
                if a is not None
            ],
            milestone_number=self._extract_nested(issue, "milestone", "number"),
            created_at=parse_required_github_date(issue["createdAt"]),
            closed_at=parse_github_date(issue.get("closedAt")),
            merged_at=None,
            github_updated_at=parse_required_github_date(issue["updatedAt"]),
            comment_count=len(comments),
            comments=comments,
            diff_summary=None,
            project_fields=None,
            content_hash=compute_content_hash(body, comments),
            pr_data=None,
        )

    def _parse_pr_graphql(
        self, owner: str, repo: str, pr: dict[str, Any], with_diff: bool = True
    ) -> GithubIssueData:
        """Parse GraphQL PR response into GithubIssueData."""
        pr_number = pr["number"]

        # Parse regular comments
        raw_comments = self._extract_nested(pr, "comments", "nodes", default=[])
        comments = [
            GithubComment(
                id=c.get("databaseId", 0),
                author=self._extract_nested(c, "author", "login", default="ghost"),
                body=c.get("body", ""),
                created_at=c.get("createdAt", ""),
                updated_at=c.get("updatedAt", ""),
            )
            for c in raw_comments
            if c is not None
        ]

        # Parse reviews
        raw_reviews = self._extract_nested(pr, "reviews", "nodes", default=[])
        reviews = [
            GithubReview(
                id=r.get("databaseId", 0),
                user=self._extract_nested(r, "author", "login", default="ghost"),
                state=r.get("state", "COMMENTED").lower(),
                body=r.get("body"),
                submitted_at=r.get("submittedAt", ""),
                commit_oid=self._extract_nested(r, "commit", "oid"),
            )
            for r in raw_reviews
            if r is not None
        ]

        # Parse review comments from review threads
        review_comments: list[GithubReviewComment] = []
        raw_threads = self._extract_nested(pr, "reviewThreads", "nodes", default=[])
        for thread in raw_threads:
            if thread is None:
                continue
            thread_comments = self._extract_nested(
                thread, "comments", "nodes", default=[]
            )
            for c in thread_comments:
                if c is None:
                    continue
                review_comments.append(
                    GithubReviewComment(
                        id=c.get("databaseId", 0),
                        user=self._extract_nested(
                            c, "author", "login", default="ghost"
                        ),
                        body=c.get("body", ""),
                        path=c.get("path", ""),
                        line=c.get("line"),
                        side="RIGHT",  # GraphQL doesn't expose side directly
                        diff_hunk=c.get("diffHunk", ""),
                        created_at=c.get("createdAt", ""),
                    )
                )

        # Parse files
        raw_files = self._extract_nested(pr, "files", "nodes", default=[])
        files = [
            GithubFileChange(
                filename=f.get("path", ""),
                status=self._map_change_type(f.get("changeType", "MODIFIED")),
                additions=f.get("additions", 0),
                deletions=f.get("deletions", 0),
                patch=None,  # GraphQL doesn't provide patches, use REST for diff
            )
            for f in raw_files
            if f is not None
        ]

        unreadable_fields = {f for path in pr.get(UNREADABLE, []) for f in path}
        checks_unknown = bool(unreadable_fields & {"commits", "commit", "statusCheckRollup"})

        # Fetch full diff via REST (requires special Accept header)
        full_diff = self.fetch_pr_diff(owner, repo, pr_number) if with_diff else None
        diff_summary = full_diff[:5000] if full_diff else None

        body = pr.get("body") or ""
        pr_data = GithubPRDataDict(
            diff=full_diff,
            files=files,
            additions=pr.get("additions", 0),
            deletions=pr.get("deletions", 0),
            changed_files_count=pr.get("changedFiles", len(files)),
            reviews=reviews,
            review_comments=review_comments,
        )

        return GithubIssueData(
            kind="pr",
            number=pr_number,
            title=pr["title"],
            body=body,
            state=self._map_pr_state(pr["state"]),
            author=self._extract_nested(pr, "author", "login", default="ghost"),
            labels=[
                label["name"]
                for label in self._extract_nested(pr, "labels", "nodes", default=[])
                if label is not None
            ],
            assignees=[
                a["login"]
                for a in self._extract_nested(pr, "assignees", "nodes", default=[])
                if a is not None
            ],
            milestone_number=self._extract_nested(pr, "milestone", "number"),
            created_at=parse_required_github_date(pr["createdAt"]),
            closed_at=parse_github_date(pr.get("closedAt")),
            merged_at=parse_github_date(pr.get("mergedAt")),
            github_updated_at=parse_required_github_date(pr["updatedAt"]),
            comment_count=len(comments),
            comments=comments,
            diff_summary=diff_summary,
            project_fields=None,
            content_hash=compute_content_hash(body, comments),
            pr_data=pr_data,
            head_sha=pr.get("headRefOid"),
            checks=None if checks_unknown else self._parse_checks(pr),
            base_sha=pr.get("baseRefOid"),
            head_ref=pr.get("headRefName"),
            head_repo=self._extract_nested(pr, "headRepository", "nameWithOwner"),
            draft=pr.get("isDraft"),
            checks_state=self._extract_nested(self.head_rollup(pr), "state"),
            head_author=self._extract_nested(self.head_commit(pr), "author", "user", "login"),
        )

    def head_commit(self, pr: dict[str, Any]) -> dict[str, Any] | None:
        commits = self._extract_nested(pr, "commits", "nodes", default=[])
        return self._extract_nested(commits[-1], "commit") if commits else None

    def head_rollup(self, pr: dict[str, Any]) -> dict[str, Any] | None:
        return self._extract_nested(self.head_commit(pr), "statusCheckRollup")

    def _parse_checks(self, pr: dict[str, Any]) -> dict[str, str]:
        contexts = self._extract_nested(self.head_rollup(pr), "contexts", "nodes", default=[])
        checks = {}
        for c in contexts:
            if not c:
                continue
            name = c.get("name") or c.get("context")
            outcome = c.get("conclusion") or c.get("status") or c.get("state")
            if name and outcome:
                checks[name] = outcome.lower()
        return checks

    def fetch_pr(
        self, owner: str, repo: str, number: int, with_diff: bool = True
    ) -> GithubIssueData | None:
        """Fetch one PR by number, parsed as fetch_prs parses each of its pages."""
        pr = self._fetch_numbered(owner, repo, number, "pullRequest", self._PR_FRAGMENT)
        return None if pr is None else self._parse_pr_graphql(owner, repo, pr, with_diff)

    def fetch_issue(self, owner: str, repo: str, number: int) -> GithubIssueData | None:
        """Fetch one issue by number, parsed as fetch_issues parses each of its pages."""
        issue = self._fetch_numbered(owner, repo, number, "issue", self._ISSUE_FRAGMENT)
        return None if issue is None else self._parse_issue_graphql(issue)

    def _fetch_numbered(
        self, owner: str, repo: str, number: int, field: str, fragment: str
    ) -> dict[str, Any] | None:
        query = f"""
        query($owner: String!, $repo: String!, $number: Int!) {{
          repository(owner: $owner, name: $repo) {{
            id
            {field}(number: $number) {{
              repository {{ id }}
              {fragment}
            }}
          }}
        }}
        """
        data, errors = self._graphql(
            query,
            {"owner": owner, "repo": repo, "number": number},
            operation_name=f"fetch_{field}({owner}/{repo}#{number})",
            timeout=60,
        )
        if any(e.get("type") == "NOT_FOUND" and e.get("path") == ["repository", field] for e in errors or []):
            return None
        # repository.<field>
        data = self.checked(f"{owner}/{repo}", data, errors, item_depth=2)
        item = self._extract_nested(data, "repository", field)
        # An issue transferred away may still answer to its old number, from its new repo.
        if item and self._extract_nested(item, "repository", "id") != self._extract_nested(data, "repository", "id"):
            return None
        return item

    def _map_change_type(self, change_type: str) -> str:
        """Map GraphQL PullRequestFileChangeType to REST status."""
        mapping = {
            "ADDED": "added",
            "DELETED": "removed",
            "MODIFIED": "modified",
            "RENAMED": "renamed",
            "COPIED": "copied",
            "CHANGED": "modified",
        }
        return mapping.get(change_type, "modified")

    def _map_pr_state(self, state: str) -> str:
        """Map GraphQL PR state to REST-style state."""
        # GraphQL uses OPEN, CLOSED, MERGED
        # REST uses open, closed (merged is closed with merged_at set)
        if state == "MERGED":
            return "closed"
        return state.lower()

    def fetch_pr_diff(
        self,
        owner: str,
        repo: str,
        pr_number: int,
    ) -> str | None:
        """Fetch the full diff for a PR (not truncated)."""
        try:
            response = self.session.get(
                f"{GITHUB_API_URL}/repos/{owner}/{repo}/pulls/{pr_number}",
                headers={"Accept": "application/vnd.github.diff"},
                timeout=60,  # Longer timeout for large diffs
            )
            if response.ok:
                return response.text
        except Exception as e:
            logger.warning(f"Failed to fetch PR diff: {e}")
        return None

    # GraphQL fragment for milestone fields
    _MILESTONE_FRAGMENT = """
        id
        number
        title
        description
        state
        dueOn
        createdAt
        updatedAt
        closedAt
    """

    def fetch_milestones(
        self,
        owner: str,
        repo: str,
        state: str = "all",
    ) -> Generator[GithubMilestoneData, None, None]:
        """Fetch all milestones for a repository via GraphQL."""
        # Map state to GraphQL enum
        states_clause = ""
        if state == "open":
            states_clause = ", states: [OPEN]"
        elif state == "closed":
            states_clause = ", states: [CLOSED]"

        cursor = None
        while True:
            after_clause = f', after: "{cursor}"' if cursor else ""

            query = f"""
            query($owner: String!, $repo: String!) {{
              repository(owner: $owner, name: $repo) {{
                milestones(first: 50, orderBy: {{field: DUE_DATE, direction: ASC}}{after_clause}{states_clause}) {{
                  nodes {{
                    {self._MILESTONE_FRAGMENT}
                  }}
                  pageInfo {{
                    hasNextPage
                    endCursor
                  }}
                }}
              }}
            }}
            """

            data, errors = self._graphql(
                query,
                {"owner": owner, "repo": repo},
                operation_name=f"fetch_milestones({owner}/{repo})",
            )
            data = self.checked(f"{owner}/{repo}", data, errors)

            milestones_data = self._extract_nested(data, "repository", "milestones")
            if not milestones_data:
                return

            nodes = milestones_data.get("nodes", [])
            if not nodes:
                return

            for ms in nodes:
                if ms is None:
                    continue
                yield self._parse_milestone_graphql(ms)

            page_info = milestones_data.get("pageInfo", {})
            if not page_info.get("hasNextPage"):
                return
            cursor = page_info.get("endCursor")

    def fetch_milestone(
        self,
        owner: str,
        repo: str,
        milestone_number: int,
    ) -> GithubMilestoneData | None:
        """Fetch a single milestone by number via GraphQL."""
        query = f"""
        query($owner: String!, $repo: String!, $number: Int!) {{
          repository(owner: $owner, name: $repo) {{
            milestone(number: $number) {{
              {self._MILESTONE_FRAGMENT}
            }}
          }}
        }}
        """

        data, errors = self._graphql(
            query,
            {"owner": owner, "repo": repo, "number": milestone_number},
            operation_name=f"fetch_milestone({owner}/{repo}#{milestone_number})",
        )
        if errors or data is None:
            return None

        ms = self._extract_nested(data, "repository", "milestone")
        if ms is None:
            return None

        return self._parse_milestone_graphql(ms)

    def _parse_milestone_graphql(self, ms: dict[str, Any]) -> GithubMilestoneData:
        """Parse GraphQL milestone response into GithubMilestoneData."""
        # GraphQL id is the node ID (string), we need databaseId for github_id
        # But milestones don't expose databaseId in GraphQL, so we use 0
        return GithubMilestoneData(
            github_id=0,  # GraphQL doesn't expose databaseId for milestones
            number=ms["number"],
            title=ms["title"],
            description=ms.get("description"),
            state=ms["state"].lower(),  # GraphQL returns OPEN/CLOSED
            due_on=parse_github_date(ms.get("dueOn")),
            github_created_at=parse_required_github_date(ms["createdAt"]),
            github_updated_at=parse_required_github_date(ms["updatedAt"]),
            closed_at=parse_github_date(ms.get("closedAt")),
        )

    def _parse_project_items(
        self, items: list[dict[str, Any]]
    ) -> dict[str, Any] | None:
        """Parse project items into a field values dict."""
        if not items:
            return None

        fields: dict[str, Any] = {}
        for item in items:
            project_name = self._extract_nested(
                item, "project", "title", default="unknown"
            )
            for field_value in self._extract_nested(
                item, "fieldValues", "nodes", default=[]
            ):
                field_name = self._extract_nested(field_value, "field", "name")
                if not field_name:
                    continue

                # Extract value based on type
                value = (
                    field_value.get("text")
                    or field_value.get("number")
                    or field_value.get("date")
                    or field_value.get("name")  # Single select
                    or field_value.get("title")  # Iteration
                )

                if value is not None:
                    fields[f"{project_name}.{field_name}"] = value

        return fields if fields else None

    def _fetch_item_project_fields(
        self,
        owner: str,
        repo: str,
        number: int,
        kind: str,
    ) -> dict[str, Any] | None:
        """Fetch GitHub Projects v2 field values for an issue or PR."""
        query = f"""
        query($owner: String!, $repo: String!, $number: Int!) {{
          repository(owner: $owner, name: $repo) {{
            {kind}(number: $number) {{
              projectItems(first: 10) {{
                ...ProjectFieldValues
              }}
            }}
          }}
        }}
        {self._PROJECT_ITEM_VALUES_FRAGMENT}
        """

        data, errors = self._graphql(
            query,
            {"owner": owner, "repo": repo, "number": number},
            operation_name=f"fetch_{kind}_project_fields",
        )
        if errors or data is None:
            return None

        items = self._extract_nested(
            data, "repository", kind, "projectItems", "nodes", default=[]
        )
        return self._parse_project_items(items)

    def fetch_project_fields(
        self,
        owner: str,
        repo: str,
        issue_number: int,
    ) -> dict[str, Any] | None:
        """Fetch GitHub Projects v2 field values for an issue."""
        return self._fetch_item_project_fields(owner, repo, issue_number, "issue")

    def fetch_pr_project_fields(
        self,
        owner: str,
        repo: str,
        pr_number: int,
    ) -> dict[str, Any] | None:
        """Fetch GitHub Projects v2 field values for a PR."""
        return self._fetch_item_project_fields(owner, repo, pr_number, "pullRequest")

    # =========================================================================
    # GraphQL Methods for Issue Creation/Update
    # =========================================================================

    def get_repository_id(self, owner: str, repo: str) -> str | None:
        """Get the GraphQL node ID for a repository."""
        query = """
        query($owner: String!, $repo: String!) {
          repository(owner: $owner, name: $repo) { id }
        }
        """
        data, errors = self._graphql(
            query, {"owner": owner, "repo": repo}, operation_name="get_repository_id"
        )
        if errors or data is None:
            return None
        return self._extract_nested(data, "repository", "id")

    def get_issue_node_id(self, owner: str, repo: str, number: int) -> str | None:
        """Get the GraphQL node ID for an issue (needed for mutations)."""
        query = """
        query($owner: String!, $repo: String!, $number: Int!) {
          repository(owner: $owner, name: $repo) {
            issue(number: $number) { id }
          }
        }
        """
        data, errors = self._graphql(
            query,
            {"owner": owner, "repo": repo, "number": number},
            operation_name="get_issue_node_id",
        )
        if errors or data is None:
            return None
        return self._extract_nested(data, "repository", "issue", "id")

    def items_exist(
        self,
        owner: str,
        repo: str,
        items: list[tuple[int, str]],
    ) -> dict[tuple[int, str], bool]:
        """Check if multiple issues/PRs exist in a single GraphQL query.

        Uses GraphQL aliasing to batch multiple existence checks efficiently.

        Args:
            owner: Repository owner
            repo: Repository name
            items: List of (number, kind) tuples where kind is 'issue' or 'pr'

        Returns:
            Dict mapping each (number, kind) to True if exists, False otherwise

        Raises:
            GithubQueryError: GitHub gave no answer for the repository itself.
        """
        if not items:
            return {}

        # Build aliased query fields for each item
        fields = []
        for number, kind in items:
            alias = f"item_{number}_{kind}"
            if kind == "pr":
                fields.append(f"{alias}: pullRequest(number: {number}) {{ id }}")
            else:
                fields.append(f"{alias}: issue(number: {number}) {{ id }}")

        query = f"""
        query($owner: String!, $repo: String!) {{
          repository(owner: $owner, name: $repo) {{
            {chr(10).join(fields)}
          }}
        }}
        """

        data, errors = self._graphql(
            query,
            {"owner": owner, "repo": repo},
            operation_name="check_items_exist_batch",
        )

        # Orphan verification deletes what this calls missing, so only an item
        # GitHub named NOT_FOUND inside a repository it answered for is missing.
        # Anything else (no answer, the repo refused or gone) raises.
        gone = [
            e for e in errors or []
            if e.get("type") == "NOT_FOUND" and len(e.get("path") or []) == 2
        ]
        repo_name = f"{owner}/{repo}"
        repo_data = self.checked(repo_name, data, [e for e in errors or [] if e not in gone]).get("repository")
        if repo_data is None:
            raise GithubQueryError(f"GitHub didn't answer for {repo_name}")

        return {
            (number, kind): (repo_data.get(f"item_{number}_{kind}") or {}).get("id") is not None
            for number, kind in items
        }

    def get_label_ids(self, owner: str, repo: str, label_names: list[str]) -> list[str]:
        """Resolve label names to GraphQL node IDs."""
        if not label_names:
            return []

        query = """
        query($owner: String!, $repo: String!) {
          repository(owner: $owner, name: $repo) {
            labels(first: 100) {
              nodes { id, name }
            }
          }
        }
        """
        data, errors = self._graphql(
            query, {"owner": owner, "repo": repo}, operation_name="get_label_ids"
        )
        if errors or data is None:
            return []

        labels = self._extract_nested(data, "repository", "labels", "nodes", default=[])
        label_map = {label["name"]: label["id"] for label in labels}
        return [label_map[name] for name in label_names if name in label_map]

    def get_user_id(self, username: str) -> str | None:
        """Get the GraphQL node ID for a user."""
        query = """
        query($login: String!) {
          user(login: $login) { id }
        }
        """
        data, errors = self._graphql(
            query, {"login": username}, operation_name=f"get_user_id({username})"
        )
        if errors or data is None:
            return None
        return self._extract_nested(data, "user", "id")

    def get_milestone_node_id(
        self, owner: str, repo: str, milestone_number: int
    ) -> str | None:
        """Get the GraphQL node ID for a milestone."""
        query = """
        query($owner: String!, $repo: String!, $number: Int!) {
          repository(owner: $owner, name: $repo) {
            milestone(number: $number) { id }
          }
        }
        """
        data, errors = self._graphql(
            query,
            {"owner": owner, "repo": repo, "number": milestone_number},
            operation_name="get_milestone_node_id",
        )
        if errors or data is None:
            return None
        return self._extract_nested(data, "repository", "milestone", "id")

    def find_milestone_by_title(
        self, owner: str, repo: str, title: str
    ) -> str | None:
        """Find a milestone by title and return its GraphQL node ID.

        Queries GitHub directly - useful when repo isn't tracked locally.
        """
        query = """
        query($owner: String!, $repo: String!) {
          repository(owner: $owner, name: $repo) {
            milestones(first: 100, states: [OPEN, CLOSED]) {
              nodes { id, title }
            }
          }
        }
        """
        data, errors = self._graphql(
            query,
            {"owner": owner, "repo": repo},
            operation_name=f"find_milestone_by_title({title})",
        )
        if errors or data is None:
            return None

        milestones = self._extract_nested(
            data, "repository", "milestones", "nodes", default=[]
        )
        for ms in milestones:
            if ms and ms.get("title") == title:
                return ms.get("id")
        return None

    def create_milestone(
        self,
        owner: str,
        repo: str,
        title: str,
        description: str | None = None,
        due_on: str | None = None,
        state: str = "open",
    ) -> dict[str, Any] | None:
        """Create a new milestone via REST API.

        Args:
            owner: Repository owner
            repo: Repository name
            title: Milestone title
            description: Optional description
            due_on: Optional due date in ISO 8601 format (YYYY-MM-DDTHH:MM:SSZ)
            state: "open" or "closed" (default: "open")

        Returns:
            Milestone data dict with id, number, title, etc., or None on failure
        """
        payload: dict[str, Any] = {"title": title, "state": state}
        if description is not None:
            payload["description"] = description
        if due_on is not None:
            payload["due_on"] = due_on

        try:
            response = self.session.post(
                f"{GITHUB_API_URL}/repos/{owner}/{repo}/milestones",
                json=payload,
                timeout=30,
            )
            if response.ok:
                data = response.json()
                logger.info(f"Created milestone #{data.get('number')} in {owner}/{repo}")
                return data
            else:
                logger.error("Failed to create milestone: HTTP %s", response.status_code)
                return None
        except Exception:
            logger.exception("Failed to create milestone")
            return None

    def update_milestone(
        self,
        owner: str,
        repo: str,
        milestone_number: int,
        *,
        title: str | None = None,
        description: str | None = None,
        due_on: str | None = UNCHANGED,
        state: str | None = None,
    ) -> dict[str, Any] | None:
        """Update an existing GitHub milestone.

        Args:
            owner: Repository owner
            repo: Repository name
            milestone_number: The milestone number to update
            title: Optional new title (None = don't change)
            description: Optional new description (None = don't change)
            due_on: Date string to set, None to clear, UNCHANGED to leave alone
            state: Optional state ("open" or "closed", None = don't change)

        Returns:
            Updated milestone data dict, or None on failure

        Raises:
            ValueError: If called with no fields to update (programmer error)
        """
        payload: dict[str, Any] = {}
        if title is not None:
            payload["title"] = title
        if description is not None:
            payload["description"] = description
        if due_on is None:
            payload["due_on"] = None  # Explicitly clear
        elif due_on != self.UNCHANGED:
            payload["due_on"] = due_on  # Set to value
        if state is not None:
            payload["state"] = state

        if not payload:
            raise ValueError("update_milestone called with no fields to update")

        try:
            response = self.session.patch(
                f"{GITHUB_API_URL}/repos/{owner}/{repo}/milestones/{milestone_number}",
                json=payload,
                timeout=30,
            )
            if response.ok:
                data = response.json()
                logger.info(f"Updated milestone #{milestone_number} in {owner}/{repo}")
                return data
            else:
                logger.error(
                    "Failed to update milestone #%s: HTTP %s", milestone_number, response.status_code
                )
                return None
        except Exception:
            logger.exception("Failed to update milestone #%s", milestone_number)
            return None

    def add_issue_comment(
        self,
        issue_id: str,
        body: str,
    ) -> dict[str, Any] | None:
        """Add a comment to an issue using GraphQL mutation.

        Args:
            issue_id: GraphQL node ID of the issue (from get_issue_node_id)
            body: Comment body text (markdown supported)

        Returns:
            Dict with comment data (id, url, body, author) or None on failure
        """
        mutation = """
        mutation AddComment($input: AddCommentInput!) {
          addComment(input: $input) {
            commentEdge {
              node {
                id
                databaseId
                url
                body
                author { login }
                createdAt
              }
            }
          }
        }
        """
        input_data = {"subjectId": issue_id, "body": body}

        data, errors = self._graphql(
            mutation, {"input": input_data}, operation_name="add_issue_comment"
        )
        if errors or data is None:
            return None
        return self._extract_nested(data, "addComment", "commentEdge", "node")

    def ensure_milestone(
        self,
        owner: str,
        repo: str,
        title: str,
        description: str | None = None,
    ) -> tuple[dict[str, Any] | None, bool]:
        """Ensure a milestone exists, creating it if needed.

        Args:
            owner: Repository owner
            repo: Repository name
            title: Milestone title
            description: Optional description (only used if creating)

        Returns:
            Tuple of (milestone_data, was_created) where milestone_data contains
            at minimum 'number' and 'title', or (None, False) on failure
        """
        # Search through milestones to find one with matching title
        # This is more efficient than find_milestone_by_title + fetch_milestones
        # as it only queries milestones once
        for ms in self.fetch_milestones(owner, repo):
            if ms["title"] == title:
                return {
                    "number": ms["number"],
                    "title": ms["title"],
                    "description": ms.get("description"),
                    "github_id": ms["github_id"],
                    "state": ms["state"],
                    "due_on": ms.get("due_on"),
                }, False

        # Milestone doesn't exist - create it
        result = self.create_milestone(owner, repo, title, description=description)
        if result:
            return {
                "number": result["number"],
                "title": result["title"],
                "description": result.get("description"),
                "github_id": result["id"],
                "state": result["state"],
                "due_on": result.get("due_on"),
            }, True

        return None, False

    # =========================================================================
    # Repository Methods
    # =========================================================================

    def fetch_repository_info(
        self,
        owner: str,
        repo: str,
    ) -> dict[str, Any] | None:
        """Fetch repository information from GitHub.

        Returns:
            Dict with repo info (id, name, owner, description, etc.) or None if not found
        """
        query = """
        query($owner: String!, $repo: String!) {
          repository(owner: $owner, name: $repo) {
            id
            databaseId
            name
            owner { login }
            description
            isPrivate
            isFork
            isArchived
            defaultBranchRef { name }
            createdAt
            updatedAt
          }
        }
        """
        data, errors = self._graphql(
            query,
            {"owner": owner, "repo": repo},
            operation_name=f"fetch_repository_info({owner}/{repo})",
        )
        if errors or data is None:
            return None

        repo_data = self._extract_nested(data, "repository")
        if not repo_data:
            return None

        return {
            "node_id": repo_data.get("id"),
            "github_id": repo_data.get("databaseId"),
            "name": repo_data.get("name"),
            "owner": self._extract_nested(repo_data, "owner", "login"),
            "description": repo_data.get("description"),
            "is_private": repo_data.get("isPrivate"),
            "is_fork": repo_data.get("isFork"),
            "is_archived": repo_data.get("isArchived"),
            "default_branch": self._extract_nested(
                repo_data, "defaultBranchRef", "name", default="main"
            ),
            "created_at": repo_data.get("createdAt"),
            "updated_at": repo_data.get("updatedAt"),
        }

    def create_repository(
        self,
        name: str,
        description: str | None = None,
        private: bool = True,
        org: str | None = None,
    ) -> dict[str, Any] | None:
        """Create a new repository on GitHub via REST API.

        Args:
            name: Repository name
            description: Optional description
            private: Whether the repo should be private (default: True)
            org: Organization name. If None, creates under authenticated user.

        Returns:
            Dict with repo info (id, name, owner, etc.) or None on failure
        """
        payload: dict[str, Any] = {
            "name": name,
            "private": private,
            "auto_init": True,  # Create with README
        }
        if description:
            payload["description"] = description

        # Different endpoint for org vs user repos
        if org:
            url = f"{GITHUB_API_URL}/orgs/{org}/repos"
        else:
            url = f"{GITHUB_API_URL}/user/repos"

        try:
            response = self.session.post(url, json=payload, timeout=30)
            if response.ok:
                data = response.json()
                owner_login = self._extract_nested(data, "owner", "login", default="")
                logger.info(f"Created repository '{owner_login}/{name}'")
                return {
                    "github_id": data.get("id"),
                    "node_id": data.get("node_id"),
                    "name": data.get("name"),
                    "owner": owner_login,
                    "description": data.get("description"),
                    "is_private": data.get("private"),
                    "default_branch": data.get("default_branch", "main"),
                    "html_url": data.get("html_url"),
                }
            else:
                logger.error("Failed to create repository: HTTP %s", response.status_code)
                return None
        except Exception:
            logger.exception("Failed to create repository")
            return None

    def ensure_repository(
        self,
        owner: str,
        repo: str,
        description: str | None = None,
        private: bool = True,
    ) -> tuple[dict[str, Any] | None, bool]:
        """Ensure a repository exists, creating it if needed.

        Args:
            owner: Repository owner (user or org)
            repo: Repository name
            description: Optional description (only used if creating)
            private: Whether to create as private (default: True)

        Returns:
            Tuple of (repo_data, was_created) or (None, False) on failure
        """
        # Try to fetch existing repo
        existing = self.fetch_repository_info(owner, repo)
        if existing:
            return existing, False

        # Try to create the repo
        # Determine if owner is an org or the authenticated user
        # If owner matches the authenticated user, create under user; else treat as org
        result = self.create_repository(
            name=repo,
            description=description,
            private=private,
            org=owner,  # Will create under org; if it's the user, GitHub handles it
        )
        if result:
            return result, True

        return None, False
