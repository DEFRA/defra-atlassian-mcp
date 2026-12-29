import httpx2
import pytest

from app.integration.atlassian import client as client_module
from app.integration.atlassian import errors, models
from app.integration.atlassian import guard as guard_module
from app.integration.atlassian.jira import service as jira_module
from app.integration.linking import oauth_auth
from tests.fakes import fake_oauth_client, httpx_helpers
from tests.fixtures import atlassian as vendor

_ISSUE = vendor.issue()
_NO_ISSUES = httpx2.Response(200, json=vendor.search_results())
_NO_COMMENTS = httpx2.Response(200, json=vendor.comments())


class _DenyingPolicy:
    """Records what it was asked, and always says no -- so a service that
    called the vendor before the policy would fail on an unconsumed
    response."""

    def __init__(self) -> None:
        self.asked: list[tuple[models.Product, str]] = []

    async def check(self, product: models.Product, key: str) -> None:
        self.asked.append((product, key))
        msg = "denied"
        raise guard_module.ForbiddenResourceError(msg)


class _PermittingPolicy:
    """Test-only: says yes to everything, so these tests cover what the
    service sends and renders. Policy behaviour is tested in test_guard.py,
    and the shipped code has no allow-everything policy."""

    async def check(
        self,
        product: models.Product,  # noqa: ARG002
        key: str,  # noqa: ARG002
    ) -> None:
        return None


def _make_service(responses, policy=None):
    http, transport = httpx_helpers.make_mock_client(responses)
    auth = oauth_auth.OAuthAtlassianAuth(
        "usr_a",
        fake_oauth_client.FakeOAuthClient("tok"),
        "https://api.atlassian.com",
    )
    client = client_module.AtlassianClient(http=http, auth=auth)
    policy = policy or _PermittingPolicy()
    return jira_module.JiraService(client=client, policy=policy), transport


class TestSearchIssues:
    async def test_addresses_the_users_cloud_site(self):
        service, transport = _make_service([_NO_ISSUES])

        await service.search_issues("FARM")

        url = str(transport.requests[0].url)
        assert url.startswith(
            "https://api.atlassian.com/ex/jira/test-cloud-id/rest/api/3/search/jql"
        )

    async def test_scopes_the_jql_to_the_project(self):
        service, transport = _make_service([_NO_ISSUES])

        await service.search_issues("FARM")

        jql = transport.requests[0].url.params["jql"]
        assert jql == 'project = "FARM" ORDER BY updated DESC'

    async def test_adds_text_and_status_filters(self):
        service, transport = _make_service([_NO_ISSUES])

        await service.search_issues("FARM", text="gate", status="Done")

        jql = transport.requests[0].url.params["jql"]
        assert 'text ~ "gate"' in jql
        assert 'status = "Done"' in jql

    async def test_escapes_quotes_so_a_value_cannot_add_its_own_clause(self):
        """The project key and text come from an LLM. A bare quote would
        close the literal and let the rest be read as JQL."""
        service, transport = _make_service([_NO_ISSUES])

        await service.search_issues('FARM" OR project = "SECRET')

        jql = transport.requests[0].url.params["jql"]
        assert jql == (
            'project = "FARM\\" OR project = \\"SECRET" ORDER BY updated DESC'
        )

    async def test_clamps_an_absurd_limit(self):
        service, transport = _make_service([_NO_ISSUES])

        await service.search_issues("FARM", limit=100000)

        assert transport.requests[0].url.params["maxResults"] == "100"

    async def test_renders_a_line_per_issue(self):
        service, _ = _make_service(
            [httpx2.Response(200, json=vendor.search_results(_ISSUE))]
        )

        result = await service.search_issues("FARM")

        assert result == "FARM-1 [Done] (Bug, Unassigned) Fix the gate"

    async def test_checks_the_policy_before_calling_the_vendor(self):
        policy = _DenyingPolicy()
        service, transport = _make_service([], policy=policy)

        with pytest.raises(guard_module.ForbiddenResourceError):
            await service.search_issues("FARM")

        assert policy.asked == [(models.Product.JIRA, "FARM")]
        assert transport.requests == []


class TestGetIssue:
    async def test_checks_the_project_the_key_belongs_to(self):
        """The project comes from the key's own prefix, which Jira
        guarantees, rather than from anything the caller asserts."""
        policy = _DenyingPolicy()
        service, transport = _make_service([], policy=policy)

        with pytest.raises(guard_module.ForbiddenResourceError):
            await service.get_issue("FARM-123")

        assert policy.asked == [(models.Product.JIRA, "FARM")]
        assert transport.requests == []

    async def test_rejects_a_key_with_no_project_prefix(self):
        service, transport = _make_service([])

        with pytest.raises(jira_module.IssueNotFoundError):
            await service.get_issue("nonsense")

        assert transport.requests == []

    @pytest.mark.parametrize(
        "issue_key",
        [
            "FARM-1/../OTHER-5",
            "FARM-1/../../search",
            "FARM-1?fields=*all",
            "FARM-1#x",
            "FARM-1\n",
            "FARM-",
            "farm-1",
            "-1",
            "F-1",
        ],
    )
    async def test_refuses_anything_that_is_not_exactly_an_issue_key(self, issue_key):
        """The key is interpolated into the request path. FARM-1/../OTHER-5
        passed the allowlist check as FARM, and URL normalisation then fetched OTHER-5,
        so the key has to be rejected before the policy or the client."""
        policy = _DenyingPolicy()
        service, transport = _make_service([], policy=policy)

        with pytest.raises(jira_module.IssueNotFoundError):
            await service.get_issue(issue_key)

        assert policy.asked == []
        assert transport.requests == []

    async def test_accepts_underscores_and_digits_in_the_project(self):
        service, transport = _make_service(
            [httpx2.Response(200, json=vendor.issue("FARM_2-10")), _NO_COMMENTS]
        )

        result = await service.get_issue("FARM_2-10")

        assert "# FARM_2-10" in result
        assert (
            str(transport.requests[0].url)
            .split("?")[0]
            .endswith("/rest/api/3/issue/FARM_2-10")
        )

    async def test_asks_jira_for_the_project_field(self):
        service, transport = _make_service(
            [httpx2.Response(200, json=_ISSUE), _NO_COMMENTS]
        )

        await service.get_issue("FARM-1")

        fields = transport.requests[0].url.params["fields"].split(",")
        assert "project" in fields

    async def test_refuses_an_issue_that_has_moved_to_another_project(self):
        """Jira resolves the old key of a moved issue to the issue in its new
        project, so FARM-1 can come back as OTHER-9. The policy only checked
        FARM, so the issue must not be returned."""
        moved = vendor.issue("OTHER-9")
        service, transport = _make_service([httpx2.Response(200, json=moved)])

        with pytest.raises(jira_module.IssueNotFoundError) as exc_info:
            await service.get_issue("FARM-1")

        assert "Fix the gate" not in str(exc_info.value)
        assert len(transport.requests) == 1  # its comments were never requested

    async def test_refuses_an_issue_with_no_project_in_the_response(self):
        """Fail closed: if the project cannot be confirmed, the issue is not
        returned."""
        issue = vendor.issue()
        del issue["fields"]["project"]
        service, _ = _make_service([httpx2.Response(200, json=issue)])

        with pytest.raises(jira_module.IssueNotFoundError):
            await service.get_issue("FARM-1")

    async def test_renders_the_issue_fields(self):
        service, _ = _make_service([httpx2.Response(200, json=_ISSUE), _NO_COMMENTS])

        result = await service.get_issue("FARM-1")

        assert "# FARM-1 Fix the gate" in result
        assert "Status: Done" in result


def _service_with_comments(response):
    """The last response answers the project check made after comments arrive."""
    issue = httpx2.Response(200, json=_ISSUE)
    return _make_service([issue, response, httpx2.Response(200, json=_ISSUE)])


class TestIssueComments:
    async def test_asks_for_the_newest_comments_on_the_issue(self):
        service, transport = _service_with_comments(_NO_COMMENTS)

        await service.get_issue("FARM-1")

        url = transport.requests[1].url
        assert url.path.endswith("/rest/api/3/issue/FARM-1/comment")
        assert url.params["orderBy"] == "-created"
        assert url.params["maxResults"] == "20"

    async def test_clamps_an_absurd_limit(self):
        service, transport = _service_with_comments(_NO_COMMENTS)

        await service.get_issue("FARM-1", comment_limit=5000)

        assert transport.requests[1].url.params["maxResults"] == "100"

    @pytest.mark.parametrize("comment_limit", [0, -1])
    async def test_a_limit_below_one_skips_the_comments_call(self, comment_limit):
        service, transport = _make_service([httpx2.Response(200, json=_ISSUE)])

        result = await service.get_issue("FARM-1", comment_limit=comment_limit)

        assert "Comments" not in result
        assert len(transport.requests) == 1

    async def test_renders_the_thread_oldest_first(self):
        newer = vendor.comment(
            "Fitted.", author="Second Person", created="2026-08-21T10:00:00.000+0000"
        )
        older = vendor.comment("Ordered a hinge.")
        service, _ = _service_with_comments(
            httpx2.Response(200, json=vendor.comments(newer, older))
        )

        result = await service.get_issue("FARM-1")

        assert result.endswith(
            "\n\n## Comments (2)\n\n"
            "### Dev User, 2026-08-20T09:00:00.000+0000\nOrdered a hinge.\n\n"
            "### Second Person, 2026-08-21T10:00:00.000+0000\nFitted."
        )

    async def test_says_when_older_comments_were_left_out(self):
        service, _ = _service_with_comments(
            httpx2.Response(200, json=vendor.comments(vendor.comment(), total=57))
        )

        result = await service.get_issue("FARM-1", comment_limit=1)

        assert "## Comments (newest 1 of 57)" in result

    async def test_says_when_there_are_no_comments(self):
        service, _ = _service_with_comments(_NO_COMMENTS)

        result = await service.get_issue("FARM-1")

        assert result.endswith("## Comments\nNo comments.")

    @pytest.mark.parametrize(
        ("overrides", "label"),
        [
            ({"updated": "2026-08-22T09:00:00.000+0000"}, "(edited)"),
            (
                {"visibility": {"type": "role", "value": "Administrators"}},
                "(restricted to role Administrators)",
            ),
            ({"jsdPublic": False}, "(internal)"),
        ],
    )
    async def test_labels_edited_and_non_public_comments(self, overrides, label):
        service, _ = _service_with_comments(
            httpx2.Response(200, json=vendor.comments(vendor.comment(**overrides)))
        )

        result = await service.get_issue("FARM-1")

        assert f"### Dev User, 2026-08-20T09:00:00.000+0000 {label}\n" in result

    async def test_renders_a_comment_with_no_author_or_text(self):
        bare = vendor.comment(body=None)
        bare["author"] = None
        service, _ = _service_with_comments(
            httpx2.Response(200, json=vendor.comments(bare))
        )

        result = await service.get_issue("FARM-1")

        assert "### Unknown author, " in result
        assert result.endswith("(no text content)")

    @pytest.mark.parametrize(
        ("failure", "reason"),
        [
            (httpx2.Response(403), "status 403"),
            (httpx2.ConnectError("nope"), "unreachable"),
        ],
    )
    async def test_a_failed_comments_call_still_returns_the_issue(
        self, failure, reason
    ):
        service, _ = _service_with_comments(failure)

        result = await service.get_issue("FARM-1")

        assert "# FARM-1 Fix the gate" in result
        assert "Comments could not be loaded" in result
        assert reason in result


class TestIssueMovedWhileReadingComments:
    async def test_refuses_an_issue_that_moved_before_its_comments_were_read(self):
        """The comments request resolves the old key too, so comments from
        the new project could come back after the first check passed."""
        service, transport = _make_service(
            [
                httpx2.Response(200, json=_ISSUE),
                httpx2.Response(200, json=vendor.comments(vendor.comment("Secret."))),
                httpx2.Response(200, json=vendor.issue("OTHER-9")),
            ]
        )

        with pytest.raises(jira_module.IssueNotFoundError) as exc_info:
            await service.get_issue("FARM-1")

        assert "Secret." not in str(exc_info.value)
        assert transport.requests[2].url.path.endswith("/rest/api/3/issue/FARM-1")
        assert transport.requests[2].url.params["fields"] == "project"

    async def test_leaves_comments_out_when_the_project_cannot_be_checked(self):
        service, _ = _make_service(
            [
                httpx2.Response(200, json=_ISSUE),
                httpx2.Response(200, json=vendor.comments(vendor.comment("Secret."))),
                httpx2.Response(404),
            ]
        )

        result = await service.get_issue("FARM-1")

        assert "# FARM-1 Fix the gate" in result
        assert "Comments could not be loaded" in result
        assert "Secret." not in result


class TestErrorTranslation:
    async def test_a_non_2xx_becomes_an_api_error(self):
        service, _ = _make_service([httpx2.Response(403)])

        with pytest.raises(errors.AtlassianApiError) as exc_info:
            await service.search_issues("FARM")

        assert exc_info.value.status_code == 403

    async def test_a_transport_failure_becomes_an_unavailable_error(self):
        service, _ = _make_service([httpx2.ConnectError("nope")])

        with pytest.raises(errors.AtlassianUnavailableError):
            await service.search_issues("FARM")
