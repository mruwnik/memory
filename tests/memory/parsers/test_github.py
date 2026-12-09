"""Tests for GitHub API client and parser."""

import pytest
from datetime import datetime, timezone
from unittest.mock import Mock, patch
import requests
import jwt
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa

from memory.common.github import (
    GithubCredentials,
    GithubQueryError,
    GithubRateLimited,
    access_message,
    GithubClient,
    GithubComment,
    parse_github_date,
    compute_content_hash,
)


# =============================================================================
# Helper for creating mock responses
# =============================================================================


def mock_graphql_response(data=None, errors=None):
    """Create a mock response for GraphQL requests."""
    response = Mock()
    response.json.return_value = {"data": data, "errors": errors} if errors else {"data": data}
    response.headers = {"X-RateLimit-Remaining": "4999"}
    response.raise_for_status = Mock()
    return response


def mock_rest_response(data=None, status_code=200):
    """Create a mock response for REST requests."""
    response = Mock()
    response.json.return_value = data or {}
    response.headers = {"X-RateLimit-Remaining": "4999"}
    response.raise_for_status = Mock()
    response.status_code = status_code
    response.ok = status_code == 200
    response.text = ""
    return response


# =============================================================================
# Tests for utility functions
# =============================================================================


def test_app_auth_signs_jwt_with_string_issuer():
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    private_key = key.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption(),
    ).decode()
    credentials = GithubCredentials(
        auth_type="app", app_id=12345, installation_id=67890, private_key=private_key
    )
    with patch("memory.common.github.core.requests.post") as post:
        post.return_value = mock_rest_response({"token": "installation-token"})
        client = GithubClient(credentials)

    token = post.call_args.kwargs["headers"]["Authorization"].removeprefix("Bearer ")
    claims = jwt.decode(token, key.public_key(), algorithms=["RS256"], issuer="12345")
    assert claims["iss"] == "12345"
    assert claims["exp"] - claims["iat"] == 660
    assert post.call_args.args[0].endswith("/app/installations/67890/access_tokens")
    assert client.session.headers["Authorization"] == "Bearer installation-token"
    client.session.close()


@pytest.mark.parametrize(
    "date_str,expected",
    [
        ("2024-01-15T10:30:00Z", datetime(2024, 1, 15, 10, 30, 0, tzinfo=timezone.utc)),
        (
            "2024-06-20T14:45:30Z",
            datetime(2024, 6, 20, 14, 45, 30, tzinfo=timezone.utc),
        ),
        (None, None),
        ("", None),
    ],
)
def test_parse_github_date(date_str, expected):
    """Test parsing GitHub date strings."""
    result = parse_github_date(date_str)
    assert result == expected


@pytest.mark.parametrize(
    "bad_input",
    ["not-a-date", "yesterday", "2024-13-99T00:00:00Z", "garbage"],
)
def test_parse_github_date_raises_on_malformed(bad_input):
    """A non-empty unparseable string must raise, not silently return None.

    Callers in ``common/github/issues.py`` use this for fields the
    schema treats as required (``createdAt``, ``updatedAt``) and would
    otherwise crash at flush time on a NOT NULL constraint or poison
    downstream code that assumes the value is present. Loud-fast
    failure is the right contract here.
    """
    with pytest.raises(ValueError, match="Unparseable GitHub date string"):
        parse_github_date(bad_input)


def test_compute_content_hash_body_only():
    """Test content hash with body only."""
    hash1 = compute_content_hash("This is the body", [])
    hash2 = compute_content_hash("This is the body", [])
    hash3 = compute_content_hash("Different body", [])

    assert hash1 == hash2  # Same content = same hash
    assert hash1 != hash3  # Different content = different hash


def test_compute_content_hash_with_comments():
    """Test content hash includes comments."""
    comments = [
        GithubComment(
            id=1,
            author="user1",
            body="First comment",
            created_at="2024-01-01T00:00:00Z",
            updated_at="2024-01-01T00:00:00Z",
        ),
        GithubComment(
            id=2,
            author="user2",
            body="Second comment",
            created_at="2024-01-02T00:00:00Z",
            updated_at="2024-01-02T00:00:00Z",
        ),
    ]

    hash_with_comments = compute_content_hash("Body", comments)
    hash_without_comments = compute_content_hash("Body", [])

    assert hash_with_comments != hash_without_comments


def test_compute_content_hash_empty_body():
    """Test content hash with empty/None body."""
    hash1 = compute_content_hash("", [])
    hash2 = compute_content_hash(None, [])  # pyright: ignore[reportArgumentType]

    # Both should produce valid hashes
    assert len(hash1) == 64  # SHA256 hex
    assert len(hash2) == 64


def test_compute_content_hash_comment_order_matters():
    """Test that comment order affects the hash."""
    comment1 = GithubComment(
        id=1, author="a", body="First", created_at="", updated_at=""
    )
    comment2 = GithubComment(
        id=2, author="b", body="Second", created_at="", updated_at=""
    )

    hash_order1 = compute_content_hash("Body", [comment1, comment2])
    hash_order2 = compute_content_hash("Body", [comment2, comment1])

    assert hash_order1 != hash_order2


# =============================================================================
# Tests for GithubClient initialization
# =============================================================================


def test_github_client_pat_auth():
    """Test client initialization with PAT authentication."""
    credentials = GithubCredentials(
        auth_type="pat",
        access_token="ghp_test_token",
    )

    with patch.object(requests.Session, "get"):
        client = GithubClient(credentials)

    assert "Bearer ghp_test_token" in str(client.session.headers["Authorization"])
    assert client.session.headers["Accept"] == "application/vnd.github+json"
    assert client.session.headers["X-GitHub-Api-Version"] == "2022-11-28"


# =============================================================================
# Tests for fetch_issues (GraphQL)
# =============================================================================


def test_fetch_issues_basic():
    """Test fetching issues via GraphQL."""
    credentials = GithubCredentials(auth_type="pat", access_token="token")

    graphql_data = {
        "repository": {
            "issues": {
                "nodes": [
                    {
                        "number": 1,
                        "title": "Test Issue",
                        "body": "Issue body",
                        "state": "OPEN",
                        "author": {"login": "testuser"},
                        "labels": {"nodes": [{"name": "bug"}]},
                        "assignees": {"nodes": [{"login": "dev1"}]},
                        "milestone": {"number": 1},
                        "createdAt": "2024-01-01T00:00:00Z",
                        "updatedAt": "2024-01-02T00:00:00Z",
                        "closedAt": None,
                        "comments": {
                            "nodes": [
                                {
                                    "databaseId": 100,
                                    "author": {"login": "commenter"},
                                    "body": "A comment",
                                    "createdAt": "2024-01-01T12:00:00Z",
                                    "updatedAt": "2024-01-01T12:00:00Z",
                                }
                            ],
                            "pageInfo": {"hasNextPage": False, "endCursor": None},
                        },
                    }
                ],
                "pageInfo": {"hasNextPage": False, "endCursor": None},
            }
        }
    }

    with patch.object(requests.Session, "post") as mock_post:
        mock_post.return_value = mock_graphql_response(graphql_data)
        client = GithubClient(credentials)
        issues = list(client.fetch_issues("owner", "repo"))

    assert len(issues) == 1
    issue = issues[0]
    assert issue["number"] == 1
    assert issue["title"] == "Test Issue"
    assert issue["kind"] == "issue"
    assert issue["state"] == "open"  # Lowercased from OPEN
    assert issue["author"] == "testuser"
    assert issue["labels"] == ["bug"]
    assert issue["assignees"] == ["dev1"]
    assert issue["milestone_number"] == 1
    assert len(issue["comments"]) == 1
    assert issue["comments"][0]["author"] == "commenter"


def test_fetch_issues_pagination():
    """Test that fetch_issues handles GraphQL pagination."""
    credentials = GithubCredentials(auth_type="pat", access_token="token")

    # First page
    page1_data = {
        "repository": {
            "issues": {
                "nodes": [
                    {
                        "number": 1,
                        "title": "Issue 1",
                        "body": "Body",
                        "state": "OPEN",
                        "author": {"login": "user"},
                        "labels": {"nodes": []},
                        "assignees": {"nodes": []},
                        "milestone": None,
                        "createdAt": "2024-01-01T00:00:00Z",
                        "updatedAt": "2024-01-02T00:00:00Z",
                        "closedAt": None,
                        "comments": {"nodes": [], "pageInfo": {"hasNextPage": False, "endCursor": None}},
                    }
                ],
                "pageInfo": {"hasNextPage": True, "endCursor": "cursor1"},
            }
        }
    }

    # Second page
    page2_data = {
        "repository": {
            "issues": {
                "nodes": [
                    {
                        "number": 2,
                        "title": "Issue 2",
                        "body": "Body",
                        "state": "OPEN",
                        "author": {"login": "user"},
                        "labels": {"nodes": []},
                        "assignees": {"nodes": []},
                        "milestone": None,
                        "createdAt": "2024-01-01T00:00:00Z",
                        "updatedAt": "2024-01-02T00:00:00Z",
                        "closedAt": None,
                        "comments": {"nodes": [], "pageInfo": {"hasNextPage": False, "endCursor": None}},
                    }
                ],
                "pageInfo": {"hasNextPage": False, "endCursor": None},
            }
        }
    }

    with patch.object(requests.Session, "post") as mock_post:
        mock_post.side_effect = [
            mock_graphql_response(page1_data),
            mock_graphql_response(page2_data),
        ]
        client = GithubClient(credentials)
        issues = list(client.fetch_issues("owner", "repo"))

    assert len(issues) == 2
    assert issues[0]["number"] == 1
    assert issues[1]["number"] == 2


FETCHERS = {
    "fetch_issues": lambda client: list(client.fetch_issues("owner", "repo")),
    "fetch_prs": lambda client: list(client.fetch_prs("owner", "repo", with_diff=False)),
    "fetch_pr": lambda client: client.fetch_pr("owner", "repo", 7, with_diff=False),
    "fetch_issue": lambda client: client.fetch_issue("owner", "repo", 7),
    "fetch_milestones": lambda client: list(client.fetch_milestones("owner", "repo")),
    "list_projects": lambda client: list(client.list_projects("owner")),
}


@pytest.mark.parametrize("fetcher", FETCHERS)
@pytest.mark.parametrize(
    "data, errors, message",
    [
        (None, [{"type": "NOT_FOUND", "message": "Could not resolve to a Repository"}],
         "Could not resolve to a Repository"),
        ({"repository": None}, [{"type": "INTERNAL", "path": ["repository"], "message": "Something went wrong"}],
         "Something went wrong"),
    ],
)
def test_fetchers_raise_graphql_errors(fetcher, data, errors, message):
    client = GithubClient(GithubCredentials(auth_type="pat", access_token="token"))

    with patch.object(requests.Session, "post", return_value=mock_graphql_response(data, errors)):
        with pytest.raises(GithubQueryError) as raised:
            FETCHERS[fetcher](client)

    assert str(raised.value).startswith("GitHub rejected a query for owner")
    assert str(raised.value).endswith(f": {message}")


@pytest.mark.parametrize("fetcher", FETCHERS)
def test_fetchers_raise_when_github_does_not_answer(fetcher):
    client = GithubClient(GithubCredentials(auth_type="pat", access_token="token"))

    with patch.object(requests.Session, "post", side_effect=requests.ConnectionError("refused")):
        with pytest.raises(GithubQueryError):
            FETCHERS[fetcher](client)


def test_fetch_issues_with_state_filter():
    """Test fetching issues with state filter."""
    credentials = GithubCredentials(auth_type="pat", access_token="token")

    graphql_data = {
        "repository": {
            "issues": {
                "nodes": [
                    {
                        "number": 1,
                        "title": "Closed Issue",
                        "body": "Body",
                        "state": "CLOSED",
                        "author": {"login": "user"},
                        "labels": {"nodes": []},
                        "assignees": {"nodes": []},
                        "milestone": None,
                        "createdAt": "2024-01-01T00:00:00Z",
                        "updatedAt": "2024-01-02T00:00:00Z",
                        "closedAt": "2024-01-02T00:00:00Z",
                        "comments": {"nodes": [], "pageInfo": {"hasNextPage": False, "endCursor": None}},
                    }
                ],
                "pageInfo": {"hasNextPage": False, "endCursor": None},
            }
        }
    }

    with patch.object(requests.Session, "post") as mock_post:
        mock_post.return_value = mock_graphql_response(graphql_data)
        client = GithubClient(credentials)
        issues = list(client.fetch_issues("owner", "repo", state="closed"))

    # Verify the query includes the state filter
    call_args = mock_post.call_args
    query = call_args.kwargs.get("json", {}).get("query", "")
    assert "CLOSED" in query

    assert len(issues) == 1
    assert issues[0]["state"] == "closed"


# =============================================================================
# Tests for fetch_prs (GraphQL)
# =============================================================================


def test_fetch_prs_basic():
    """Test fetching PRs via GraphQL."""
    credentials = GithubCredentials(auth_type="pat", access_token="token")

    graphql_data = {
        "repository": {
            "pullRequests": {
                "nodes": [
                    {
                        "number": 10,
                        "title": "Add feature",
                        "body": "PR body",
                        "state": "OPEN",
                        "author": {"login": "contributor"},
                        "labels": {"nodes": [{"name": "enhancement"}]},
                        "assignees": {"nodes": [{"login": "reviewer"}]},
                        "milestone": None,
                        "createdAt": "2024-01-05T00:00:00Z",
                        "updatedAt": "2024-01-06T00:00:00Z",
                        "closedAt": None,
                        "mergedAt": None,
                        "additions": 100,
                        "deletions": 50,
                        "changedFiles": 5,
                        "comments": {"nodes": [], "pageInfo": {"hasNextPage": False, "endCursor": None}},
                        "reviews": {"nodes": []},
                        "reviewThreads": {"nodes": []},
                        "files": {
                            "nodes": [
                                {"path": "test.py", "additions": 100, "deletions": 50, "changeType": "ADDED"}
                            ],
                            "pageInfo": {"hasNextPage": False, "endCursor": None},
                        },
                    }
                ],
                "pageInfo": {"hasNextPage": False, "endCursor": None},
            }
        }
    }

    def mock_request(method):
        """Create a mock that handles both GET and POST."""
        def handler(url, **kwargs):
            # POST is GraphQL
            if method == "post":
                return mock_graphql_response(graphql_data)
            # GET is for the diff
            if "Accept" in kwargs.get("headers", {}) and "diff" in kwargs["headers"]["Accept"]:
                resp = mock_rest_response()
                resp.ok = True
                resp.text = "+100 lines added\n-50 lines removed"
                return resp
            return mock_rest_response()
        return handler

    with patch.object(requests.Session, "post", side_effect=mock_request("post")):
        with patch.object(requests.Session, "get", side_effect=mock_request("get")):
            client = GithubClient(credentials)
            prs = list(client.fetch_prs("owner", "repo"))

    assert len(prs) == 1
    pr = prs[0]
    assert pr["number"] == 10
    assert pr["title"] == "Add feature"
    assert pr["kind"] == "pr"
    assert pr["state"] == "open"
    assert pr["pr_data"] is not None
    assert pr["pr_data"]["additions"] == 100
    assert pr["pr_data"]["deletions"] == 50


def test_fetch_prs_merged():
    """Test fetching merged PR via GraphQL."""
    credentials = GithubCredentials(auth_type="pat", access_token="token")

    graphql_data = {
        "repository": {
            "pullRequests": {
                "nodes": [
                    {
                        "number": 20,
                        "title": "Merged PR",
                        "body": "Body",
                        "state": "MERGED",
                        "author": {"login": "user"},
                        "labels": {"nodes": []},
                        "assignees": {"nodes": []},
                        "milestone": None,
                        "createdAt": "2024-01-01T00:00:00Z",
                        "updatedAt": "2024-01-10T00:00:00Z",
                        "closedAt": "2024-01-10T00:00:00Z",
                        "mergedAt": "2024-01-10T00:00:00Z",
                        "additions": 10,
                        "deletions": 5,
                        "changedFiles": 1,
                        "comments": {"nodes": [], "pageInfo": {"hasNextPage": False, "endCursor": None}},
                        "reviews": {"nodes": []},
                        "reviewThreads": {"nodes": []},
                        "files": {"nodes": [], "pageInfo": {"hasNextPage": False, "endCursor": None}},
                    }
                ],
                "pageInfo": {"hasNextPage": False, "endCursor": None},
            }
        }
    }

    with patch.object(requests.Session, "post") as mock_post:
        mock_post.return_value = mock_graphql_response(graphql_data)
        with patch.object(requests.Session, "get") as mock_get:
            mock_get.return_value = mock_rest_response()
            client = GithubClient(credentials)
            prs = list(client.fetch_prs("owner", "repo"))

    pr = prs[0]
    # MERGED state maps to "closed" for REST compatibility
    assert pr["state"] == "closed"
    assert pr["merged_at"] == datetime(2024, 1, 10, 0, 0, 0, tzinfo=timezone.utc)


def test_fetch_prs_stops_at_since():
    """Test that PR fetching stops when reaching older items."""
    credentials = GithubCredentials(auth_type="pat", access_token="token")

    graphql_data = {
        "repository": {
            "pullRequests": {
                "nodes": [
                    {
                        "number": 30,
                        "title": "Recent PR",
                        "body": "Body",
                        "state": "OPEN",
                        "author": {"login": "user"},
                        "labels": {"nodes": []},
                        "assignees": {"nodes": []},
                        "milestone": None,
                        "createdAt": "2024-01-20T00:00:00Z",
                        "updatedAt": "2024-01-20T00:00:00Z",
                        "closedAt": None,
                        "mergedAt": None,
                        "additions": 1,
                        "deletions": 1,
                        "changedFiles": 1,
                        "comments": {"nodes": [], "pageInfo": {"hasNextPage": False, "endCursor": None}},
                        "reviews": {"nodes": []},
                        "reviewThreads": {"nodes": []},
                        "files": {"nodes": [], "pageInfo": {"hasNextPage": False, "endCursor": None}},
                    },
                    {
                        "number": 29,
                        "title": "Old PR",
                        "body": "Body",
                        "state": "OPEN",
                        "author": {"login": "user"},
                        "labels": {"nodes": []},
                        "assignees": {"nodes": []},
                        "milestone": None,
                        "createdAt": "2024-01-01T00:00:00Z",
                        "updatedAt": "2024-01-01T00:00:00Z",  # Older than since
                        "closedAt": None,
                        "mergedAt": None,
                        "additions": 1,
                        "deletions": 1,
                        "changedFiles": 1,
                        "comments": {"nodes": [], "pageInfo": {"hasNextPage": False, "endCursor": None}},
                        "reviews": {"nodes": []},
                        "reviewThreads": {"nodes": []},
                        "files": {"nodes": [], "pageInfo": {"hasNextPage": False, "endCursor": None}},
                    },
                ],
                "pageInfo": {"hasNextPage": False, "endCursor": None},
            }
        }
    }

    with patch.object(requests.Session, "post") as mock_post:
        mock_post.return_value = mock_graphql_response(graphql_data)
        with patch.object(requests.Session, "get") as mock_get:
            mock_get.return_value = mock_rest_response()
            client = GithubClient(credentials)
            since = datetime(2024, 1, 15, tzinfo=timezone.utc)
            prs = list(client.fetch_prs("owner", "repo", since=since))

    # Should only get the recent PR, stop at the old one
    assert len(prs) == 1
    assert prs[0]["number"] == 30


# =============================================================================
# Tests for fetch_milestones (GraphQL)
# =============================================================================


def test_fetch_milestones_basic():
    """Test fetching milestones via GraphQL."""
    credentials = GithubCredentials(auth_type="pat", access_token="token")

    graphql_data = {
        "repository": {
            "milestones": {
                "nodes": [
                    {
                        "id": "M_123",
                        "number": 1,
                        "title": "v1.0",
                        "description": "First release",
                        "state": "OPEN",
                        "dueOn": "2024-06-01T00:00:00Z",
                        "createdAt": "2024-01-01T00:00:00Z",
                        "updatedAt": "2024-01-15T00:00:00Z",
                        "closedAt": None,
                    }
                ],
                "pageInfo": {"hasNextPage": False, "endCursor": None},
            }
        }
    }

    with patch.object(requests.Session, "post") as mock_post:
        mock_post.return_value = mock_graphql_response(graphql_data)
        client = GithubClient(credentials)
        milestones = list(client.fetch_milestones("owner", "repo"))

    assert len(milestones) == 1
    ms = milestones[0]
    assert ms["number"] == 1
    assert ms["title"] == "v1.0"
    assert ms["state"] == "open"  # Lowercased from OPEN
    assert ms["description"] == "First release"


def test_fetch_milestone_single():
    """Test fetching a single milestone via GraphQL."""
    credentials = GithubCredentials(auth_type="pat", access_token="token")

    graphql_data = {
        "repository": {
            "milestone": {
                "id": "M_123",
                "number": 1,
                "title": "v1.0",
                "description": "First release",
                "state": "OPEN",
                "dueOn": "2024-06-01T00:00:00Z",
                "createdAt": "2024-01-01T00:00:00Z",
                "updatedAt": "2024-01-15T00:00:00Z",
                "closedAt": None,
            }
        }
    }

    with patch.object(requests.Session, "post") as mock_post:
        mock_post.return_value = mock_graphql_response(graphql_data)
        client = GithubClient(credentials)
        ms = client.fetch_milestone("owner", "repo", 1)

    assert ms is not None
    assert ms["number"] == 1
    assert ms["title"] == "v1.0"


@pytest.mark.parametrize("missing", ["createdAt", "updatedAt"])
def test_fetch_milestone_raises_on_missing_required_date(missing):
    milestone = {
        "id": "M_123",
        "number": 1,
        "title": "v1.0",
        "description": None,
        "state": "OPEN",
        "dueOn": None,
        "createdAt": "2024-01-01T00:00:00Z",
        "updatedAt": "2024-01-15T00:00:00Z",
        "closedAt": None,
    } | {missing: None}
    client = GithubClient(GithubCredentials(auth_type="pat", access_token="token"))
    response = mock_graphql_response({"repository": {"milestone": milestone}})

    with patch.object(requests.Session, "post", return_value=response):
        with pytest.raises(ValueError, match="Missing required GitHub date"):
            client.fetch_milestone("owner", "repo", 1)


def test_fetch_milestone_not_found():
    """Test fetching a non-existent milestone."""
    credentials = GithubCredentials(auth_type="pat", access_token="token")

    graphql_data = {"repository": {"milestone": None}}

    with patch.object(requests.Session, "post") as mock_post:
        mock_post.return_value = mock_graphql_response(graphql_data)
        client = GithubClient(credentials)
        ms = client.fetch_milestone("owner", "repo", 999)

    assert ms is None


def pr_node(**overrides):
    return {
        "number": 7,
        "title": "Add feature",
        "body": "PR body",
        "state": "OPEN",
        "author": {"login": "contributor"},
        "labels": {"nodes": []},
        "assignees": {"nodes": []},
        "milestone": None,
        "createdAt": "2024-01-05T00:00:00Z",
        "updatedAt": "2024-01-06T00:00:00Z",
        "closedAt": None,
        "mergedAt": None,
        "additions": 1,
        "deletions": 0,
        "changedFiles": 1,
        "headRefOid": "abc123",
        "isDraft": True,
        "commits": {
            "nodes": [
                {
                    "commit": {
                        "statusCheckRollup": {
                            "state": "PENDING",
                            "contexts": {
                                "nodes": [
                                    {"name": "tests", "status": "COMPLETED", "conclusion": "FAILURE"},
                                    {"name": "lint", "status": "IN_PROGRESS", "conclusion": None},
                                    {"context": "ci/legacy", "state": "SUCCESS"},
                                ]
                            }
                        }
                    }
                }
            ]
        },
        "comments": {"nodes": [], "pageInfo": {"hasNextPage": False, "endCursor": None}},
        "reviews": {"nodes": []},
        "reviewThreads": {"nodes": []},
        "files": {"nodes": [], "pageInfo": {"hasNextPage": False, "endCursor": None}},
        **overrides,
    }


@pytest.mark.parametrize(
    "commits, checks, state",
    [
        (
            pr_node()["commits"],
            {"tests": "failure", "lint": "in_progress", "ci/legacy": "success"},
            "PENDING",
        ),
        ({"nodes": []}, {}, None),
        ({"nodes": [{"commit": {"statusCheckRollup": None}}]}, {}, None),
    ],
)
def test_fetch_pr_reads_head_sha_and_checks(commits, checks, state):
    client = GithubClient(GithubCredentials(auth_type="pat", access_token="token"))
    response = mock_graphql_response({"repository": {"pullRequest": pr_node(commits=commits)}})

    with patch.object(requests.Session, "post", return_value=response), patch.object(
        requests.Session, "get", return_value=mock_rest_response()
    ):
        pr = client.fetch_pr("owner", "repo", 7)

    assert pr is not None
    assert (pr["number"], pr.get("head_sha"), pr.get("checks"), pr.get("checks_state"), pr.get("draft")) == (
        7,
        "abc123",
        checks,
        state,
        True,
    )


REVIEW = {
    "databaseId": 9,
    "author": {"login": "bob"},
    "state": "APPROVED",
    "body": "lgtm",
    "submittedAt": "2024-01-06T00:00:00Z",
}


@pytest.mark.parametrize(
    "overrides, context",
    [
        (
            {
                "baseRefOid": "base1",
                "headRefName": "feature/x",
                "headRepository": {"nameWithOwner": "fork/repo"},
                "reviews": {"nodes": [{**REVIEW, "commit": {"oid": "abc123"}}]},
            },
            ("base1", "feature/x", "fork/repo", "abc123"),
        ),
        (
            {"headRepository": None, "reviews": {"nodes": [{**REVIEW, "commit": None}]}},
            (None, None, None, None),
        ),
    ],
)
def test_fetch_pr_reads_branch_context(overrides, context):
    client = GithubClient(GithubCredentials(auth_type="pat", access_token="token"))
    response = mock_graphql_response({"repository": {"pullRequest": pr_node(**overrides)}})

    with patch.object(requests.Session, "post", return_value=response), patch.object(
        requests.Session, "get", return_value=mock_rest_response()
    ):
        pr = client.fetch_pr("owner", "repo", 7)

    assert pr is not None and pr["pr_data"] is not None
    assert (
        pr.get("base_sha"),
        pr.get("head_ref"),
        pr.get("head_repo"),
        pr["pr_data"]["reviews"][0]["commit_oid"],
    ) == context


def pr_fetchers():
    """fetch_pr and fetch_prs, each taking the with_diff flag and returning one PR."""
    single = mock_graphql_response({"repository": {"pullRequest": pr_node()}})
    page = mock_graphql_response(
        {"repository": {"pullRequests": {"nodes": [pr_node()], "pageInfo": {"hasNextPage": False}}}}
    )
    return [
        (single, lambda client, with_diff: client.fetch_pr("owner", "repo", 7, with_diff=with_diff)),
        (page, lambda client, with_diff: next(client.fetch_prs("owner", "repo", with_diff=with_diff))),
    ]


@pytest.mark.parametrize("response, fetch", pr_fetchers())
@pytest.mark.parametrize("with_diff, diff_requests, diff", [(True, 1, "+added"), (False, 0, None)])
def test_fetching_prs_requests_the_diff_only_with_diff(response, fetch, with_diff, diff_requests, diff):
    client = GithubClient(GithubCredentials(auth_type="pat", access_token="token"))
    diff_response = mock_rest_response()
    diff_response.text = "+added"

    with patch.object(requests.Session, "post", return_value=response), patch.object(
        requests.Session, "get", return_value=diff_response
    ) as get:
        pr = fetch(client, with_diff)

    assert pr["pr_data"] is not None
    assert get.call_count == diff_requests
    assert (pr["pr_data"]["diff"], pr["diff_summary"]) == (diff, diff)


def test_fetch_issue_by_number():
    client = GithubClient(GithubCredentials(auth_type="pat", access_token="token"))
    issue = {
        "number": 3,
        "title": "Bug",
        "body": "Broken",
        "state": "OPEN",
        "author": {"login": "reporter"},
        "labels": {"nodes": []},
        "assignees": {"nodes": []},
        "milestone": None,
        "createdAt": "2024-01-01T00:00:00Z",
        "updatedAt": "2024-01-02T00:00:00Z",
        "closedAt": None,
        "comments": {"nodes": [], "pageInfo": {"hasNextPage": False, "endCursor": None}},
    }
    response = mock_graphql_response({"repository": {"issue": issue}})

    with patch.object(requests.Session, "post", return_value=response):
        fetched = client.fetch_issue("owner", "repo", 3)

    assert fetched is not None
    assert (fetched["kind"], fetched["number"], fetched["title"]) == ("issue", 3, "Bug")


def test_fetch_issue_transferred_to_another_repo_returns_none():
    """GitHub may answer an old number with the issue now in another repo; here it is gone."""
    client = GithubClient(GithubCredentials(auth_type="pat", access_token="token"))
    issue = {"number": 3, "repository": {"id": "R_new"}}
    response = mock_graphql_response({"repository": {"id": "R_old", "issue": issue}})

    with patch.object(requests.Session, "post", return_value=response):
        assert client.fetch_issue("owner", "repo", 3) is None


@pytest.mark.parametrize("method, field", [("fetch_pr", "pullRequest"), ("fetch_issue", "issue")])
@pytest.mark.parametrize("not_found", [False, True])
def test_fetch_single_item_missing_returns_none(method, field, not_found):
    client = GithubClient(GithubCredentials(auth_type="pat", access_token="token"))
    errors = [{"type": "NOT_FOUND", "path": ["repository", field], "message": "Could not resolve"}]
    response = mock_graphql_response({"repository": {field: None}}, errors if not_found else None)

    with patch.object(requests.Session, "post", return_value=response):
        assert getattr(client, method)("owner", "repo", 99) is None


UNREADABLE_COMMIT = "Resource not accessible by integration"
COMMITS_MESSAGE = "The access token can't read commits on owner/repo: "


def unreadable_commit_responses():
    """fetch_pr and fetch_prs answered with the head commit withheld, as GitHub
    answers an app without Contents permission."""
    node = pr_node(commits={"nodes": [None]})
    single = mock_graphql_response(
        {"repository": {"pullRequest": node}},
        [{"type": "FORBIDDEN", "path": ["repository", "pullRequest", "commits", "nodes", 0], "message": UNREADABLE_COMMIT}],
    )
    page = mock_graphql_response(
        {"repository": {"pullRequests": {"nodes": [node], "pageInfo": {"hasNextPage": False}}}},
        [{"type": "FORBIDDEN", "path": ["repository", "pullRequests", "nodes", 0, "commits", "nodes", 0], "message": UNREADABLE_COMMIT}],
    )
    return [
        (single, lambda client: client.fetch_pr("owner", "repo", 7, with_diff=False)),
        (page, lambda client: next(client.fetch_prs("owner", "repo", with_diff=False))),
    ]


@pytest.mark.parametrize("response, fetch", unreadable_commit_responses())
def test_a_withheld_head_commit_keeps_the_pr_with_unknown_checks(response, fetch):
    client = GithubClient(GithubCredentials(auth_type="pat", access_token="token"))
    assert client.unreadable_message("owner/repo") is None

    with patch.object(requests.Session, "post", return_value=response):
        pr = fetch(client)

    assert (pr["number"], pr["title"], pr.get("head_sha")) == (7, "Add feature", "abc123")
    assert (pr.get("checks"), pr.get("checks_state"), pr.get("head_author")) == (None, None, None)
    assert (client.unreadable_message("owner/repo") or "").startswith(COMMITS_MESSAGE)


def test_a_withheld_field_no_permission_grants_keeps_the_pr_without_flagging_the_repo():
    """A head repository on a private fork the token can't see can't be granted from this repo."""
    client = GithubClient(GithubCredentials(auth_type="pat", access_token="token"))
    response = mock_graphql_response(
        {"repository": {"pullRequest": pr_node(headRepository=None)}},
        [{"type": "FORBIDDEN", "path": ["repository", "pullRequest", "headRepository"], "message": UNREADABLE_COMMIT}],
    )

    with patch.object(requests.Session, "post", return_value=response):
        pr = client.fetch_pr("owner", "repo", 7, with_diff=False)

    assert pr is not None
    assert (pr["number"], pr.get("head_repo")) == (7, None)
    assert client.unreadable_message("owner/repo") is None


def test_a_withheld_item_list_raises_what_to_grant():
    client = GithubClient(GithubCredentials(auth_type="pat", access_token="token"))
    response = mock_graphql_response(
        {"repository": {"pullRequests": None}},
        [{"type": "FORBIDDEN", "path": ["repository", "pullRequests"], "message": UNREADABLE_COMMIT}],
    )

    with patch.object(requests.Session, "post", return_value=response):
        with pytest.raises(GithubQueryError) as raised:
            list(client.fetch_prs("owner", "repo"))

    assert str(raised.value).startswith(
        "The access token can't read pull requests on owner/repo: give it Pull requests (read)"
    )


@pytest.mark.parametrize(
    "auth_type, message",
    [
        (
            "app",
            "GitHub returns not-found for owner/repo: the GitHub App isn't installed on it, or it was renamed or "
            "deleted. Add it to the installation and press Sync on the repo, or remove it here if it's gone.",
        ),
        (
            "pat",
            "GitHub returns not-found for owner/repo: the access token can't see it, or it was renamed or deleted. "
            "A fine-grained token must list the repository and may need the organization's approval; a classic "
            "token needs the repo scope and, for organizations with SSO, authorizing for it. Then press Sync on "
            "the repo, or remove it here if it's gone.",
        ),
    ],
)
def test_a_repo_github_does_not_show_says_it_may_be_hidden_or_gone(auth_type, message):
    client = GithubClient(GithubCredentials(auth_type="pat", access_token="token"))
    client.credentials.auth_type = auth_type
    response = mock_graphql_response(
        {"repository": None},
        [{"type": "NOT_FOUND", "path": ["repository"], "message": "Could not resolve to a Repository"}],
    )

    with patch.object(requests.Session, "post", return_value=response):
        with pytest.raises(GithubQueryError) as raised:
            list(client.fetch_prs("owner", "repo"))

    assert str(raised.value) == message


@pytest.mark.parametrize(
    "auth_type, paths, message",
    [
        (
            "app",
            [["repository", "pullRequests", "nodes", 0, "commits", "nodes", 0]],
            "The GitHub App can't read commits on acme/api: grant it Contents (read), Checks (read) and "
            "Commit statuses (read), accept the new permissions on the installation, then press Sync on the repo.",
        ),
        (
            "app",
            [
                ["repository", "pullRequests", "nodes", 0, "commits", "nodes", 0, "commit", "statusCheckRollup"],
                ["repository", "issues"],
            ],
            "The GitHub App can't read check results and issues on acme/api: grant it Checks (read), "
            "Commit statuses (read) and Issues (read), accept the new permissions on the installation, then press Sync on the repo.",
        ),
        (
            "pat",
            [["repository", "pullRequest", "commits", "nodes", 0, "commit", "statusCheckRollup"]],
            "The access token can't read check results on acme/api: give it Contents (read) and Commit statuses "
            "(read) on this repository, then press Sync on the repo. A fine-grained token must list the "
            "repository and may need the organization's approval; a classic token needs the repo scope and, "
            "for organizations with SSO, authorizing for it.",
        ),
        (
            "app",
            [["repository", "labels"]],
            "The GitHub App can't read labels on acme/api: check the permissions of its installation, "
            "then press Sync on the repo.",
        ),
        (
            "app",
            [["repository"]],
            "The GitHub App isn't installed on acme/api or can't see it: add acme/api to the installation, "
            "then press Sync on the repo.",
        ),
        (
            "pat",
            [["repository"]],
            "The access token can't see acme/api. A fine-grained token must list the repository and may need "
            "the organization's approval; a classic token needs the repo scope and, for organizations with SSO, "
            "authorizing for it. Then press Sync on the repo.",
        ),
        (
            "app",
            [["organization", "projectsV2"]],
            "The GitHub App can't read projects on acme/api: grant it organization Projects (read), "
            "accept the new permissions on the installation, then press Sync on the repo.",
        ),
        (
            "pat",
            [["organization", "projectsV2"]],
            "The access token can't read projects on acme/api: give it organization Projects (read), then press "
            "Sync on the repo. A fine-grained token must list the repository and may need the organization's approval; a "
            "classic token needs the repo and read:project scopes and, for organizations with SSO, authorizing "
            "for it.",
        ),
        (
            "pat",
            [["repository", "pullRequest", "commits", "nodes", 0], ["repository", "pullRequest", "commits", "nodes", 1]],
            "The access token can't read commits on acme/api: give it Contents (read) and "
            "Commit statuses (read) on this repository, then press Sync on the repo. A fine-grained token must list the "
            "repository and may need the organization's approval; a classic token needs the repo scope and, "
            "for organizations with SSO, authorizing for it.",
        ),
    ],
)
def test_access_message_says_what_to_grant(auth_type, paths, message):
    assert access_message(auth_type, "acme/api", paths) == message


# =============================================================================
# Tests for fetch_pr_diff (REST - requires special Accept header)
# =============================================================================


def test_fetch_pr_diff():
    """Test fetching PR diff via REST (GraphQL doesn't support this)."""
    credentials = GithubCredentials(auth_type="pat", access_token="token")

    mock_response = Mock()
    mock_response.ok = True
    mock_response.text = """diff --git a/file.py b/file.py
+++ b/file.py
@@ -1,3 +1,5 @@
+new line 1
+new line 2
 existing line"""
    mock_response.headers = {"X-RateLimit-Remaining": "4999"}

    with patch.object(requests.Session, "get") as mock_get:
        mock_get.return_value = mock_response
        client = GithubClient(credentials)
        diff = client.fetch_pr_diff("owner", "repo", 10)

    assert diff is not None
    assert "diff --git" in diff
    # Verify the Accept header was set correctly
    call_args = mock_get.call_args
    assert call_args.kwargs.get("headers", {}).get("Accept") == "application/vnd.github.diff"


def test_fetch_pr_diff_failure():
    """Test PR diff fetch failure returns None."""
    credentials = GithubCredentials(auth_type="pat", access_token="token")

    mock_response = Mock()
    mock_response.ok = False
    mock_response.headers = {"X-RateLimit-Remaining": "4999"}

    with patch.object(requests.Session, "get") as mock_get:
        mock_get.return_value = mock_response
        client = GithubClient(credentials)
        diff = client.fetch_pr_diff("owner", "repo", 10)

    assert diff is None


# =============================================================================
# Tests for project fields (GraphQL)
# =============================================================================


def test_fetch_project_fields():
    """Test fetching GitHub Projects v2 fields."""
    credentials = GithubCredentials(auth_type="pat", access_token="token")

    graphql_data = {
        "repository": {
            "issue": {
                "projectItems": {
                    "nodes": [
                        {
                            "project": {"title": "My Project"},
                            "fieldValues": {
                                "nodes": [
                                    {
                                        "name": "In Progress",
                                        "field": {"name": "Status"},
                                    }
                                ]
                            },
                        }
                    ]
                }
            }
        }
    }

    with patch.object(requests.Session, "post") as mock_post:
        mock_post.return_value = mock_graphql_response(graphql_data)
        client = GithubClient(credentials)
        fields = client.fetch_project_fields("owner", "repo", 1)

    assert fields is not None
    assert "My Project.Status" in fields
    assert fields["My Project.Status"] == "In Progress"


def test_fetch_project_fields_not_in_project():
    """Test fetching project fields for issue not in any project."""
    credentials = GithubCredentials(auth_type="pat", access_token="token")

    graphql_data = {"repository": {"issue": {"projectItems": {"nodes": []}}}}

    with patch.object(requests.Session, "post") as mock_post:
        mock_post.return_value = mock_graphql_response(graphql_data)
        client = GithubClient(credentials)
        fields = client.fetch_project_fields("owner", "repo", 1)

    assert fields is None


def test_fetch_project_fields_graphql_error():
    """Test fetching project fields with GraphQL error."""
    credentials = GithubCredentials(auth_type="pat", access_token="token")

    with patch.object(requests.Session, "post") as mock_post:
        mock_post.return_value = mock_graphql_response(
            data=None, errors=[{"message": "Some error"}]
        )
        client = GithubClient(credentials)
        fields = client.fetch_project_fields("owner", "repo", 1)

    assert fields is None


def test_update_project_field_value_success():
    """A clean mutation returns (True, None)."""
    credentials = GithubCredentials(auth_type="pat", access_token="token")

    graphql_data = {"updateProjectV2ItemFieldValue": {"projectV2Item": {"id": "PVTI_1"}}}

    with patch.object(requests.Session, "post") as mock_post:
        mock_post.return_value = mock_graphql_response(graphql_data)
        client = GithubClient(credentials)
        ok, error = client.update_project_field_value(
            "PVT_1", "PVTI_1", "F_1", "75", "text"
        )

    assert ok is True
    assert error is None


def test_update_project_field_value_surfaces_graphql_error():
    """A GraphQL error is returned, not swallowed, so callers can report why."""
    credentials = GithubCredentials(auth_type="pat", access_token="token")

    with patch.object(requests.Session, "post") as mock_post:
        mock_post.return_value = mock_graphql_response(
            data=None,
            errors=[{"message": "Field is not a valid number"}],
        )
        client = GithubClient(credentials)
        ok, error = client.update_project_field_value(
            "PVT_1", "PVTI_1", "F_1", "abc", "number"
        )

    assert ok is False
    assert error is not None
    assert "Field is not a valid number" in error


def test_update_project_field_value_reports_missing_data():
    """An HTTP-level failure (data=None, no errors) is reported as a failure."""
    credentials = GithubCredentials(auth_type="pat", access_token="token")

    with patch.object(requests.Session, "post") as mock_post:
        mock_post.side_effect = requests.RequestException("boom")
        client = GithubClient(credentials)
        ok, error = client.update_project_field_value(
            "PVT_1", "PVTI_1", "F_1", "75", "text"
        )

    assert ok is False
    assert error is not None


# =============================================================================
# Tests for list_repos (REST - no direct GraphQL equivalent)
# =============================================================================


def test_list_repos_pat_auth():
    """Test listing repos with PAT authentication."""
    credentials = GithubCredentials(auth_type="pat", access_token="token")

    page1 = [
        {
            "id": 12345,
            "owner": {"login": "testuser"},
            "name": "repo1",
            "full_name": "testuser/repo1",
            "description": "Test repo",
            "private": False,
            "html_url": "https://github.com/testuser/repo1",
        }
    ]

    with patch.object(requests.Session, "get") as mock_get:
        mock_get.side_effect = [
            mock_rest_response(page1),
            mock_rest_response([]),  # Empty page to stop
        ]
        client = GithubClient(credentials)
        repos = list(client.list_repos(max_repos=10))

    assert len(repos) == 1
    assert repos[0]["name"] == "repo1"
    assert repos[0]["owner"] == "testuser"
    assert repos[0]["id"] == 12345


def test_list_repos_unlimited():
    """Test listing all repos without a limit (max_repos=None)."""
    credentials = GithubCredentials(auth_type="pat", access_token="token")

    def make_repo(i: int) -> dict:
        return {
            "id": 12345 + i,
            "owner": {"login": "testuser"},
            "name": f"repo{i}",
            "full_name": f"testuser/repo{i}",
            "description": f"Test repo {i}",
            "private": False,
            "html_url": f"https://github.com/testuser/repo{i}",
        }

    # 3 pages of repos, 2 each, to verify pagination works
    page1 = [make_repo(1), make_repo(2)]
    page2 = [make_repo(3), make_repo(4)]
    page3 = [make_repo(5)]

    with patch.object(requests.Session, "get") as mock_get:
        mock_get.side_effect = [
            mock_rest_response(page1),
            mock_rest_response(page2),
            mock_rest_response(page3),
            mock_rest_response([]),  # Empty page to stop
        ]
        client = GithubClient(credentials)
        repos = list(client.list_repos(per_page=2, max_repos=None))

    assert len(repos) == 5
    assert [r["name"] for r in repos] == ["repo1", "repo2", "repo3", "repo4", "repo5"]


def test_list_repos_stops_at_max():
    """Test that list_repos respects max_repos limit."""
    credentials = GithubCredentials(auth_type="pat", access_token="token")

    def make_repo(i: int) -> dict:
        return {
            "id": 12345 + i,
            "owner": {"login": "testuser"},
            "name": f"repo{i}",
            "full_name": f"testuser/repo{i}",
            "description": None,
            "private": False,
            "html_url": f"https://github.com/testuser/repo{i}",
        }

    # Full page that would exceed max_repos if not limited
    page1 = [make_repo(i) for i in range(1, 6)]

    with patch.object(requests.Session, "get") as mock_get:
        mock_get.side_effect = [mock_rest_response(page1)]
        client = GithubClient(credentials)
        repos = list(client.list_repos(per_page=100, max_repos=3))

    # Should stop at 3 even though page had 5
    assert len(repos) == 3
    assert [r["name"] for r in repos] == ["repo1", "repo2", "repo3"]


def test_list_repos_app_auth():
    """Test listing repos with GitHub App authentication."""
    credentials = GithubCredentials(
        auth_type="app",
        app_id=12345,
        installation_id=67890,
        private_key="fake-key",
    )

    page1 = {
        "repositories": [
            {
                "id": 99999,
                "owner": {"login": "org"},
                "name": "app-repo",
                "full_name": "org/app-repo",
                "description": "App-accessible repo",
                "private": True,
                "html_url": "https://github.com/org/app-repo",
            }
        ]
    }

    # Mock the JWT generation for app auth before creating client
    with patch(
        "memory.common.github.core.GithubClientCore._get_installation_token"
    ) as mock_token:
        mock_token.return_value = "installation-token"
        with patch.object(requests.Session, "get") as mock_get:
            mock_get.side_effect = [
                mock_rest_response(page1),
                mock_rest_response({"repositories": []}),
            ]
            client = GithubClient(credentials)
            repos = list(client.list_repos(max_repos=None))

    assert len(repos) == 1
    assert repos[0]["name"] == "app-repo"
    assert repos[0]["private"] is True


# =============================================================================
# Tests for GraphQL helper methods
# =============================================================================


def test_get_repository_id():
    """Test getting repository GraphQL node ID."""
    credentials = GithubCredentials(auth_type="pat", access_token="token")

    graphql_data = {"repository": {"id": "R_123abc"}}

    with patch.object(requests.Session, "post") as mock_post:
        mock_post.return_value = mock_graphql_response(graphql_data)
        client = GithubClient(credentials)
        repo_id = client.get_repository_id("owner", "repo")

    assert repo_id == "R_123abc"


def test_get_issue_node_id():
    """Test getting issue GraphQL node ID."""
    credentials = GithubCredentials(auth_type="pat", access_token="token")

    graphql_data = {"repository": {"issue": {"id": "I_456def"}}}

    with patch.object(requests.Session, "post") as mock_post:
        mock_post.return_value = mock_graphql_response(graphql_data)
        client = GithubClient(credentials)
        issue_id = client.get_issue_node_id("owner", "repo", 1)

    assert issue_id == "I_456def"


def test_items_exist_batch():
    """Test batch checking if multiple issues/PRs exist."""
    credentials = GithubCredentials(auth_type="pat", access_token="token")

    # Response with aliases for each item
    graphql_data = {
        "repository": {
            "item_1_issue": {"id": "I_123"},
            "item_2_pr": {"id": "PR_456"},
            "item_3_issue": None,  # Doesn't exist
        }
    }
    missing = [{"type": "NOT_FOUND", "path": ["repository", "item_3_issue"], "message": "Could not resolve"}]

    with patch.object(requests.Session, "post") as mock_post:
        mock_post.return_value = mock_graphql_response(graphql_data, errors=missing)
        client = GithubClient(credentials)
        results = client.items_exist(
            "owner", "repo", [(1, "issue"), (2, "pr"), (3, "issue")]
        )

    assert results[(1, "issue")] is True
    assert results[(2, "pr")] is True
    assert results[(3, "issue")] is False


def test_items_exist_empty():
    """Test batch check with empty list returns empty dict."""
    credentials = GithubCredentials(auth_type="pat", access_token="token")

    with patch.object(requests.Session, "post") as mock_post:
        client = GithubClient(credentials)
        results = client.items_exist("owner", "repo", [])

    assert results == {}
    mock_post.assert_not_called()


@pytest.mark.parametrize(
    "data, errors",
    [
        (None, [{"message": "Error"}]),
        ({"repository": None}, [{"type": "NOT_FOUND", "path": ["repository"], "message": "Could not resolve"}]),
        ({"repository": None}, [{"type": "FORBIDDEN", "path": ["repository"], "message": "SAML enforcement"}]),
        (None, [{"type": "RATE_LIMITED", "message": "API rate limit exceeded"}]),
        ({"repository": {"item_1_issue": None}}, [{"type": "FORBIDDEN", "path": ["repository", "item_1_issue"]}]),
    ],
)
def test_items_exist_raises_when_github_does_not_answer_for_the_repo(data, errors):
    # Orphan verification deletes what items_exist calls missing, so a refused query must not read as "gone".
    client = GithubClient(GithubCredentials(auth_type="pat", access_token="token"))

    with patch.object(client.session, "post", return_value=mock_graphql_response(data, errors=errors)):
        with pytest.raises(GithubQueryError):
            client.items_exist("owner", "repo", [(1, "issue")])


def test_items_exist_raises_when_the_request_fails():
    client = GithubClient(GithubCredentials(auth_type="pat", access_token="token"))

    with patch.object(client.session, "post", side_effect=requests.ConnectionError("dropped")):
        with pytest.raises(GithubQueryError):
            client.items_exist("owner", "repo", [(1, "issue")])


def test_get_label_ids():
    """Test resolving label names to node IDs."""
    credentials = GithubCredentials(auth_type="pat", access_token="token")

    graphql_data = {
        "repository": {
            "labels": {
                "nodes": [
                    {"id": "LA_1", "name": "bug"},
                    {"id": "LA_2", "name": "enhancement"},
                    {"id": "LA_3", "name": "docs"},
                ]
            }
        }
    }

    with patch.object(requests.Session, "post") as mock_post:
        mock_post.return_value = mock_graphql_response(graphql_data)
        client = GithubClient(credentials)
        ids = client.get_label_ids("owner", "repo", ["bug", "enhancement"])

    assert len(ids) == 2
    assert "LA_1" in ids
    assert "LA_2" in ids


# =============================================================================
# Tests for create/update issue (GraphQL mutations)
# =============================================================================


@pytest.mark.parametrize(
    "auth_type, expected",
    [("pat", ("octo", 583231)), ("app", ("acme-org", None))],
)
def test_authenticated_identity_has_a_user_id_only_for_a_pat(auth_type, expected):
    credentials = GithubCredentials(auth_type=auth_type, access_token="t", app_id=1, installation_id=2, private_key="k")
    with patch.object(GithubClient, "__init__", lambda self, c: setattr(self, "credentials", c)):
        client = GithubClient(credentials)
    with (
        patch.object(client, "get_authenticated_user", return_value={"login": "octo", "id": 583231}),
        patch.object(client, "get_app_installation", return_value={"account": {"login": "acme-org", "id": 9}}),
    ):
        assert client.get_authenticated_identity() == expected


def rate_limited_response(status_code: int, remaining: int, reset_in: float, body: dict | None = None) -> Mock:
    response = mock_rest_response(body or {"data": {"viewer": {"login": "me"}}}, status_code)
    response.headers = {
        "X-RateLimit-Remaining": str(remaining),
        "X-RateLimit-Reset": str(int(datetime.now(timezone.utc).timestamp() + reset_in)),
    }
    return response


@pytest.mark.parametrize(
    "max_wait, reset_in, sleeps",
    [
        (0, 3600, False),
        (0, 5, False),
        (900, 3600, False),
        (900, 60, True),
    ],
)
def test_low_rate_limit_sleeps_only_within_the_clients_wait(max_wait, reset_in, sleeps):
    client = GithubClient(
        GithubCredentials(auth_type="pat", access_token="t"), max_rate_limit_wait=max_wait
    )
    with (
        patch.object(client.session, "get", return_value=rate_limited_response(200, 3, reset_in)),
        patch("memory.common.github.core.time.sleep") as sleep,
    ):
        client.get_repo("o", "r")

    assert sleep.called is sleeps


# GitHub reports a spent GraphQL budget either way.
SPENT_GRAPHQL = {
    "403": (403, None),
    "200 RATE_LIMITED": (200, {"data": None, "errors": [{"type": "RATE_LIMITED", "message": "API rate limit exceeded"}]}),
}


@pytest.mark.parametrize("status_code, body", SPENT_GRAPHQL.values(), ids=SPENT_GRAPHQL.keys())
@pytest.mark.parametrize("max_wait", [0, 900])
def test_exhausted_graphql_limit_past_the_wait_raises_without_sleeping(max_wait, status_code, body):
    client = GithubClient(
        GithubCredentials(auth_type="pat", access_token="t"), max_rate_limit_wait=max_wait
    )
    with (
        patch.object(client.session, "post", return_value=rate_limited_response(status_code, 0, 3600, body)),
        patch("memory.common.github.core.time.sleep") as sleep,
    ):
        with pytest.raises(GithubRateLimited):
            client._graphql("query { viewer { login } }")

    sleep.assert_not_called()


@pytest.mark.parametrize("status_code, body", SPENT_GRAPHQL.values(), ids=SPENT_GRAPHQL.keys())
def test_graphql_limit_still_spent_after_the_waits_raises(status_code, body):
    client = GithubClient(GithubCredentials(auth_type="pat", access_token="t"), max_rate_limit_wait=900)
    with (
        patch.object(client.session, "post", return_value=rate_limited_response(status_code, 0, 60, body)),
        patch("memory.common.github.core.time.sleep") as sleep,
    ):
        with pytest.raises(GithubRateLimited):
            client._graphql("query { viewer { login } }")

    assert sleep.call_count == 3
