import asyncio

import httpx2
import pytest

from app.integration.atlassian import client as client_module
from app.integration.atlassian import guard, models, ports, startup_check
from tests.fakes import httpx_helpers


class _Auth:
    async def authorize(
        self,
        product: models.Product,  # noqa: ARG002
    ) -> ports.RequestAuth:
        return ports.RequestAuth(base_url="https://site", headers={})


def _run(responses, jira="", confluence=""):
    http, transport = httpx_helpers.make_mock_client(responses)
    client = client_module.AtlassianClient(http=http, auth=_Auth())
    allowlist = guard.StaticAllowlistSource(
        guard.parse_key_list(jira, models.Product.JIRA, env_var="J"),
        guard.parse_key_list(confluence, models.Product.CONFLUENCE, env_var="C"),
    )
    return startup_check.run(client, allowlist), transport


def _ok(json=None):
    return httpx2.Response(200, json=json or {})


def _html():
    return httpx2.Response(200, text="<html>Down for maintenance</html>")


class _HangingTransport(httpx2.AsyncBaseTransport):
    """Never answers, like a host that accepts the connection and stalls."""

    def __init__(self) -> None:
        self.requests: list[httpx2.Request] = []

    async def handle_async_request(self, request: httpx2.Request) -> httpx2.Response:
        self.requests.append(request)
        await asyncio.Event().wait()
        raise AssertionError  # pragma: no cover


class TestCredentials:
    async def test_checks_jira_myself_when_jira_keys_are_listed(self):
        check, transport = _run([_ok(), _ok()], jira="FARM")

        await check

        assert transport.requests[0].url.path == "/rest/api/3/myself"

    async def test_checks_confluence_when_only_spaces_are_listed(self):
        check, transport = _run([_ok(), _ok({"results": [{}]})], confluence="ENG")

        await check

        assert transport.requests[0].url.path == "/wiki/rest/api/user/current"

    async def test_a_401_is_fatal(self):
        check, transport = _run([httpx2.Response(401)], jira="FARM")

        with pytest.raises(
            startup_check.StartupCheckError, match="ATLASSIAN_API_TOKEN"
        ):
            await check

        assert len(transport.requests) == 1

    @pytest.mark.parametrize(
        "failure",
        [httpx2.Response(403), httpx2.Response(503), httpx2.ConnectError("x")],
    )
    async def test_anything_else_only_warns(self, failure, caplog):
        """A missing read-user scope (403) or an outage must not stop the
        server."""
        check, _ = _run([failure, _ok()], jira="FARM")

        with caplog.at_level("WARNING"):
            await check

        assert caplog.records

    @pytest.mark.parametrize("failure", [httpx2.ConnectError("x"), _html()])
    async def test_no_usable_answer_skips_the_key_probes(self, failure, caplog):
        """An outage, or an HTML page in place of JSON, warns and continues
        rather than spending a request per key."""
        check, transport = _run([failure], jira="AICE,FARM", confluence="ENG")

        with caplog.at_level("WARNING"):
            await check

        assert len(transport.requests) == 1
        assert caplog.records


class TestDeadline:
    async def test_a_stalled_atlassian_cannot_hold_up_startup(self, caplog):
        transport = _HangingTransport()
        client = client_module.AtlassianClient(
            http=httpx2.AsyncClient(transport=transport), auth=_Auth()
        )
        allowlist = guard.StaticAllowlistSource(frozenset({"FARM"}), frozenset())

        with caplog.at_level("WARNING"):
            await asyncio.wait_for(
                startup_check.run(client, allowlist, deadline_seconds=0.05),
                timeout=5,
            )

        assert len(transport.requests) == 1
        assert "did not finish" in caplog.text


class TestKeyProbes:
    async def test_probes_each_listed_key(self):
        check, transport = _run(
            [_ok(), _ok(), _ok(), _ok({"results": [{}]})],
            jira="AICE,FARM",
            confluence="ENG",
        )

        await check

        paths = [r.url.path for r in transport.requests[1:]]
        assert paths == [
            "/rest/api/3/project/AICE",
            "/rest/api/3/project/FARM",
            "/wiki/api/v2/spaces",
        ]
        assert transport.requests[3].url.params["keys"] == "ENG"

    async def test_an_unknown_jira_key_warns_without_failing(self, caplog):
        check, _ = _run([_ok(), httpx2.Response(404)], jira="FARM")

        with caplog.at_level("WARNING"):
            await check

        assert "FARM" in caplog.text

    async def test_an_unknown_space_warns_without_failing(self, caplog):
        check, _ = _run([_ok(), _ok({"results": []})], confluence="ENG")

        with caplog.at_level("WARNING"):
            await check

        assert "ENG" in caplog.text

    async def test_no_warning_when_everything_resolves(self, caplog):
        check, _ = _run(
            [_ok(), _ok(), _ok({"results": [{}]})], jira="FARM", confluence="ENG"
        )

        with caplog.at_level("WARNING"):
            await check

        assert caplog.text == ""

    @pytest.mark.parametrize(
        "response",
        [_html(), _ok(["not", "an", "object"]), _ok({"results": "nope"})],
    )
    async def test_a_malformed_spaces_response_warns_without_failing(
        self, response, caplog
    ):
        check, _ = _run([_ok(), response], confluence="ENG")

        with caplog.at_level("WARNING"):
            await check

        assert "ENG" in caplog.text
