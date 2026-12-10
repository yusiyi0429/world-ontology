"""MCP 工具标注（#64）：tools/list 给出的标注和面对得上，标了只读的工具不走写路径。

只读当且仅当工具在所在面的 reads 里；写工具恰好在 DESTRUCTIVE、ADDITIVE 之一，只读的不标破坏性，谁都不标 openWorldHint。
经真实 MCP 会话写死的样例在 test_world_mcp_remote.py。不连数据库，HTTP 面是假的。
"""
from __future__ import annotations

from pathlib import Path
import re
from types import SimpleNamespace

import anyio
import httpx
import pytest

pytest.importorskip("mcp")
from mcp import types  # noqa: E402

from world_mcp.annotations import ADDITIVE, DESTRUCTIVE  # noqa: E402
from world_mcp.application import ApplicationTools, face as application_face, without_notifications  # noqa: E402
from world_mcp.server import CONTRACT_VERSIONS, PREPARE, Face, RunLog, WorldTools, face_for, narrowed  # noqa: E402

APPLICATION = application_face(face_for("world/0.3"))
# 本机入口三个版本的面与 /app/mcp 的面（没配飞书适配时去掉提醒工具的那一面也算）。
SERVED = {**{version: face_for(version) for version in CONTRACT_VERSIONS}, "app": APPLICATION,
          "app-without-notifications": without_notifications(APPLICATION)}
# 只读凭证收窄之后的面：列出的都是读工具。
FACES = {**SERVED, **{f"{name}-read-only": narrowed(face, "read") for name, face in SERVED.items()}}
UUID = "0b5a7e2c-7d4f-4c1e-9a55-3a4f1c2d9e06"
NO_CLIENT = SimpleNamespace(session=SimpleNamespace(client_params=None))
# 本人 2026-12-11 定的口径逐个判下来的破坏性写工具（依据见 PR #67 的评论）：撤回、驳回、吊销、停用，或覆盖、删掉现有内容。
# 写在这里而不是取 DESTRUCTIVE，挪错一个就失败。
DESTROYING = {
    "world_record_event", "world_revise_object", "world_start", "world_deliver", "world_route_issue", "world_return_issue",
    "world_app_submit_task_change", "world_app_submit_personal_action", "world_app_attach_work_request",
    "world_app_submit_work_item", "world_app_retry_work_item", "world_app_reject_work_item", "world_app_sources_revoke",
    "world_app_sources_reconcile", "world_app_sources_prepare_service_candidate",
    "world_app_sources_confirm_notification_binding", "world_app_sources_revoke_notification_binding",
    "world_app_sources_disable_notifications"}


def _tools(name: str, face: Face, http: httpx.AsyncClient, log_dir: Path) -> WorldTools:
    """入口实际用的那一种：/app/mcp 是 ApplicationTools，本机入口是 WorldTools。"""
    kind = ApplicationTools if name.startswith("app") else WorldTools
    return kind(http, RunLog(log_dir, face), face)


def _listed(name: str, log_dir: Path) -> list:
    async def listing():
        async with httpx.AsyncClient(base_url="https://world.invalid",
                                     transport=httpx.MockTransport(lambda request: httpx.Response(404))) as http:
            return (await _tools(name, FACES[name], http, log_dir).list_tools(NO_CLIENT, None)).tools
    return anyio.run(listing)


@pytest.mark.parametrize("name", FACES)
def test_every_listed_tool_is_read_only_exactly_when_its_face_reads_it_and_a_write_says_whether_it_destroys(
        name, tmp_path) -> None:
    face = FACES[name]
    listed = _listed(name, tmp_path)
    assert [tool.name for tool in listed] == list(face.tools)
    for tool in listed:
        shown = tool.annotations and tool.annotations.model_dump(by_alias=True, exclude_none=True)
        expected = {"readOnlyHint": True} if tool.name in face.reads else {
            "readOnlyHint": False, "destructiveHint": tool.name in DESTROYING}
        assert shown == expected, tool.name


def test_each_write_tool_on_any_face_is_classified_once_and_nothing_else_is() -> None:
    reads = {tool for face in SERVED.values() for tool in face.tools if tool in face.reads}
    writes = {tool for face in SERVED.values() for tool in face.tools if tool not in face.reads}
    assert not reads & writes, "同名工具在各面上要么都读、要么都写"
    assert not DESTRUCTIVE & ADDITIVE
    assert DESTRUCTIVE | ADDITIVE == writes


def _example(schema: dict):
    """按 schema 造一份能过校验的最小参数，只填必填项：带 pattern 的字符串都是 id。"""
    kinds = schema.get("type", "object")
    kind = kinds if isinstance(kinds, str) else next(kind for kind in kinds if kind != "null")
    if "enum" in schema:
        return schema["enum"][0]
    if kind == "object":
        return {key: _example(schema["properties"][key]) for key in schema.get("required", [])}
    if kind == "array":
        return []
    if kind == "integer":
        return schema.get("minimum", 1)
    if "pattern" in schema:
        return UUID
    return "2026-12-11T00:00:00Z" if schema.get("format") == "date-time" else "x" * schema.get("minLength", 1)


def _template(path: str) -> re.Pattern[str]:
    return re.compile(re.sub(r"\\\{[a-z_]+\\\}", "[^/]+", re.escape(path)))


READS = [(name, tool) for name, face in SERVED.items() for tool in face.tools if tool in face.reads]


@pytest.mark.parametrize("name, tool", READS, ids=[f"{name}:{tool}" for name, tool in READS])
def test_a_tool_marked_read_only_sends_no_commit_and_no_application_write(name, tool, tmp_path) -> None:
    """HTTP 面答什么都照单收（准备记录答空基线，好让它走到底）：发出去的请求除了 GET，只有这个工具自己的读端点，
    没有提交（POST /v1/actions）、写工具的路径或别的写口。"""
    face, sent = SERVED[name], []

    def reply(request: httpx.Request) -> httpx.Response:
        sent.append((request.method, request.url.path))
        return httpx.Response(200, json={"expected_versions": []} if request.url.path == PREPARE else {})

    async def call():
        async with httpx.AsyncClient(base_url="https://world.invalid", transport=httpx.MockTransport(reply)) as http:
            tools = _tools(name, face, http, tmp_path)
            return await tools.call_tool(NO_CLIENT, types.CallToolRequestParams(
                name=tool, arguments=_example(face.tools[tool][1])))

    result = anyio.run(call)
    assert sent, result.content[0].text
    method, path = face.reads[tool][:2]
    own = _template(path)
    assert not [(sent_method, sent_path) for sent_method, sent_path in sent
                if sent_method != "GET" and not (sent_method == method and own.fullmatch(sent_path))]
