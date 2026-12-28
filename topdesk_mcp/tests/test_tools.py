import asyncio
import importlib
import json
import pytest
import requests
from fastmcp import Client
from fastmcp.exceptions import ToolError
from urllib.parse import urlparse
from topdesk_mcp import _topdesk_sdk

UUID = "0a1b2c3d-1111-2222-3333-444455556666"
REASON = "0a1b2c3d-7777-8888-9999-444455556666"
NUMBER = "I2401-001"
INCIDENT = {"id": UUID, "number": NUMBER, "briefDescription": "Printer is broken"}
INCIDENT_PATHS = [(NUMBER, "/tas/api/incidents/number/" + NUMBER), (UUID, "/tas/api/incidents/id/" + UUID)]
PAGE = [{"id": "1"}, {"id": "2"}]


class FakeTopdesk:
    """
    Stands in for the network: records every request and returns the prepared answers, the last one repeatedly.
    An answer is a status code with a body, or a function that returns both.
    """

    def __init__(self):
        self.answers = []
        self.requests = []

    def send(self, request):
        body = json.loads(request.body) if request.body else None
        self.requests.append((request.method, urlparse(request.url).path, body))
        answer = self.answers.pop(0) if len(self.answers) > 1 else self.answers[0]
        status_code, body = answer() if callable(answer) else answer
        response = requests.Response()
        response.status_code = status_code
        response.url = request.url
        response.request = request
        response.headers['Content-Type'] = 'application/json'
        response._content = b"" if body is None else json.dumps(body).encode()
        return response


@pytest.fixture
def topdesk(monkeypatch):
    fake = FakeTopdesk()
    monkeypatch.setattr(requests.adapters.HTTPAdapter, 'send', lambda adapter, request, **kwargs: fake.send(request))
    return fake


@pytest.fixture
def client():
    return _topdesk_sdk.connect("https://test.topdesk.net", "user", "secret")


@pytest.fixture
def call_tool(monkeypatch):
    for name, value in (("URL", "https://test.topdesk.net"), ("USERNAME", "user"), ("PASSWORD", "secret")):
        monkeypatch.setenv("TOPDESK_" + name, value)
    server = importlib.import_module("topdesk_mcp.main")

    def call(name, **arguments):
        async def run():
            async with Client(server.mcp) as mcp_client:
                return (await mcp_client.call_tool(name, arguments)).structured_content
        return asyncio.run(run())
    return call


class TestChanges:
    @pytest.mark.parametrize("tool, arguments, method, path, body", [
        ("topdesk_escalate_incident", {'incident_id': NUMBER, 'reason_id': REASON},
         "PUT", "incidents/number/{}/escalate".format(NUMBER), {"id": REASON}),
        ("topdesk_deescalate_incident", {'incident_id': NUMBER, 'reason_id': REASON},
         "PUT", "incidents/number/{}/deescalate".format(NUMBER), {"id": REASON}),
        ("topdesk_archive_incident", {'incident_id': NUMBER}, "PUT", "incidents/number/{}/archive".format(NUMBER), {}),
        ("topdesk_archive_person", {'person_id': UUID}, "PUT", "persons/id/{}/archive".format(UUID), {}),
        ("topdesk_register_timespent_on_incident", {'incident_id': NUMBER, 'time_spent': 15},
         "POST", "incidents/number/{}/timespent".format(NUMBER), {"timeSpent": 15}),
    ])
    def test_tool_sends_the_request(self, topdesk, call_tool, tool, arguments, method, path, body):
        topdesk.answers = [(200, {"id": UUID})]
        assert call_tool(tool, **arguments) == {"id": UUID}
        assert topdesk.requests == [(method, "/tas/api/" + path, body)]

    # The reason is optional in the API: TOPdesk uses its default reason, if there is one.
    @pytest.mark.parametrize("reason_id, body", [(None, {}), (REASON, {"id": REASON})])
    @pytest.mark.parametrize("incident, path", INCIDENT_PATHS)
    @pytest.mark.parametrize("action", ["archive", "escalate", "deescalate"])
    def test_reason_is_optional(self, topdesk, client, action, incident, path, reason_id, body):
        topdesk.answers = [(200, INCIDENT)]
        assert getattr(client.incident, action)(incident, reason_id) == INCIDENT
        assert topdesk.requests == [("PUT", "{}/{}".format(path, action), body)]

    @pytest.mark.parametrize("reason_id, body", [(None, {}), (REASON, {"id": REASON})])
    @pytest.mark.parametrize("kind", ["person", "operator", "operatorgroup"])
    def test_reason_is_optional_for_other_records(self, topdesk, client, kind, reason_id, body):
        topdesk.answers = [(200, {"id": UUID})]
        assert getattr(client, kind).archive(UUID, reason_id) == {"id": UUID}
        assert topdesk.requests == [("PUT", "/tas/api/{}s/id/{}/archive".format(kind, UUID), body)]

    def test_deleted_action_is_reported_as_success(self, topdesk, call_tool):
        topdesk.answers = [(204, None)]
        assert call_tool("topdesk_delete_incident_action", incident_id=NUMBER, action_id=UUID) == {'result': "Success"}
        assert topdesk.requests == [("DELETE", "/tas/api/incidents/number/{}/actions/{}".format(NUMBER, UUID), None)]

    def test_refused_deletion_is_reported_as_error(self, topdesk, call_tool):
        topdesk.answers = [(403, [{"message": "No permission"}])]
        with pytest.raises(ToolError, match="'topdesk_delete_incident_action': Forbidden"):
            call_tool("topdesk_delete_incident_action", incident_id=NUMBER, action_id=UUID)


class TestUnknownIncident:
    @pytest.mark.parametrize("tool, arguments", [
        ("topdesk_get_incident", {}),
        ("topdesk_get_incident", {'concise': False}),
        ("topdesk_get_complete_incident_overview", {}),
    ])
    def test_error_of_topdesk_is_passed_on(self, topdesk, call_tool, tool, arguments):
        topdesk.answers = [(404, [{"message": "The incident cannot be found"}])]
        result = call_tool(tool, incident_id=NUMBER, **arguments)
        assert "Not Found" in result['error']
        assert result['status_code'] == 404
        assert "The incident cannot be found" in result['details']
        assert topdesk.requests == [("GET", "/tas/api/incidents/number/" + NUMBER, None)]

    @pytest.mark.parametrize("incident, path", INCIDENT_PATHS)
    def test_existing_incident_is_returned(self, topdesk, client, incident, path):
        topdesk.answers = [(200, {**INCIDENT, "optionalFields1": {}, "closedDate": None})]
        assert client.incident.get(incident)['optionalFields1'] == {}
        assert client.incident.get_concise(incident) == INCIDENT
        assert topdesk.requests == [("GET", path, None)] * 2


class TestNoContent:
    @pytest.mark.parametrize("read", [
        lambda c: c.incident.timespent.get(NUMBER),
        lambda c: c.incident.action.get_list(NUMBER),
        lambda c: c.incident.request.get_list(NUMBER),
        lambda c: c.incident.get_progress_trail(NUMBER),
        lambda c: c.incident.escalation_reasons(),
        lambda c: c.incident.deescalation_reasons(),
        lambda c: c.incident.attachments.download_attachments(NUMBER),
        lambda c: c.operator.get_list(query="surName==none"),
        lambda c: c.operator.get_operatorgroups(UUID),
        lambda c: c.person.get_list(query="surName==none"),
    ])
    def test_nothing_found_is_an_empty_list(self, topdesk, client, read):
        topdesk.answers = [(204, None)]
        assert read(client) == []
        assert len(topdesk.requests) == 1

    def test_overview_without_progress_trail_and_attachments(self, topdesk, call_tool):
        topdesk.answers = [(200, INCIDENT), (204, None)]
        overview = call_tool("topdesk_get_complete_incident_overview", incident_id=NUMBER)
        assert overview == {'incident': INCIDENT, 'progress_trail': [], 'attachments': []}

    @pytest.mark.parametrize("write", [
        lambda c: c.incident.action.delete(NUMBER, UUID),
        lambda c: c.incident.unarchive(NUMBER),
        lambda c: c.incident.patch(NUMBER, action="Done"),
        lambda c: c.incident.timespent.register(NUMBER, 5),
    ])
    def test_changes_still_report_success(self, topdesk, client, write):
        topdesk.answers = [(204, None)]
        assert write(client) == "Success"


class TestPages:
    """The pages of a query must never end up in the result of another query."""

    def test_empty_last_page(self, topdesk, client):
        topdesk.answers = [(206, PAGE), (204, None)]
        assert client.incident.action.get_list(NUMBER) == PAGE
        assert client.incident.action.get_list(NUMBER) == []

    def test_error_on_a_later_page(self, topdesk, client):
        """The caller gets the error instead of an incomplete list."""
        topdesk.answers = [(206, PAGE), (500, {"message": "down"}), (200, [{"id": "3"}])]
        assert client.incident.action.get_list(NUMBER).startswith("Server Error 500")
        assert client.incident.action.get_list(NUMBER) == [{"id": "3"}]

    def test_connection_lost_on_a_later_page(self, topdesk, client):
        def connection_lost():
            raise requests.ConnectionError("lost")
        topdesk.answers = [(206, PAGE), connection_lost, (200, [{"id": "3"}])]
        with pytest.raises(requests.ConnectionError):
            client.incident.action.get_list(NUMBER)
        assert client.incident.action.get_list(NUMBER) == [{"id": "3"}]

    def test_two_queries_at_the_same_time(self, topdesk, client):
        """FastMCP runs the tools in threads, so another query can run between two pages of the first one."""
        other_results = []

        def answer_after_another_query():
            topdesk.answers = [(200, [{"id": "other"}])]
            other_results.extend(client.incident.action.get_list(NUMBER))
            return 200, [{"id": "3"}]
        topdesk.answers = [(206, PAGE), answer_after_another_query]
        assert client.incident.action.get_list(NUMBER) == PAGE + [{"id": "3"}]
        assert other_results == [{"id": "other"}]
