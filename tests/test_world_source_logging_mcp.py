"""Source privacy at the remote MCP/HTTP boundary, without a database or network."""
import json
from types import SimpleNamespace
from uuid import uuid4

import anyio
import httpx
import pytest

pytest.importorskip("mcp")
from mcp import types  # noqa: E402
from mcp.server.auth.middleware.bearer_auth import AuthenticatedUser  # noqa: E402
from mcp.server.auth.provider import AccessToken  # noqa: E402
from starlette.requests import Request  # noqa: E402

from world_mcp.application import NOTIFICATION_CONNECTION  # noqa: E402
from world_mcp.remote import RemoteTools  # noqa: E402


SELECTION, OBJECT, EVENT = (str(uuid4()) for _ in range(3))
REF = f"{OBJECT}@3"
PRIVATE = f"仅限来源的私密摘录 {REF} event:{EVENT}"
CLIENT = {"name": "source-privacy-test", "version": "1"}
PRINCIPAL = f"{uuid4()}/{uuid4()}"
INCREMENT = {"source_id": "source:1", "snapshot_version": "snapshot:2", "batch_id": "batch:3", "items": [
    {"item_id": "item:1", "item_version": "v1", "classification": "fact", "quote": PRIVATE, "value": PRIVATE}]}
ARGUMENTS = {"selection_id": SELECTION, "selection_version": 1, "increment": INCREMENT}
METADATA = {"selection_id": SELECTION, "selection_version": 1, "source_id": "source:1",
            "snapshot_version": "snapshot:2", "batch_id": "batch:3",
            "items": [{"item_id": "item:1", "item_version": "v1"}]}
REPLY = {"object_id": OBJECT, "version": 3, "ref": REF, "blocks": [{"text": PRIVATE}], "events": [
    {"event_id": EVENT, "occurred_at": "2026-10-29T01:00:00Z", "content": {"text": PRIVATE}}]}


class Session:
    """mcp 2.2 的 ServerSession 每个请求新建，同一会话的请求共用背后的 Connection；这里一个对象兼作两者。"""
    client_params = SimpleNamespace(client_info=types.Implementation(**CLIENT))
    _connection = property(lambda self: self)


def call(tmp_path, name, arguments, response):
    requests = []

    def reply(request):
        if request.url.path == NOTIFICATION_CONNECTION:  # 选面时问的提醒连接（A29）：照配置了提醒答，不算转发
            return httpx.Response(200, json={"status": "unverified"})
        requests.append(request)
        return response

    async def run():
        token = AccessToken(token="fake-source-test-token", client_id="test-client", scopes=[], subject=PRINCIPAL,
                            claims={"access_level": "full"})
        ctx = SimpleNamespace(session=Session(), request=Request({"type": "http", "user": AuthenticatedUser(token)}))
        async with httpx.AsyncClient(base_url="https://world.invalid", transport=httpx.MockTransport(reply)) as http:
            remote = RemoteTools(http, tmp_path, "world/0.3")
            result = await remote.call_tool(ctx, types.CallToolRequestParams(name=name, arguments=arguments))
            tools = await remote.tools_for(ctx)
            return result, requests, json.loads(tools.log.path.read_text())

    return anyio.run(run)


def assert_source_log(line, result, metadata):
    logged = json.dumps(line, ensure_ascii=False)
    assert all(secret not in logged for secret in (PRIVATE, REF, EVENT))
    assert line["arguments"] == metadata
    assert line["refs"] == line["event_ids"] == []
    if "read_refs" in line:
        assert line["read_refs"] == line["read_event_ids"] == []
    assert line["chars"] == len(result.content[0].text)
    assert line["client"] == CLIENT and line["principal"] == PRINCIPAL
    assert line["at"] and line["session"] and line["seq"] == 1


@pytest.mark.parametrize("coerce", [False, True])
@pytest.mark.parametrize("status", [200, 403])
def test_source_ingest_logs_metadata_and_returns_the_original_response(tmp_path, coerce, status):
    arguments = {**ARGUMENTS, "selection_version": "1"} if coerce else ARGUMENTS
    body = REPLY if status == 200 else {**REPLY, "error": {"code": "SOURCE_REVOKED", "message": PRIVATE}}
    response = httpx.Response(status, json=body)
    result, requests, line = call(tmp_path, "world_app_sources_ingest", arguments, response)
    assert result.is_error == (status == 403)
    assert result.content[0].text == response.text and result.structured_content == body
    assert len(requests) == 1 and requests[0].method == "POST"
    assert requests[0].url.path == f"/v1/world-app/sources/{SELECTION}/imports"
    assert json.loads(requests[0].content) == {key: value for key, value in ARGUMENTS.items() if key != "selection_id"}
    assert_source_log(line, result, METADATA)
    assert line["status"] == status and line["error_code"] == ("SOURCE_REVOKED" if status == 403 else None)
    assert line["coerced"] == (["selection_version"] if coerce else [])


@pytest.mark.parametrize("status", [200, 403])
def test_source_reads_do_not_extract_private_response_references_or_event_ids(tmp_path, status):
    body = REPLY if status == 200 else {**REPLY, "error": {"code": "SOURCE_REVOKED", "message": PRIVATE}}
    response = httpx.Response(status, json=body)
    arguments = {"selection_id": SELECTION, "version": 2}
    result, requests, line = call(tmp_path, "world_app_sources_read", arguments, response)
    assert result.is_error == (status == 403)
    assert result.content[0].text == response.text and result.structured_content == body
    assert len(requests) == 1 and requests[0].method == "GET"
    assert requests[0].url.path == f"/v1/world-app/sources/{SELECTION}"
    assert dict(requests[0].url.params) == {"version": "2"}
    assert_source_log(line, result, arguments)
    assert line["read_refs"] == line["read_event_ids"] == []
    assert line["status"] == status and line["error_code"] == ("SOURCE_REVOKED" if status == 403 else None)


@pytest.mark.parametrize("status", [200, 403])
def test_finding_candidates_by_name_logs_neither_the_name_nor_the_candidates(tmp_path, status):
    """#66：查找的名字可能来自会议原文，候选带回标题与别名；都原样转发、交还调用方，日志的参数只剩 selection_id。"""
    body = {"selection_id": SELECTION, "selection_version": 1, "name": PRIVATE, "truncated": False, "candidates": [
        {"ref": REF, "type": "Task", "title": PRIVATE, "match": "similar", "matched_on": "alias",
         "matched_text": PRIVATE, "score": 0.8}]} if status == 200 else {
        "error": {"code": "SOURCE_AUTHORIZATION_CHANGED", "message": PRIVATE}}
    response = httpx.Response(status, json=body)
    result, requests, line = call(tmp_path, "world_app_sources_find_candidates",
                                  {"selection_id": SELECTION, "name": PRIVATE, "limit": 5}, response)
    assert result.is_error == (status == 403)
    assert result.content[0].text == response.text and result.structured_content == body
    assert len(requests) == 1 and requests[0].method == "GET"
    assert requests[0].url.path == f"/v1/world-app/sources/{SELECTION}/candidates"
    assert dict(requests[0].url.params) == {"name": PRIVATE, "limit": "5"}
    assert_source_log(line, result, {"selection_id": SELECTION})
    assert line["status"] == status
    assert line["error_code"] == ("SOURCE_AUTHORIZATION_CHANGED" if status == 403 else None)


@pytest.mark.parametrize("increment", [PRIVATE, {**INCREMENT, "items": [
    {"item_id": "item:1", "item_version": "v1", "classification": PRIVATE, "quote": PRIVATE}]}],
                         ids=["unparseable", "invalid-structure"])
def test_invalid_source_arguments_and_error_text_do_not_enter_logs(tmp_path, increment):
    result, requests, line = call(tmp_path, "world_app_sources_ingest", {**ARGUMENTS, "increment": increment},
                                  httpx.Response(500))
    assert result.is_error and requests == []
    error = json.loads(result.content[0].text)["error"]
    assert error["code"] == "INVALID_ARGUMENTS" and PRIVATE in error["message"]
    metadata = {"selection_id": SELECTION, "selection_version": 1} if isinstance(increment, str) else METADATA
    assert_source_log(line, result, metadata)
    assert line["status"] is None and line["error_code"] == "INVALID_ARGUMENTS"


def test_unknown_source_tools_still_project_rejected_arguments(tmp_path):
    result, requests, line = call(tmp_path, "world_app_sources_unknown", {"selection_id": SELECTION, "body": PRIVATE},
                                  httpx.Response(500))
    assert result.is_error and requests == []
    assert_source_log(line, result, {"selection_id": SELECTION})
    assert line["error_code"] == "INVALID_ARGUMENTS"


def test_non_source_tools_keep_normal_logging(tmp_path):
    response = httpx.Response(200, json=REPLY)
    result, requests, line = call(tmp_path, "world_find_events", {"q": PRIVATE}, response)
    assert not result.is_error
    assert result.content[0].text == response.text and result.structured_content == REPLY
    assert len(requests) == 1 and requests[0].url.path == "/v1/world/events"
    assert dict(requests[0].url.params) == {"q": PRIVATE}
    assert line["arguments"] == {"q": PRIVATE} and line["refs"] == sorted([REF, f"event:{EVENT}"])
    assert line["event_ids"] == [EVENT]
    assert line["read_refs"] == [REF] and line["read_event_ids"] == [EVENT]
    assert line["chars"] == len(response.text) and line["client"] == CLIENT and line["principal"] == PRINCIPAL
