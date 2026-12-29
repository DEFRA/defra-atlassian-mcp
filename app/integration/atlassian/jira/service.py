import re
from typing import Any

from app.integration.atlassian import client as atlassian_client
from app.integration.atlassian import errors, models
from app.integration.atlassian import guard as guard_module
from app.integration.atlassian.content import adf

_DEFAULT_LIMIT = 25
_MAX_LIMIT = 100
DEFAULT_COMMENT_LIMIT = 20
_MAX_COMMENT_LIMIT = 100
_SEARCH_FIELDS = "summary,status,issuetype,assignee,updated"
_ISSUE_FIELDS = (
    "summary,status,issuetype,assignee,reporter,priority,updated,description,project"
)
# Anchored with \Z, not $, so a trailing newline cannot slip through. The key
# is interpolated into the request path, so anything beyond PROJECT-123 (a
# slash, a dot segment, a query string) must never reach the client.
_ISSUE_KEY = re.compile(r"(?P<project>[A-Z][A-Z0-9_]+)-[0-9]+\Z")


class IssueNotFoundError(Exception):
    """Raised when an issue key does not resolve to an issue."""


class JiraService:
    """Read-only Jira access, gated per project key.

    Every public method calls the access policy first, before credentials
    are fetched or any vendor call is made -- there is no path to Jira data
    that skips it.
    """

    def __init__(
        self,
        client: atlassian_client.AtlassianClient,
        policy: guard_module.AccessPolicy,
    ) -> None:
        self._client = client
        self._policy = policy

    async def search_issues(
        self,
        project_key: str,
        text: str | None = None,
        status: str | None = None,
        limit: int = _DEFAULT_LIMIT,
    ) -> str:
        await self._policy.check(models.Product.JIRA, project_key)

        clauses = [f"project = {_quote(project_key)}"]
        if text:
            clauses.append(f"text ~ {_quote(text)}")
        if status:
            clauses.append(f"status = {_quote(status)}")

        jql = " AND ".join(clauses) + " ORDER BY updated DESC"

        payload = await self._client.get(
            models.Product.JIRA,
            "/rest/api/3/search/jql",
            params={
                "jql": jql,
                "maxResults": _clamp(limit),
                "fields": _SEARCH_FIELDS,
            },
        )

        issues = payload.get("issues", [])
        if not issues:
            return f"No issues matched in {project_key}."

        return "\n".join(_render_issue_line(issue) for issue in issues)

    async def get_issue(
        self, issue_key: str, comment_limit: int = DEFAULT_COMMENT_LIMIT
    ) -> str:
        """Fetch one issue and its newest comments.

        The policy runs on the project in the key's own prefix, before any
        vendor call. That is not enough on its own: Jira resolves the old key
        of a moved issue to the issue in its new project. So the project on
        the returned issue is compared with the one that was checked, and a
        mismatch is reported as not found rather than leaking the issue.
        Comments carry no project of their own, so they are only requested
        once that check has passed, and the project is checked again after
        they arrive, in case the issue moved between the two requests.
        """
        project_key = project_key_of(issue_key)
        await self._policy.check(models.Product.JIRA, project_key)

        payload = await self._client.get(
            models.Product.JIRA,
            f"/rest/api/3/issue/{issue_key}",
            params={"fields": _ISSUE_FIELDS},
        )

        _check_project(payload, issue_key, project_key)

        rendered = _render_issue(payload)
        limit = max(0, min(comment_limit, _MAX_COMMENT_LIMIT))
        if limit == 0:
            return rendered

        comments = await self._comments_section(issue_key, project_key, limit)
        return f"{rendered}\n\n{comments}"

    async def _comments_section(
        self, issue_key: str, project_key: str, limit: int
    ) -> str:
        """The comments, or a line saying why they are missing. A failure
        here does not lose the issue: a scoped API token may be able to read
        issues but not comments. If the project cannot be read again, the
        comments are left out; if it has changed, the issue is refused."""
        try:
            payload = await self._client.get(
                models.Product.JIRA,
                f"/rest/api/3/issue/{issue_key}/comment",
                params={"orderBy": "-created", "maxResults": limit},
            )
            if payload.get("comments"):
                issue = await self._client.get(
                    models.Product.JIRA,
                    f"/rest/api/3/issue/{issue_key}",
                    params={"fields": "project"},
                )
                _check_project(issue, issue_key, project_key)
        except errors.AtlassianApiError as err:
            return (
                "## Comments\nComments could not be loaded "
                f"(Atlassian returned status {err.status_code})."
            )
        except errors.AtlassianUnavailableError:
            return (
                "## Comments\nComments could not be loaded (Atlassian is unreachable)."
            )

        return _render_comments(payload)


def _check_project(issue: dict[str, Any], issue_key: str, project_key: str) -> None:
    if _field(issue, "project", "key") != project_key:
        msg = f"{issue_key} is not an issue in {project_key}."
        raise IssueNotFoundError(msg)


def project_key_of(issue_key: str) -> str:
    """``FARM-123`` -> ``FARM``. Raises IssueNotFoundError for anything that
    is not exactly an issue key, so a malformed key never reaches the policy
    and a crafted one (``FARM-1/../OTHER-5``) never reaches the request
    path, where URL normalisation would address a different issue."""
    match = _ISSUE_KEY.match(issue_key)
    if match is None:
        msg = f"{issue_key} is not a Jira issue key (expected e.g. FARM-123)."
        raise IssueNotFoundError(msg)
    return match.group("project")


def _clamp(limit: int) -> int:
    return max(1, min(limit, _MAX_LIMIT))


def _quote(value: str) -> str:
    """Quote a JQL string literal. Both the backslash and the quote have to
    be escaped, in that order, or a crafted project name could close the
    literal and append its own clause."""
    escaped = value.replace("\\", "\\\\").replace('"', '\\"')
    return f'"{escaped}"'


def _field(issue: dict[str, Any], *path: str) -> str:
    value: Any = issue.get("fields", {})
    for key in path:
        if not isinstance(value, dict):
            return ""
        value = value.get(key)
    return str(value) if value is not None else ""


def _render_issue_line(issue: dict[str, Any]) -> str:
    key = issue.get("key", "")
    summary = _field(issue, "summary")
    status = _field(issue, "status", "name")
    issue_type = _field(issue, "issuetype", "name")
    assignee = _field(issue, "assignee", "displayName") or "Unassigned"
    return f"{key} [{status}] ({issue_type}, {assignee}) {summary}"


def _render_issue(issue: dict[str, Any]) -> str:
    lines = [
        f"# {issue.get('key', '')} {_field(issue, 'summary')}",
        f"Status: {_field(issue, 'status', 'name')}",
        f"Type: {_field(issue, 'issuetype', 'name')}",
        f"Priority: {_field(issue, 'priority', 'name')}",
        f"Assignee: {_field(issue, 'assignee', 'displayName') or 'Unassigned'}",
        f"Reporter: {_field(issue, 'reporter', 'displayName')}",
        f"Updated: {_field(issue, 'updated')}",
    ]

    description = adf.render(issue.get("fields", {}).get("description"))
    if description:
        lines.extend(["", "## Description", description])

    return "\n".join(lines)


def _render_comments(payload: dict[str, Any]) -> str:
    """Jira is asked for the newest comments first, so that the limit drops
    the oldest. They are shown oldest first, so the thread reads in order."""
    comments = payload.get("comments", [])
    if not comments:
        return "## Comments\nNo comments."

    shown = len(comments)
    total = payload.get("total", shown)
    count = f"newest {shown} of {total}" if total > shown else str(shown)

    return "\n\n".join(
        [
            f"## Comments ({count})",
            *(_render_comment(comment) for comment in reversed(comments)),
        ]
    )


def _render_comment(comment: dict[str, Any]) -> str:
    author = (comment.get("author") or {}).get("displayName") or "Unknown author"
    created = comment.get("created", "")

    notes = []
    if comment.get("updated", created) != created:
        notes.append("edited")
    visibility = comment.get("visibility")
    if visibility:
        kind = visibility.get("type", "")
        notes.append(f"restricted to {kind} {visibility.get('value', '')}".rstrip())
    if comment.get("jsdPublic") is False:
        notes.append("internal")

    suffix = f" ({', '.join(notes)})" if notes else ""
    body = adf.render(comment.get("body")) or "(no text content)"
    return f"### {author}, {created}{suffix}\n{body}"
