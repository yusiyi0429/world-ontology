"""远程 MCP（ADR-0017 决定一，#262）：进程内起 world-mcp-remote 的 ASGI 应用，让它打一个假的 HTTP 面。

只挂本人应用 /app/mcp（ADR-0018）：老入口 /mcp 与它的受保护资源元数据 2026-11-18 下线（A13），进程答 404。
断言：不带凭证或凭证不对是 401，WWW-Authenticate 指向受保护资源元数据；元数据给出受保护资源与授权服务；每个会话用
自己带来的凭证转发、按 scope 选面、只读凭证只有读工具；会话绑定开它的凭证；HTTP 面连不上是 503；运行日志记主体；
User-Agent 带客户端报的名字。MCP 2026-07-28（Claude Code 走的，没有会话、每个请求一个新 Connection）：选面按凭证记 10 分钟，
追踪的 session 按 threadId 或按主体加客户端 15 分钟分段。不连数据库，也不启动真 API。
"""
from __future__ import annotations

from datetime import datetime, timezone
import hashlib
import importlib.util
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import socket
import threading
import time
from types import SimpleNamespace
from uuid import uuid4

import pytest

pytest.importorskip("mcp")
import httpx  # noqa: E402
import httpx2  # noqa: E402
import uvicorn  # noqa: E402
from mcp import ClientSession, types  # noqa: E402
from mcp.client.streamable_http import streamable_http_client  # noqa: E402
from mcp.server.auth.middleware.bearer_auth import AuthenticatedUser  # noqa: E402
from mcp.server.auth.provider import AccessToken  # noqa: E402
import anyio  # noqa: E402
from starlette.applications import Starlette  # noqa: E402
from starlette.requests import Request  # noqa: E402

from memory_service_runtime.governed.errors import RETRY, GovernedError  # noqa: E402
from world_mcp import source_notifications, toolsets, tracing  # noqa: E402
from world_mcp.remote import FACE_SECONDS, RemoteTools, create_app  # noqa: E402
from world_mcp.server import LOG_RETENTION_DAYS  # noqa: E402

ROOT = Path(__file__).resolve().parents[1]
_spec = importlib.util.spec_from_file_location("mcp_tool_budget", ROOT / "scripts/mcp_tool_budget.py")
budget = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(budget)

OBJ = "0b5a7e2c-7d4f-4c1e-9a55-3a4f1c2d9e06"
SCOPE = "7c5a7e2c-7d4f-4c1e-9a55-3a4f1c2d9e06"
TENANT, COMPANY = str(uuid4()), str(uuid4())
COMPANY_NAME = "示例公司（ExampleCo）"
RECEIPT, FACT_EVENT = "dc5a7e2c-7d4f-4c1e-9a55-3a4f1c2d9e06", "ec5a7e2c-7d4f-4c1e-9a55-3a4f1c2d9e06"
PEOPLE = {"remote-full-token-for-tests": ("human", "full", "8c5a7e2c-7d4f-4c1e-9a55-3a4f1c2d9e06"),
          "remote-read-token-for-tests": ("human", "read", "9c5a7e2c-7d4f-4c1e-9a55-3a4f1c2d9e06"),
          "remote-other-token-for-tests": ("agent", "full", "ac5a7e2c-7d4f-4c1e-9a55-3a4f1c2d9e06"),
          "remote-empty-token-for-tests": ("human", "full", "bc5a7e2c-7d4f-4c1e-9a55-3a4f1c2d9e06"),
          # 和 FULL 同一个主体的另一枚凭证：选面按凭证记，不按主体
          "remote-full-second-token-for-tests": ("human", "full", "8c5a7e2c-7d4f-4c1e-9a55-3a4f1c2d9e06"),
          # 和 READ 同一个主体的另一枚只读凭证：同一个进程里另选一次面
          "remote-read-second-token-for-tests": ("human", "read", "9c5a7e2c-7d4f-4c1e-9a55-3a4f1c2d9e06")}
FULL, READ, OTHER, EMPTY, SECOND, READ_SECOND = PEOPLE
SERVICE = {"version": "0.11.1", "build": "20261113.1"}
READ_TOOLS = {"world_get_object", "world_get_context", "world_get_events", "world_get_state", "world_list_objects",
              "world_find_events", "world_pending_gates", "world_get_connection", "world_prepare_record",
              "world_get_action_receipt", "world_get_company_context", "world_get_roster"}
# 来源提醒（A29）：HTTP 面现有的连接状态端点与那 11 个提醒工具
CONNECTION = "/v1/world-app/source-notifications/connection"
NOTIFICATIONS = set(source_notifications.TOOLS)
# world-mcp 自己答忙时的两句，和 HTTP 面答忙的逐字相同（A33）
BUSY_RETRY = {"read": RETRY["SERVICE_BUSY"].read, "write": RETRY["SERVICE_BUSY"].write}


class FakeApi(ThreadingHTTPServer):
    def __init__(self) -> None:
        super().__init__(("127.0.0.1", 0), Handler)
        self.seen: list[tuple[str, str, str]] = []  # (路径, Authorization, User-Agent)
        self.busy = False  # 认凭证的 whoami 回 503 SERVICE_BUSY
        self.list_busy = 0  # 接下来这么多次列对象回 503 SERVICE_BUSY
        self.evidence_down = False  # 取对象回 503 EVIDENCE_UNAVAILABLE（真错误处理器给出的形状）
        self.assignments = [{"domain_id": SCOPE, "domain_name": "test domain", "role": "IC", "valid_to": None}]
        self.service: object = SERVICE  # whoami 的 service（A18）；None 表示不给这一项（早于 v0.11.1 的服务端）
        self.company_name: object = COMPANY_NAME  # whoami 的 scope.company_name（A27）；None 表示不给这一项（更早的服务端）
        self.expires_at: str | None = None  # whoami 的 credential.expires_at；world 的凭证不过期（ADR-0028）
        self.recorded: dict[str, dict] = {}
        self.lose_record_reply = False
        self.application_requests: list[tuple[str, dict]] = []
        self.snapshot_requests: list[tuple[str, dict]] = []
        self.source_requests: list[tuple] = []
        self.revoked: set[str] = set()  # 吊销了的凭证：哪个路径都答 401
        self.notifications: str | None = None  # 提醒连接答 200 时的 status（A29）；None 不答这条路径（落到 404）

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.server_address[1]}"

    def person(self, auth: str) -> tuple[str, str, str] | None:
        token = auth.removeprefix("Bearer ")
        return None if token in self.revoked else PEOPLE.get(token)


class Handler(BaseHTTPRequestHandler):
    server: FakeApi

    def log_message(self, *args: object) -> None:
        pass

    def answer(self, status: int, body: object, headers: dict[str, str] | None = None) -> None:
        data = json.dumps(body).encode()
        self.send_response(status)
        for name, value in (headers or {}).items():
            self.send_header(name, value)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self) -> None:
        auth = self.headers.get("Authorization", "")
        self.server.seen.append((self.path, auth, self.headers.get("User-Agent", "")))
        person = self.server.person(auth)
        if person is None:
            return self.answer(401, {"error": {"code": "UNAUTHENTICATED", "message": "no"}})
        kind, level, principal = person
        if self.path == "/v1/whoami" and self.server.busy:
            return self.answer(503, GovernedError("SERVICE_BUSY", retry_after=2).body(), {"Retry-After": "2"})
        if self.path == "/v1/whoami":
            who = {"principal": {"principal_id": principal, "principal_type": kind, "display_name": kind},
                   "credential": {"access_level": level, "expires_at": self.server.expires_at},
                   "scope": {"scope_id": SCOPE, "tenant_id": TENANT, "company_id": COMPANY},
                   "assignments": self.server.assignments}
            if self.server.service is not None:
                who["service"] = self.server.service
            if self.server.company_name is not None:
                who["scope"]["company_name"] = self.server.company_name
            return self.answer(200, who)
        if self.path.startswith("/v1/world/objects?") and self.server.list_busy:
            self.server.list_busy -= 1
            return self.answer(503, GovernedError("SERVICE_BUSY", retry_after=2).body(), {"Retry-After": "2"})
        if self.path.startswith("/v1/world/objects?"):
            items = [] if principal == PEOPLE[EMPTY][2] else [{"object_id": OBJ, "contract_version": "world/0.3"}]
            return self.answer(200, {"items": items})
        if self.path == f"/v1/world/objects/{OBJ}" and self.server.evidence_down:
            return self.answer(503, GovernedError("EVIDENCE_UNAVAILABLE").body())
        if self.path == f"/v1/world/objects/{OBJ}":
            return self.answer(200, {"object_id": OBJ, "seen_by": principal})
        if self.path == f"/v1/action-receipts/{RECEIPT}" and self.server.recorded:
            return self.answer(200, {"receipt": next(iter(self.server.recorded.values()))["receipt"], "effects": []})
        if self.path.startswith("/v1/world/events?"):
            return self.answer(200, {"items": [record["event"] for record in self.server.recorded.values()], "next_cursor": None})
        if self.path.startswith(("/v1/world-app/sources", "/v1/world-app/source-observations")):
            url = httpx.URL(self.path)
            self.server.source_requests.append(("GET", url.path, dict(url.params), None))
            return self.answer(200, {"actor_id": principal})
        if self.path == CONNECTION and self.server.notifications is not None:
            return self.answer(200, {"provider": "feishu", "status": self.server.notifications, "binding": None})
        return self.answer(404, {"error": {"code": "NOT_FOUND", "message": self.path}})

    def do_POST(self) -> None:
        auth = self.headers.get("Authorization", "")
        self.server.seen.append((self.path, auth, self.headers.get("User-Agent", "")))
        person = self.server.person(auth)
        if person is None:
            return self.answer(401, {"error": {"code": "UNAUTHENTICATED", "message": "no"}})
        if person[1] != "full" and self.path not in {
                "/v1/world-app/task-changes/prepare", "/v1/world-app/task-changes/verify"}:
            return self.answer(403, {"error": {"code": "READ_ONLY_CREDENTIAL", "message": "read only"}})
        request = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        if self.path.startswith("/v1/world-app/task-changes/"):
            self.server.application_requests.append((self.path, request))
            return self.answer(200, {"received": request, "actor_id": person[2]})
        if self.path.startswith("/v1/world-app/sources"):
            url = httpx.URL(self.path)
            self.server.source_requests.append(("POST", url.path, dict(url.params), request))
            return self.answer(200, {"received": request, "actor_id": person[2]})
        if self.path in {"/v1/actions/prepare", "/v1/actions"} and request["action_type"] == "world_refresh_state":
            self.server.snapshot_requests.append((self.path, request))
            if self.path == "/v1/actions/prepare":
                return self.answer(200, {"expected_versions": []})
            return self.answer(200, {"receipt_id": RECEIPT, "actor_id": person[2], "action_type": "world_refresh_state",
                                     "status": "committed", "result": {"event_id": FACT_EVENT}})
        if self.path == "/v1/actions/prepare" and request["action_type"] == "world_record_event":
            return self.answer(200, {"expected_versions": []})
        if self.path == "/v1/actions" and request["action_type"] == "world_record_event":
            key = request["idempotency_key"]
            old = self.server.recorded.get(key)
            if old and old["command"] != request:
                return self.answer(409, {"error": {"code": "IDEMPOTENCY_CONFLICT", "message": "different request"}})
            if not old:
                params = request["params"]
                event = {"event_id": FACT_EVENT, "scope_id": SCOPE, "kind": "event.recorded", "category": params["category"],
                         "occurred_at": params["occurred_at"], "content": params["content"], "action_id": RECEIPT,
                         "principal": {"principal_id": person[2]}, "corrected_by": [], "withdrawn_by": []}
                receipt = {"receipt_id": RECEIPT, "actor_id": person[2], "action_type": "world_record_event",
                           "status": "committed", "result": {"event_id": FACT_EVENT}}
                self.server.recorded[key] = {"command": request, "event": event, "receipt": receipt}
            if self.server.lose_record_reply:
                self.server.lose_record_reply = False
                self.close_connection = True
                self.connection.shutdown(socket.SHUT_RDWR)
                self.connection.close()
                return
            return self.answer(200, self.server.recorded[key]["receipt"])
        return self.answer(404, {"error": {"code": "NOT_FOUND", "message": self.path}})


def _free_port() -> int:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


class Sessions(tracing.Tracer):
    """只记下每次工具调用交给追踪的 session（Langfuse 的 sessionId），别的同不追踪。"""

    def __init__(self) -> None:
        self.given: list[str] = []

    def start(self, tool, arguments, *, session, **_):
        self.given.append(session)


@pytest.fixture()
def traced() -> Sessions:
    return Sessions()


@pytest.fixture()
def world(tmp_path: Path, traced: Sessions):
    api = FakeApi()
    threading.Thread(target=api.serve_forever, daemon=True).start()
    port = _free_port()
    public = f"http://127.0.0.1:{port}"
    server = uvicorn.Server(uvicorn.Config(create_app(api.url, public, tmp_path, tracer=traced), host="127.0.0.1",
                                           port=port, log_level="warning", lifespan="on"))
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    for _ in range(200):
        if server.started:
            break
        time.sleep(0.02)
    yield api, public, tmp_path
    server.should_exit = True
    thread.join(5)
    api.shutdown()


async def _session(public: str, token: str, call: str | None = None) -> tuple[set[str], dict | None]:
    async with httpx2.AsyncClient(headers={"Authorization": f"Bearer {token}"}) as http:
        async with streamable_http_client(f"{public}/app/mcp", http_client=http) as (read, write):
            async with ClientSession(read, write) as session:
                await session.initialize()
                names = {tool.name for tool in (await session.list_tools()).tools}
                result = None
                if call:
                    answer = await session.call_tool(call, {"object_id": OBJ})
                    result = json.loads(answer.content[0].text)
                return names, result


def test_without_a_credential_the_answer_points_to_the_protected_resource_metadata(world) -> None:
    _, public, _ = world
    for headers in ({}, {"Authorization": "Bearer not-a-world-credential"}):
        response = httpx.post(f"{public}/app/mcp", headers={**headers, "Accept": "application/json, text/event-stream"},
                              json={"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}})
        assert response.status_code == 401
        assert f'resource_metadata="{public}/.well-known/oauth-protected-resource/app/mcp"' in \
            response.headers["WWW-Authenticate"]
    metadata = httpx.get(f"{public}/.well-known/oauth-protected-resource/app/mcp").json()
    assert metadata["resource"] == f"{public}/app/mcp"
    assert metadata["authorization_servers"] == [public]


def test_the_retired_mcp_route_and_its_metadata_are_not_served(world) -> None:
    """/mcp 下线（A13）：进程里没有这条路由，带不带有效凭证都是 404，也不替它去 HTTP 面认凭证。经 nginx 是 410。"""
    api, public, _ = world
    initialize = {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}}
    accept = {"Accept": "application/json, text/event-stream"}
    answers = [httpx.post(f"{public}/mcp", headers=accept, json=initialize).status_code,
               httpx.post(f"{public}/mcp", headers={**accept, "Authorization": f"Bearer {FULL}"}, json=initialize).status_code,
               httpx.get(f"{public}/mcp", headers={**accept, "Authorization": f"Bearer {FULL}"}).status_code,
               httpx.get(f"{public}/.well-known/oauth-protected-resource/mcp").status_code]
    assert answers == [404] * 4
    assert api.seen == []


@pytest.mark.parametrize("token, level, records", [(FULL, "full", "requires_authorization"), (READ, "read", "read_only")])
def test_connection_reports_identity_and_distinguishes_unconnected_capabilities(world, token, level, records) -> None:
    api, public, _ = world

    async def connected() -> tuple[dict, dict]:
        async with httpx2.AsyncClient(headers={"Authorization": f"Bearer {token}"}) as http:
            async with streamable_http_client(f"{public}/app/mcp", http_client=http) as (read, write):
                async with ClientSession(read, write, client_info=types.Implementation(
                        name="another-compatible-agent", version="1")) as session:
                    await session.initialize()
                    answer = await session.call_tool("world_get_connection", {})
                    assert not answer.is_error
                    first = json.loads(answer.content[0].text)
                    api.assignments = [{"domain_id": SCOPE, "domain_name": "test domain", "role": "OWNER", "valid_to": None}]
                    changed = await session.call_tool("world_get_connection", {})
                    assert not changed.is_error
                    return first, json.loads(changed.content[0].text)

    status, changed = anyio.run(connected)
    assert status["principal"]["principal_id"] == PEOPLE[token][2]
    assert status["scope"] == {"scope_id": SCOPE, "tenant_id": TENANT, "company_id": COMPANY, "company_name": COMPANY_NAME}
    assert status["assignments"] == [{"domain_id": SCOPE, "domain_name": "test domain", "role": "IC", "valid_to": None}]
    assert changed["assignments"] == [{"domain_id": SCOPE, "domain_name": "test domain", "role": "OWNER", "valid_to": None}]
    assert status["access_level"] == level
    assert status["service"] == SERVICE
    assert datetime.fromisoformat(status["checked_at"].replace("Z", "+00:00")).tzinfo == timezone.utc
    assert status["capabilities"]["query_work"]["status"] == "available"
    assert status["capabilities"]["record_facts"]["status"] == records
    assert status["capabilities"]["personal_actions"]["status"] == records  # 本人应用接通了本人动作与来源
    assert status["capabilities"]["source_supply"]["status"] == records
    assert status["capabilities"]["automatic_capture"]["status"] == "unknown"
    assert token not in json.dumps(status)


@pytest.mark.parametrize(("reported", "shown"), [
    (SERVICE, SERVICE),
    ({"version": "0.11.1", "build": None}, {"version": "0.11.1", "build": None}),  # 离线包：没有内部构建号
    (None, {"version": None, "build": None}),                                       # 早于 v0.11.1 的服务端
    ({"version": 11, "build": ["20261113.1"], "commit": "x"}, {"version": None, "build": None}),
    ("0.11.1", {"version": None, "build": None}),
], ids=["app-face", "no-build", "older-server", "not-strings", "not-an-object"])
def test_connection_passes_the_service_version_and_build_through(world, reported, shown) -> None:
    """A18：whoami 报的服务版本与内部构建号原样交给 Agent；没有或不是字符串的就是 null，不报错、不带别的键。"""
    api, public, _ = world
    api.service = reported

    async def connection() -> dict:
        async with httpx2.AsyncClient(headers={"Authorization": f"Bearer {FULL}"}) as http:
            async with streamable_http_client(f"{public}/app/mcp", http_client=http) as (read, write):
                async with ClientSession(read, write) as session:
                    await session.initialize()
                    answer = await session.call_tool("world_get_connection", {})
                    assert not answer.is_error
                    return json.loads(answer.content[0].text)

    assert anyio.run(connection)["service"] == shown


@pytest.mark.parametrize(("reported", "shown"), [(COMPANY_NAME, COMPANY_NAME), (None, None), (7, None)],
                         ids=["named", "older-server", "not-a-string"])
def test_connection_names_the_company_and_keeps_the_internal_ids(world, reported, shown) -> None:
    """A27：whoami 给的公司名原样交给 Agent，tenant_id、company_id 照旧；没有或不是字符串的是 null，不报错。"""
    api, public, _ = world
    api.company_name = reported

    async def connection() -> dict:
        async with httpx2.AsyncClient(headers={"Authorization": f"Bearer {FULL}"}) as http:
            async with streamable_http_client(f"{public}/app/mcp", http_client=http) as (read, write):
                async with ClientSession(read, write) as session:
                    await session.initialize()
                    answer = await session.call_tool("world_get_connection", {})
                    assert not answer.is_error
                    return json.loads(answer.content[0].text)

    assert anyio.run(connection)["scope"] == {"scope_id": SCOPE, "tenant_id": TENANT, "company_id": COMPANY,
                                              "company_name": shown}


def test_record_preparation_returns_a_stable_command_without_committing(world) -> None:
    api, public, _ = world
    fact = {"category": "other", "subject_refs": [f"{OBJ}@1"], "occurred_at": "2026-10-28T10:00:00Z",
            "content": {"text": "联调报告已交付，尚未正式验收。"},
            "declaration": {"scene": f"{OBJ}@1", "trigger": "本人要求记录当前工作事实",
                            "human_acceptance": {"required": False}}}

    async def prepare() -> dict:
        async with httpx2.AsyncClient(headers={"Authorization": f"Bearer {FULL}"}) as http:
            async with streamable_http_client(f"{public}/app/mcp", http_client=http) as (read, write):
                async with ClientSession(read, write) as session:
                    await session.initialize()
                    answer = await session.call_tool("world_prepare_record", fact)
                    assert not answer.is_error
                    return json.loads(answer.content[0].text)

    result = anyio.run(prepare)
    assert result["status"] == "prepared"
    command = result["command"]
    assert command["action_type"] == "world_record_event" and command["contract_version"] == "world/0.3"
    assert command["params"] == fact and command["expected_versions"] == []
    assert 16 <= len(command["idempotency_key"]) <= 128
    assert [path for path, _, _ in api.seen if path.startswith("/v1/actions")] == ["/v1/actions/prepare"]


def test_lost_fact_response_replays_the_same_request_then_reads_receipt_and_event(world) -> None:
    api, public, _ = world
    fact = {"category": "other", "subject_refs": [f"{OBJ}@1"], "occurred_at": "2026-10-28T10:00:00Z",
            "content": {"text": "联调报告已交付，尚未正式验收。"},
            "declaration": {"scene": f"{OBJ}@1", "trigger": "本人要求记录当前工作事实",
                            "human_acceptance": {"required": False}}}

    async def record_and_verify() -> tuple[dict, dict, dict]:
        async with httpx2.AsyncClient(headers={"Authorization": f"Bearer {FULL}"}) as http:
            async with streamable_http_client(f"{public}/app/mcp", http_client=http) as (read, write):
                async with ClientSession(read, write) as session:
                    await session.initialize()
                    prepared = await session.call_tool("world_prepare_record", fact)
                    assert not prepared.is_error
                    command = json.loads(prepared.content[0].text)["command"]
                    args = {**command["params"], "idempotency_key": command["idempotency_key"]}
                    api.lose_record_reply = True
                    unknown = await session.call_tool("world_record_event", args)
                    error = json.loads(unknown.content[0].text)["error"]
                    assert unknown.is_error and error["code"] == "HTTP_UNAVAILABLE"
                    assert error["idempotency_key"] == command["idempotency_key"]
                    retried = await session.call_tool("world_record_event", args)
                    assert not retried.is_error
                    receipt = json.loads(retried.content[0].text)
                    proof = await session.call_tool("world_get_action_receipt", {"receipt_id": receipt["receipt_id"]})
                    assert not proof.is_error
                    events = await session.call_tool("world_find_events", {"cites": receipt["result"]["event_id"]})
                    assert not events.is_error
                    return receipt, json.loads(proof.content[0].text), json.loads(events.content[0].text)

    receipt, proof, events = anyio.run(record_and_verify)
    assert proof["receipt"] == receipt and receipt["status"] == "committed"
    assert len(events["items"]) == 1
    event = events["items"][0]
    assert event["event_id"] == receipt["result"]["event_id"] and event["action_id"] == receipt["receipt_id"]
    assert event["principal"]["principal_id"] == receipt["actor_id"] == PEOPLE[FULL][2]
    assert event["content"] == fact["content"] and event["occurred_at"] == fact["occurred_at"]

    async def read_only_verification() -> dict:
        async with httpx2.AsyncClient(headers={"Authorization": f"Bearer {READ}"}) as http:
            async with streamable_http_client(f"{public}/app/mcp", http_client=http) as (read, write):
                async with ClientSession(read, write) as session:
                    await session.initialize()
                    refused = await session.call_tool("world_prepare_record", fact)
                    assert refused.is_error
                    assert json.loads(refused.content[0].text)["error"]["code"] == "READ_ONLY_CREDENTIAL"
                    proof = await session.call_tool("world_get_action_receipt", {"receipt_id": receipt["receipt_id"]})
                    assert not proof.is_error
                    return json.loads(proof.content[0].text)

    # 可按当前权限读到共享回执，实际作者仍是原记录者；非业务写入的准备同样不能越过写权限。
    assert anyio.run(read_only_verification)["receipt"] == receipt
    assert PEOPLE[READ][2] != receipt["actor_id"]


def test_the_personal_application_is_a_separate_channel_and_forwards_exact_requests(world) -> None:
    api, public, _ = world
    prepare = {"task_id": OBJ, "source": {"event_ref": f"event:{FACT_EVENT}"},
               "change": {"kind": "component", "component_id": "criterion-1"}}
    submission = {"request": {"digest": "prepared-request"}, "confirmation": {"decision": "confirm"}}

    async def application(token):
        async with httpx2.AsyncClient(headers={"Authorization": f"Bearer {token}"}) as http:
            async with streamable_http_client(f"{public}/app/mcp", http_client=http) as (read, write):
                async with ClientSession(read, write) as session:
                    await session.initialize()
                    names = {tool.name for tool in (await session.list_tools()).tools}
                    args = {key: json.dumps(value) if isinstance(value, dict) else value for key, value in prepare.items()}
                    prepared = await session.call_tool("world_app_prepare_task_change", args)
                    assert not prepared.is_error
                    if token == FULL:
                        written = await session.call_tool("world_app_submit_task_change", submission)
                        assert not written.is_error
                        assert json.loads(written.content[0].text)["received"] == submission
                        proof = await session.call_tool("world_app_verify_task_change", {"submission": submission})
                        assert not proof.is_error
                    else:
                        refused = await session.call_tool("world_app_submit_task_change", submission)
                        assert refused.is_error
                    return names, json.loads(prepared.content[0].text)

    names, result = anyio.run(application, FULL)
    assert {"world_app_get_task", "world_app_prepare_task_change", "world_app_submit_task_change", "world_app_verify_task_change"} <= names
    assert {"world_app_list_personal_actions", "world_app_prepare_personal_action",
            "world_app_submit_personal_action", "world_app_verify_personal_action"} <= names
    assert {"world_app_list_work_items", "world_app_save_work_item", "world_app_submit_work_item"} <= names
    assert {"world_record_event", "world_refresh_state"} <= names
    assert not {"world_revise_object", "world_start", "world_deliver", "world_raise_issue"} & names
    assert result == {"received": prepare, "actor_id": PEOPLE[FULL][2]}
    assert api.application_requests == [("/v1/world-app/task-changes/prepare", prepare),
                                        ("/v1/world-app/task-changes/actions", submission),
                                        ("/v1/world-app/task-changes/verify", {"submission": submission})]
    readonly, _ = anyio.run(application, READ)
    assert "world_app_submit_task_change" not in readonly and "world_app_verify_task_change" in readonly
    assert "world_app_submit_personal_action" not in readonly and "world_app_verify_personal_action" in readonly
    assert "world_app_submit_work_item" not in readonly and "world_app_get_work_item" in readonly
    response = httpx.post(f"{public}/app/mcp", headers={"Accept": "application/json, text/event-stream"},
                          json={"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}})
    assert response.status_code == 401
    metadata_url = f"{public}/.well-known/oauth-protected-resource/app/mcp"
    assert f'resource_metadata="{metadata_url}"' in response.headers["WWW-Authenticate"]
    metadata = httpx.get(metadata_url).json()
    assert metadata["resource"] == f"{public}/app/mcp" and metadata["authorization_servers"] == [public]


# Codex 0.167 给 Agent Plugin 的 MCP 工具记账：单个工具超过 8,000 字节、或按名字顺序累加超过 64,000 字节的，都静默
# 隐藏（openai/codex#44308）；initialize 的 instructions 会摊进每个工具。scripts/mcp_tool_budget.py 照 Codex 的源码算
# 每个工具的字节，和本机 Codex 0.167 实测逐字节对上（#25）。world 插件给 Codex 的 mcp.json 带请求头选默认组，这里用
# 同一个请求头列工具、按同样的算法量。
# 余量 8,000 字节，就是 Codex 单个工具的上限：默认组再多一个 Codex 收得下的工具，或者同一会话里别的 Agent Plugin
# 先占去同样多的预算，默认组也还放得下。碰到这条线时把不常用的组移出 toolsets.DEFAULT，或删减说明，不要调这个数。
CODEX_MARGIN = 8_000


async def _listing(public: str, token: str = FULL, query: str = "", headers: dict[str, str] | None = None):
    async with httpx2.AsyncClient(headers={"Authorization": f"Bearer {token}", **(headers or {})}) as http:
        async with streamable_http_client(f"{public}/app/mcp{query}", http_client=http) as (read, write):
            async with ClientSession(read, write) as session:
                initialized = await session.initialize()
                return initialized.instructions, (await session.list_tools()).tools


@pytest.mark.parametrize("notifications", ["unverified", "not_configured"])
def test_the_default_toolsets_the_plugin_gives_codex_fit_its_budget_with_a_margin(world, notifications) -> None:
    api, public, _ = world
    api.notifications = notifications
    headers = json.loads((ROOT / "plugins/world/mcp.json").read_text(encoding="utf-8"))["mcpServers"]["world"]["headers"]
    instructions, tools = anyio.run(lambda: _listing(public, headers=headers))
    _, everything = anyio.run(lambda: _listing(public))
    assert not instructions
    sizes = {tool.name: budget.codex_spec_bytes(tool.name, tool.description, tool.input_schema) for tool in tools}
    assert set(sizes) == {tool.name for tool in everything} - NOTIFICATIONS
    # 插件技能提到的工具都在默认组里：Codex 用户用哪个技能都不缺工具
    assert set(budget.skills_by_tool({tool.name for tool in everything})) <= set(sizes)
    assert max(sizes.values()) <= budget.CODEX_TOOL_BYTES, max(sizes, key=sizes.get)
    assert sum(sizes.values()) <= budget.CODEX_TOTAL_BYTES - CODEX_MARGIN, sum(sizes.values())


def test_codex_shows_every_tool_description_whole(world) -> None:
    """Codex 0.167 在说明后面接一句插件后缀，再截到 1,000 字节，截掉的模型看不到（#30）。长说明挪进插件技能。"""
    api, public, _ = world
    api.notifications = "unverified"
    _, everything = anyio.run(lambda: _listing(public))
    assert NOTIFICATIONS <= {tool.name for tool in everything}
    over = {tool.name: budget.codex_description_bytes(tool.description) for tool in everything
            if budget.codex_description_bytes(tool.description) > budget.CODEX_DESCRIPTION_BYTES}
    assert not over, over


def test_tools_list_tells_the_client_which_tools_only_read_and_which_writes_may_destroy(world) -> None:
    """#64：客户端经 tools/list 收到的标注。只读不标破坏性；写工具都标 readOnlyHint false，撤销来源选择会破坏、
    保存工作项不会；谁都不标 openWorldHint（取缺省值，Codex 对写工具照样弹确认）。"""
    api, public, _ = world
    api.notifications = "unverified"
    _, tools = anyio.run(lambda: _listing(public))
    shown = {tool.name: tool.annotations.model_dump(by_alias=True, exclude_none=True) for tool in tools}
    assert shown["world_get_object"] == {"readOnlyHint": True}
    assert shown["world_app_sources_find_candidates"] == {"readOnlyHint": True}
    assert shown["world_app_sources_revoke"] == {"readOnlyHint": False, "destructiveHint": True}
    assert shown["world_app_save_work_item"] == {"readOnlyHint": False, "destructiveHint": False}
    assert not [name for name, hints in shown.items() if "openWorldHint" in hints]


def test_no_toolsets_or_all_lists_every_tool_and_toolsets_narrow_the_list_by_query_or_header(world) -> None:
    api, public, _ = world
    api.notifications = "unverified"
    _, everything = anyio.run(lambda: _listing(public))
    names = [tool.name for tool in everything]
    assert len(names) == 63
    for query, headers in (("?toolsets=all", None), ("", {toolsets.HEADER: "all"}), ("?toolsets=", None)):
        assert [tool.name for tool in anyio.run(lambda: _listing(public, query=query, headers=headers))[1]] == names
    _, core = anyio.run(lambda: _listing(public, query="?toolsets=core"))
    assert [tool.name for tool in core] == [name for name in names if name in toolsets.TOOLSETS["core"]]
    _, picked = anyio.run(lambda: _listing(public, headers={toolsets.HEADER: "tasks, notifications"}))
    assert {tool.name for tool in picked} == set(toolsets.TOOLSETS["tasks"]) | NOTIFICATIONS


def test_a_tool_outside_the_selected_toolsets_is_refused_before_any_request(world) -> None:
    api, public, _ = world

    async def call():
        async with httpx2.AsyncClient(headers={"Authorization": f"Bearer {FULL}"}) as http:
            async with streamable_http_client(f"{public}/app/mcp?toolsets=core", http_client=http) as (read, write):
                async with ClientSession(read, write) as session:
                    await session.initialize()
                    return await session.call_tool("world_app_get_task", {"task_id": OBJ})

    refused = anyio.run(call)
    assert refused.is_error and json.loads(refused.content[0].text)["error"]["code"] == "INVALID_ARGUMENTS"
    assert not [path for path, _, _ in api.seen if path.startswith("/v1/task-writeback")]


@pytest.mark.parametrize("query, headers, named", [("?toolsets=core,nope", [], "nope"),
                                                   ("?toolsets=core", [(toolsets.HEADER, "core")], "not both"),
                                                   ("?toolsets=nope&toolsets=core", [], "not repeated"),
                                                   ("", [(toolsets.HEADER, "core"), (toolsets.HEADER, "nope")],
                                                    "not repeated")],
                         ids=["unknown", "both", "repeated query", "repeated header"])
def test_a_wrong_toolsets_selection_is_refused_with_400_before_authentication(world, query, headers, named) -> None:
    _, public, _ = world
    response = httpx.post(f"{public}/app/mcp{query}", headers=[("Accept", "application/json, text/event-stream"), *headers],
                          json={"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}})
    assert response.status_code == 400
    error = response.json()["error"]
    assert error["code"] == "INVALID_TOOLSETS" and named in error["message"]


def test_the_personal_application_writes_a_state_snapshot_with_prepare_then_commit_and_not_on_a_read_only_credential(world) -> None:
    api, public, _ = world
    snapshot = {"payload": {"title": "日进展", "subject_ref": f"{OBJ}@1", "as_of": "2026-11-06T18:00:00Z",
                            "payload_type": "execution_state", "source_event_refs": [f"event:{FACT_EVENT}"],
                            "blocks": {"progress": {"text": "联调完成。"}}},
                "declaration": {"scene": f"{OBJ}@1", "trigger": "本人要求记录日进展", "human_acceptance": {"required": False}},
                "idempotency_key": "snapshot-key-for-the-app-channel"}

    async def write(token):
        async with httpx2.AsyncClient(headers={"Authorization": f"Bearer {token}"}) as http:
            async with streamable_http_client(f"{public}/app/mcp", http_client=http) as (read, write_):
                async with ClientSession(read, write_) as session:
                    await session.initialize()
                    names = {tool.name for tool in (await session.list_tools()).tools}
                    answer = await session.call_tool("world_refresh_state", snapshot)
                    return names, answer.is_error, json.loads(answer.content[0].text)

    names, failed, receipt = anyio.run(write, FULL)
    assert "world_refresh_state" in names and not failed
    assert receipt["action_type"] == "world_refresh_state" and receipt["actor_id"] == PEOPLE[FULL][2]
    assert [path for path, _ in api.snapshot_requests] == ["/v1/actions/prepare", "/v1/actions"]
    prepared, committed = (request for _, request in api.snapshot_requests)
    assert committed == {**prepared, "expected_versions": []}
    assert committed["action_type"] == "world_refresh_state" and committed["contract_version"] == "world/0.3"
    assert committed["idempotency_key"] == snapshot["idempotency_key"] and committed["target"] is None
    assert committed["params"] == {"payload": snapshot["payload"], "declaration": snapshot["declaration"]}

    api.snapshot_requests.clear()
    names, failed, refused = anyio.run(write, READ)
    assert "world_refresh_state" not in names and failed and refused["error"]["code"] == "INVALID_ARGUMENTS"
    assert api.snapshot_requests == []


def test_authorized_source_tools_forward_exact_requests_only_on_the_application_channel(world) -> None:
    api, public, _ = world
    choice = {"source": {"adapter": "work-increment/0.1", "source_id": "work:one", "locator": "https://example.invalid/work/one"},
              "version_scope": "authorized_increments", "target_task_ids": [OBJ], "audience": "current_scope_members",
              "read_evidence": {"kind": "own_material", "reference": "dialogue:read"},
              "transfer_evidence": {"kind": "source_owner_approval", "reference": "dialogue:transfer"}}
    request = {"interface_version": "world-app-sources/0.1", "binding": {"scope_id": SCOPE, "principal_id": PEOPLE[FULL][2]},
               "choice": choice, "request_key": "source-choice:protocol-one", "digest": "a" * 64}
    confirmation = {"mode": "current_dialogue", "decision": "confirm", "approved_digest": "a" * 64,
                    "text": "Allow these exact source increments into the displayed company and Tasks.",
                    "confirmed_at": "2026-10-29T01:00:00Z"}
    submission = {"request": request, "confirmation": confirmation}
    increment = {"source_id": "work:one", "snapshot_version": "snapshot:1", "batch_id": "batch:1", "items": [
        {"item_id": "item:1", "item_version": "v1", "classification": "fact", "target_ref": f"{OBJ}@2",
         "field_key": "state/current_state", "value": "Synthetic progress.", "occurred_at": "2026-10-29T01:00:00Z"}]}
    run = {"selection_version": 3, "request_key": "source-run:protocol-one", "trigger": "end_of_day",
           "observed_at": "2026-10-29T01:00:00Z", "started_at": "2026-10-29T01:00:00Z", "finished_at": "2026-10-29T01:00:01Z",
           "coverage_status": "ready", "coverage_code": "no_new_content", "discovered_files": 1, "read_files": 1,
           "read_bytes": 200, "issue_count": 0, "pending_count": 0, "planned_batches": 0, "accepted_batches": 0,
           "delivery_status": "accepted", "issues": [], "pending": [], "import_count": 0, "import_ids": []}
    calls = [
        ("world_app_sources_prepare", {"choice": choice}),
        ("world_app_sources_select", submission),
        ("world_app_sources_list", {"limit": "2", "cursor": "page:2"}),
        ("world_app_sources_read", {"selection_id": OBJ, "version": "3"}),
        ("world_app_sources_targets", {"selection_id": OBJ, "since": "2026-10-28T01:00:00Z"}),
        ("world_app_sources_find_candidates", {"selection_id": OBJ, "name": "支付 重构", "limit": "5"}),
        ("world_app_sources_revoke", {"selection_id": OBJ, "expected_version": "3"}),
        ("world_app_sources_ingest", {"selection_id": OBJ, "selection_version": "3", "increment": increment}),
        ("world_app_sources_imports", {"selection_id": OBJ, "limit": "2", "cursor": "page:3"}),
        ("world_app_sources_result", {"import_id": RECEIPT}),
        ("world_app_sources_retry", {"import_id": RECEIPT, "expected_version": "3"}),
        ("world_app_sources_clarify", {"import_id": RECEIPT, "expected_version": "3", "field_key": "state/current_state"}),
        ("world_app_sources_report_run", {"selection_id": OBJ, **run}),
        ("world_app_sources_runs", {"selection_id": OBJ, "limit": "2"}),
    ]

    async def application(token):
        async with httpx2.AsyncClient(headers={"Authorization": f"Bearer {token}"}) as http:
            async with streamable_http_client(f"{public}/app/mcp", http_client=http) as (read, write):
                async with ClientSession(read, write) as session:
                    await session.initialize()
                    names = {tool.name for tool in (await session.list_tools()).tools}
                    if token == FULL:
                        for name, arguments in calls:
                            result = await session.call_tool(name, arguments)
                            assert not result.is_error
                            assert json.loads(result.content[0].text)["actor_id"] == PEOPLE[FULL][2]
                    else:
                        refused = await session.call_tool("world_app_sources_select", submission)
                        assert refused.is_error
                    return names

    names = anyio.run(application, FULL)
    assert {name for name, _ in calls} <= names
    assert api.source_requests == [
        ("POST", "/v1/world-app/sources/prepare", {}, {"choice": choice}),
        ("POST", "/v1/world-app/sources", {}, submission),
        ("GET", "/v1/world-app/sources", {"limit": "2", "cursor": "page:2"}, None),
        ("GET", f"/v1/world-app/sources/{OBJ}", {"version": "3"}, None),
        ("GET", f"/v1/world-app/sources/{OBJ}/targets", {"since": "2026-10-28T01:00:00Z"}, None),
        ("GET", f"/v1/world-app/sources/{OBJ}/candidates", {"name": "支付 重构", "limit": "5"}, None),
        ("POST", f"/v1/world-app/sources/{OBJ}/revoke", {}, {"expected_version": 3}),
        ("POST", f"/v1/world-app/sources/{OBJ}/imports", {}, {"selection_version": 3, "increment": increment}),
        ("GET", "/v1/world-app/sources/imports", {"limit": "2", "cursor": "page:3", "selection_id": OBJ}, None),
        ("GET", f"/v1/world-app/sources/imports/{RECEIPT}/result", {}, None),
        ("POST", f"/v1/world-app/sources/imports/{RECEIPT}/retry", {}, {"expected_version": 3}),
        ("POST", f"/v1/world-app/sources/imports/{RECEIPT}/clarify", {}, {"expected_version": 3, "field_key": "state/current_state"}),
        ("POST", f"/v1/world-app/sources/{OBJ}/runs", {}, run),
        ("GET", f"/v1/world-app/sources/{OBJ}/runs", {"limit": "2"}, None),
    ]
    readonly = anyio.run(application, READ)
    assert {"world_app_sources_list", "world_app_sources_read", "world_app_sources_targets", "world_app_sources_find_candidates", "world_app_sources_imports", "world_app_sources_result", "world_app_sources_runs"} <= readonly
    assert not {"world_app_sources_prepare", "world_app_sources_select", "world_app_sources_revoke", "world_app_sources_ingest", "world_app_sources_report_run", "world_app_sources_retry", "world_app_sources_clarify"} & readonly
    assert len(api.source_requests) == 14


def test_each_session_forwards_its_own_credential_and_gets_its_own_face(world) -> None:
    api, public, logs = world

    async def both() -> tuple:
        return await _session(public, FULL, "world_get_object"), await _session(public, READ, "world_get_object")

    (full_tools, full_read), (read_tools, read_read) = anyio.run(both)
    assert "world_record_event" in full_tools and READ_TOOLS & full_tools == READ_TOOLS & read_tools
    assert read_tools < full_tools and "world_record_event" not in read_tools
    assert full_read["seen_by"] == PEOPLE[FULL][2] and read_read["seen_by"] == PEOPLE[READ][2]
    forwarded = [(auth, agent) for path, auth, agent in api.seen if path == f"/v1/world/objects/{OBJ}"]
    assert [auth for auth, _ in forwarded] == [f"Bearer {FULL}", f"Bearer {READ}"]
    assert all(agent.startswith("world-mcp-remote/") and "(mcp " in agent for _, agent in forwarded)
    # 认凭证的 whoami 也报客户端：会话建起来以后带上握手时的客户端名，使用采样分得出是哪个客户端
    checks = [(auth, agent) for path, auth, agent in api.seen if path == "/v1/whoami"]
    assert all(agent.startswith("world-mcp-remote/") for _, agent in checks)
    assert {auth for auth, agent in checks if "(mcp " in agent} == {f"Bearer {FULL}", f"Bearer {READ}"}
    lines = [json.loads(line) for path in sorted((logs / "application").glob("*.jsonl"))
             for line in path.read_text().splitlines()]
    assert sorted(line["principal"] for line in lines if "tool" in line) == \
        sorted(f"{SCOPE}/{PEOPLE[key][2]}" for key in (FULL, READ))
    assert all(FULL not in json.dumps(line) and READ not in json.dumps(line) for line in lines)


def _by_session(texts) -> list[list[dict]]:
    """运行日志的行按 session 分组，组内保持写入顺序。"""
    grouped: dict[str, list[dict]] = {}
    for text in texts:
        for line in text.splitlines():
            row = json.loads(line)
            grouped.setdefault(row["session"], []).append(row)
    return list(grouped.values())


def test_the_first_tools_list_of_each_session_is_logged_once_as_the_client_received_it(world) -> None:
    """A20：同事的客户端看不到某些工具时，按运行日志查服务端交出去的是什么。每个会话第一次列工具记一行：主体、客户端、
    凭证的访问级别、契约版本和它实际拿到的工具名单；再列不记，不占调用序号，凭证不进日志。"""
    _, public, logs = world

    async def listing(token: str) -> list[str]:
        async with httpx2.AsyncClient(headers={"Authorization": f"Bearer {token}"}) as http:
            async with streamable_http_client(f"{public}/app/mcp", http_client=http) as (read, write):
                async with ClientSession(read, write, client_info=types.Implementation(
                        name="colleague-client", version="2.1.0")) as session:
                    await session.initialize()
                    received = [tool.name for tool in (await session.list_tools()).tools]
                    assert [tool.name for tool in (await session.list_tools()).tools] == received
                    assert not (await session.call_tool("world_get_object", {"object_id": OBJ})).is_error
                    return received

    received = {FULL: anyio.run(listing, FULL), READ: anyio.run(listing, READ)}
    texts = [path.read_text() for path in (logs / "application").glob("*.jsonl")]
    sessions = _by_session(texts)
    assert len(sessions) == 2  # 同一天的会话追加同一个文件，按 session 分开：列工具那一行和调用记在一起
    for token, level in ((FULL, "full"), (READ, "read")):
        listed, called = next(lines for lines in sessions if lines[0]["principal"] == f"{SCOPE}/{PEOPLE[token][2]}")
        assert listed["event"] == "tools/list" and "tool" not in listed
        assert listed["tools"] == sorted(received[token]) and listed["tool_count"] == len(received[token])
        assert listed["access_level"] == level and listed["contract_version"] == "world/0.3"
        assert listed["client"] == {"name": "colleague-client", "version": "2.1.0"}
        assert called["tool"] == "world_get_object" and called["seq"] == 1 and called["session"] == listed["session"]
    writes = {"world_record_event", "world_refresh_state", "world_app_submit_task_change"}
    assert writes <= set(received[FULL]) and not writes & set(received[READ])
    assert all(FULL not in text and READ not in text for text in texts)


@pytest.mark.parametrize("token, sibling", [(FULL, SECOND), (READ, READ_SECOND)], ids=["full", "read"])
def test_without_a_feishu_adapter_the_notification_tools_are_neither_listed_nor_forwarded(world, token, sibling) -> None:
    """A29：公司没配飞书适配（提醒连接明确答 200 not_configured）时谁也用不了那 11 个提醒工具，/app/mcp 不列，别的工具和
    配置了时一样；只读凭证只少提醒里的读工具。调一个不列的提醒工具是「没有这个工具」的拒绝，不转发到 HTTP 面。
    A20 运行日志 tools/list 那一行记的是实际交给客户端的名单与个数。"""
    api, public, logs = world
    hidden = "world_app_sources_notification_watches"

    async def listing(credential: str, call: bool) -> tuple[list[str], types.CallToolResult | None]:
        async with httpx2.AsyncClient(headers={"Authorization": f"Bearer {credential}"}) as http:
            async with streamable_http_client(f"{public}/app/mcp", http_client=http) as (read, write):
                async with ClientSession(read, write) as session:
                    await session.initialize()
                    received = [tool.name for tool in (await session.list_tools()).tools]
                    return received, (await session.call_tool(hidden, {}) if call else None)

    api.notifications = "unverified"  # 同一主体的另一枚凭证先在配置了提醒时列一次，作对照
    configured, _ = anyio.run(listing, sibling, False)
    api.notifications = "not_configured"
    received, refused = anyio.run(listing, token, True)
    assert set(configured) & NOTIFICATIONS == (NOTIFICATIONS if token == FULL else set(source_notifications.READS))
    assert set(received) == set(configured) - NOTIFICATIONS
    assert not [name for name in received if "notification" in name]
    assert refused.is_error and json.loads(refused.content[0].text)["error"]["code"] == "INVALID_ARGUMENTS"
    # 两枚凭证选面时各问一次连接，那次调用没有转到 HTTP 面
    assert [path for path, _, _ in api.seen if path.startswith("/v1/world-app/source-notifications/")] == [CONNECTION] * 2
    sessions = _by_session(path.read_text() for path in (logs / "application").glob("*.jsonl"))
    listed = next(lines[0] for lines in sessions if any(line.get("tool") == hidden for line in lines))
    assert listed["event"] == "tools/list"
    assert listed["tools"] == sorted(received) and listed["tool_count"] == len(received)


@pytest.mark.parametrize("status", ["unverified", "identity_verified"])
def test_a_configured_feishu_adapter_keeps_every_notification_tool(world, status) -> None:
    """A29：配置了飞书适配的公司（本人绑没绑都算）照旧列全部 11 个提醒工具，清单和不问提醒连接时一样。"""
    api, public, _ = world
    before, _ = anyio.run(_session, public, SECOND)  # 提醒连接答 404：照旧全列
    api.notifications = status
    names, _ = anyio.run(_session, public, FULL)
    assert NOTIFICATIONS <= names and names == before


@pytest.mark.parametrize("expires_at, refused", [(None, False), ("2999-01-01T00:00:00+00:00", False),
                                                  ("2020-01-01T00:00:00+00:00", True)])
def test_a_credential_without_expiry_is_accepted_and_one_past_its_expiry_is_refused(world, expires_at, refused) -> None:
    """whoami 答 credential.expires_at 为 null（ADR-0028）的凭证照常认；whoami 报的到期已过的，在认凭证这一步就是 401。"""
    api, public, _ = world
    api.expires_at = expires_at
    response = _modern(public, FULL, "tools/call", {"name": "world_get_object", "arguments": {"object_id": OBJ}})
    if refused:
        assert response.status_code == 401
        assert [path for path, _, _ in api.seen] == ["/v1/whoami"]
    else:
        assert response.status_code == 200, response.text
        assert json.loads(response.json()["result"]["content"][0]["text"]) == {"object_id": OBJ, "seen_by": PEOPLE[FULL][2]}


def test_a_session_belongs_to_the_credential_that_opened_it(world) -> None:
    _, public, _ = world
    accept = {"Accept": "application/json, text/event-stream", "Content-Type": "application/json"}
    opened = httpx.post(f"{public}/app/mcp", headers={**accept, "Authorization": f"Bearer {FULL}"},
                        json={"jsonrpc": "2.0", "id": 1, "method": "initialize",
                              "params": {"protocolVersion": "2025-06-18", "capabilities": {},
                                         "clientInfo": {"name": "probe", "version": "1"}}})
    session = opened.headers.get("mcp-session-id")
    assert opened.status_code == 200 and session
    body = {"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}}
    other = httpx.post(f"{public}/app/mcp", headers={**accept, "Authorization": f"Bearer {OTHER}",
                                                 "mcp-session-id": session}, json=body)
    assert other.status_code == 404


def test_when_world_is_unreachable_the_answer_is_503_not_a_login_prompt(world) -> None:
    api, public, _ = world
    api.shutdown()
    api.server_close()
    response = httpx.post(f"{public}/app/mcp", headers={"Authorization": f"Bearer {FULL}",
                                                    "Accept": "application/json, text/event-stream"},
                          json={"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}})
    assert response.status_code == 503
    assert response.json()["error"]["code"] == "HTTP_UNAVAILABLE"


def test_when_world_is_busy_the_answer_says_so_and_passes_the_wait_on(world) -> None:
    api, public, _ = world
    api.busy = True
    response = httpx.post(f"{public}/app/mcp", headers={"Authorization": f"Bearer {FULL}",
                                                    "Accept": "application/json, text/event-stream"},
                          json={"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}})
    assert response.status_code == 503 and response.headers["Retry-After"] == "2"
    assert response.json()["error"] == {"code": "SERVICE_BUSY", "message": "world is busy; retry later.",
                                        "retryable": True, "retry_after_seconds": 2, "retry": BUSY_RETRY}


def test_busy_while_telling_the_contract_says_busy_and_is_not_remembered(world) -> None:
    api, public, _ = world
    api.list_busy = 2  # 列工具、第一次调工具都撞上忙
    names, result = anyio.run(_session, public, FULL, "world_get_object")
    assert names == set()
    assert result["error"] == {"code": "SERVICE_BUSY", "message": "world is busy; retry later.",
                               "retryable": True, "retry_after_seconds": 2, "retry": BUSY_RETRY}
    api.list_busy = 1  # 只有列工具撞上忙：同一会话里调工具时重新认出契约
    names, result = anyio.run(_session, public, FULL, "world_get_object")
    assert names == set() and result == {"object_id": OBJ, "seen_by": PEOPLE[FULL][2]}


def test_evidence_unavailable_says_what_to_do_and_stays_not_retryable(world) -> None:
    """/app/mcp 不带 instructions，没加载技能的 Agent 只看得到返回体：证据存储不可用时返回里自带怎么办（A33）。"""
    api, public, _ = world
    api.evidence_down = True
    _, result = anyio.run(_session, public, FULL, "world_get_object")
    error = result["error"]
    assert error["code"] == "EVIDENCE_UNAVAILABLE" and error["message"] == "Required evidence could not be verified."
    assert "不是忙" in error["next_step"] and "重试一次" in error["next_step"] and "如实告诉用户" in error["next_step"]
    assert "retryable" not in error and "retry_after_seconds" not in error and "idempotency_key" not in error


def test_a_scope_whose_contract_cannot_be_told_gets_no_tools(world) -> None:
    _, public, _ = world
    names, result = anyio.run(_session, public, EMPTY, "world_get_object")
    assert names == set() and result["error"]["code"] == "CONTRACT_UNKNOWN"


MODERN = "2026-07-28"
CLAUDE_CODE = {"name": "claude-code", "version": "2.1.327"}


def _modern(public: str, token: str, method: str, params: dict, meta: dict | None = None) -> httpx.Response:
    """MCP 2026-07-28 的一个请求，照 Claude Code 2.1.327 实测（O4）：没有 initialize、没有 Mcp-Session-Id，每个 POST 在
    params._meta 里自带协议版本、能力与客户端，头里带 mcp-method、mcp-name。mcp 2.2 每个这样的请求新建一个 Connection。"""
    envelope = {"io.modelcontextprotocol/protocolVersion": MODERN, "io.modelcontextprotocol/clientCapabilities": {},
                "io.modelcontextprotocol/clientInfo": CLAUDE_CODE, **(meta or {})}
    headers = {"Authorization": f"Bearer {token}", "Accept": "application/json, text/event-stream",
               "mcp-protocol-version": MODERN, "mcp-method": method}
    if method == "tools/call":
        headers["mcp-name"] = params["name"]
    return httpx.post(f"{public}/app/mcp", headers=headers,
                      json={"jsonrpc": "2.0", "id": 1, "method": method, "params": {**params, "_meta": envelope}})


def _modern_call(public: str, token: str, meta: dict | None = None) -> tuple[bool, dict]:
    """2026-07-28 的一次带参数的 tools/call（mcp 2.2 为了核 Mcp-Param 头，会先在另一个新 Connection 上列一次工具）。"""
    response = _modern(public, token, "tools/call", {"name": "world_get_object", "arguments": {"object_id": OBJ}}, meta)
    assert response.status_code == 200, response.text
    result = response.json()["result"]
    return result["isError"], json.loads(result["content"][0]["text"])


def _listed(api: FakeApi) -> list[str]:
    """选面那一跳（GET /v1/world/objects?limit=1）每次带的凭证。"""
    return [auth for path, auth, _ in api.seen if path.startswith("/v1/world/objects?")]


def test_on_2026_07_28_every_request_is_a_new_connection_yet_each_credential_tells_the_contract_once(world) -> None:
    """Claude Code 走 2026-07-28，每个请求一个新 Connection，按 Connection 记的工具从不命中。选面按凭证记 10 分钟：
    同一枚凭证连调只列一次对象；同一主体的另一枚凭证自己选一次。认凭证照旧每个请求一次，转发照旧用这次请求的凭证。"""
    api, public, _ = world
    tokens = (FULL, FULL, FULL, SECOND, SECOND, FULL)
    for token in tokens:
        failed, body = _modern_call(public, token)
        assert not failed and body == {"object_id": OBJ, "seen_by": PEOPLE[FULL][2]}
    assert _listed(api) == [f"Bearer {FULL}", f"Bearer {SECOND}"]
    # 选面时问的提醒连接（A29）随面一起记，和列对象同步
    assert [auth for path, auth, _ in api.seen if path == CONNECTION] == [f"Bearer {FULL}", f"Bearer {SECOND}"]
    forwarded = [auth for path, auth, _ in api.seen if path == f"/v1/world/objects/{OBJ}"]
    assert forwarded == [f"Bearer {token}" for token in tokens]
    assert [auth for path, auth, _ in api.seen if path == "/v1/whoami"] == [f"Bearer {token}" for token in tokens]


def test_on_2026_07_28_a_credential_whose_contract_cannot_be_told_is_asked_again_next_time(world) -> None:
    """选不出面不记：scope 后来有了对象，下一次调用就认得出。"""
    api, public, _ = world
    failed, body = _modern_call(public, EMPTY)
    assert failed and body["error"]["code"] == "CONTRACT_UNKNOWN"
    first = len(_listed(api))
    failed, body = _modern_call(public, EMPTY)
    assert failed and body["error"]["code"] == "CONTRACT_UNKNOWN"
    assert first >= 1 and len(_listed(api)) > first


def test_on_2026_07_28_a_revoked_credential_is_refused_although_its_face_is_remembered(world) -> None:
    """记住的只是面：吊销以后这枚凭证的请求在认凭证这一步就是 401，什么都不转发；同一主体的另一枚凭证照旧用它自己的。"""
    api, public, _ = world
    assert not _modern_call(public, FULL)[0]
    api.revoked.add(FULL)
    before = len(api.seen)
    response = _modern(public, FULL, "tools/call", {"name": "world_get_object", "arguments": {"object_id": OBJ}})
    assert response.status_code == 401
    assert 'resource_metadata="' in response.headers["WWW-Authenticate"]
    assert [path for path, _, _ in api.seen[before:]] == ["/v1/whoami"]
    assert not _modern_call(public, SECOND)[0]
    assert [auth for path, auth, _ in api.seen[before:] if path == f"/v1/world/objects/{OBJ}"] == [f"Bearer {SECOND}"]


def test_on_2026_07_28_calls_without_a_thread_share_a_session_and_thread_ids_split_them_unseen(world, traced) -> None:
    """Langfuse 的 sessionId：Claude Code 没有会话也没有对话标识，同一主体、同一客户端连调三次是同一个；Codex 带的
    threadId 按 sha256(<scope>/<主体>、threadId) 的前 16 位分组。原始 threadId 不进 session，也不进运行日志。"""
    _, public, logs = world
    for _ in range(3):
        assert not _modern_call(public, FULL)[0]
    one, two = str(uuid4()), str(uuid4())
    for thread in (one, one, two):
        assert not _modern_call(public, FULL, {"threadId": thread})[0]
    plain, threaded = traced.given[:3], traced.given[3:]
    assert len(traced.given) == 6 and len(set(plain)) == 1
    subject = f"{SCOPE}/{PEOPLE[FULL][2]}"
    assert threaded == [hashlib.sha256(f"{subject}\n{thread}".encode()).hexdigest()[:16] for thread in (one, one, two)]
    assert threaded[0] != threaded[2] and plain[0] not in threaded
    written = "".join(path.read_text() for path in (logs / "application").glob("*.jsonl"))
    assert all(thread not in session for thread in (one, two) for session in traced.given)
    assert one not in written and two not in written


class Fresh:
    """2026-07-28 的一个请求：mcp 2.2 每个请求新建 ServerSession 和背后的 Connection，这里每次一个新对象兼作两者。"""

    client_params = SimpleNamespace(client_info=types.Implementation(**CLAUDE_CODE))
    _connection = property(lambda self: self)


def test_a_remembered_face_is_chosen_again_after_ten_minutes(tmp_path: Path) -> None:
    """选面记 FACE_SECONDS（10 分钟），到期重新列对象、重新问提醒连接，scope 升级、HTTP 面恢复、提醒配好了都跟得上。
    时钟是假的。"""
    listed, probed, now = [], [], [0.0]

    def reply(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/v1/world/objects":
            listed.append(request.headers["Authorization"])
            return httpx.Response(200, json={"items": [{"object_id": OBJ, "contract_version": "world/0.3"}]})
        if request.url.path == CONNECTION:
            probed.append(request.headers["Authorization"])
        return httpx.Response(200, json={"object_id": OBJ})

    async def calls() -> None:
        token = AccessToken(token=FULL, client_id=hashlib.sha256(FULL.encode()).hexdigest(), scopes=[],
                            subject=f"{SCOPE}/{PEOPLE[FULL][2]}", claims={"access_level": "full"})
        async with httpx.AsyncClient(base_url="https://world.invalid", transport=httpx.MockTransport(reply)) as http:
            remote = RemoteTools(http, tmp_path, "auto", clock=lambda: now[0])
            for at in (0, FACE_SECONDS - 1, FACE_SECONDS + 1):
                now[0] = at
                ctx = SimpleNamespace(session=Fresh(), request=Request({"type": "http", "user": AuthenticatedUser(token)}))
                result = await remote.call_tool(ctx, types.CallToolRequestParams(name="world_get_object",
                                                                                 arguments={"object_id": OBJ}))
                assert not result.is_error

    anyio.run(calls)
    assert listed == probed == [f"Bearer {FULL}"] * 2


def _probed(tmp_path: Path, level: str, answer) -> tuple[set[str], list[tuple[str, str]]]:
    """经 RemoteTools 列一次工具（2026-07-28 的一个新 Connection，契约 auto），提醒连接那一问交给 answer(request)：交回答复，
    或抛出 httpx 的异常。交回列出的工具名与 HTTP 面收到的 (路径, Authorization)。"""
    seen = []

    def reply(request: httpx.Request) -> httpx.Response:
        seen.append((request.url.path, request.headers["Authorization"]))
        if request.url.path == "/v1/world/objects":
            return httpx.Response(200, json={"items": [{"object_id": OBJ, "contract_version": "world/0.3"}]})
        if request.url.path == CONNECTION:
            return answer(request)
        return httpx.Response(404, json={"error": {"code": "NOT_FOUND", "message": request.url.path}})

    async def listing() -> set[str]:
        token = AccessToken(token=FULL, client_id=hashlib.sha256(FULL.encode()).hexdigest(), scopes=[],
                            subject=f"{SCOPE}/{PEOPLE[FULL][2]}", claims={"access_level": level})
        async with httpx.AsyncClient(base_url="https://world.invalid", transport=httpx.MockTransport(reply)) as http:
            remote = RemoteTools(http, tmp_path, "auto")
            ctx = SimpleNamespace(session=Fresh(), request=Request({"type": "http", "user": AuthenticatedUser(token)}))
            return {tool.name for tool in (await remote.list_tools(ctx, None)).tools}

    return anyio.run(listing), seen


def _status(value: str):
    return lambda request: httpx.Response(200, json={"provider": "feishu", "status": value, "binding": None})


def _raises(error: type[httpx.TransportError]):
    def answer(request: httpx.Request) -> httpx.Response:
        raise error("synthetic failure", request=request)
    return answer


@pytest.mark.parametrize("level", ["full", "read"])
def test_not_configured_drops_only_the_notification_tools_from_either_face(tmp_path: Path, level: str) -> None:
    """A29：提醒连接明确答 200 not_configured，这一面只少那 11 个提醒工具；只读凭证只少提醒里的读工具，别的读工具都在。
    问的是调用者自己的凭证，只问一次。"""
    configured, _ = _probed(tmp_path / "configured", level, _status("unverified"))
    names, seen = _probed(tmp_path / "not-configured", level, _status("not_configured"))
    assert configured & NOTIFICATIONS == (NOTIFICATIONS if level == "full" else set(source_notifications.READS))
    assert names == configured - NOTIFICATIONS
    assert [auth for path, auth in seen if path == CONNECTION] == [f"Bearer {FULL}"]


@pytest.mark.parametrize("answer", [
    lambda request: httpx.Response(403, json={"error": {"code": "FORBIDDEN", "message": "no"}}),
    lambda request: httpx.Response(404, json={"error": {"code": "NOT_FOUND", "message": "no"}}),
    lambda request: httpx.Response(500, json={"error": {"code": "INTERNAL", "message": "internal error"}}),
    lambda request: httpx.Response(503, json=GovernedError("SERVICE_BUSY", retry_after=2).body(), headers={"Retry-After": "2"}),
    _raises(httpx.ReadTimeout),
    _raises(httpx.ConnectError),
    lambda request: httpx.Response(200, text="not_configured"),
    lambda request: httpx.Response(200, json=["not_configured"]),
    lambda request: httpx.Response(200, json={"provider": "feishu", "binding": None}),
    _status("something_new"),
], ids=["403", "404", "500", "503-busy", "timeout", "connect-error", "not-json", "not-an-object", "no-status", "other-status"])
def test_when_the_notification_connection_does_not_say_not_configured_every_tool_is_listed(tmp_path: Path, answer) -> None:
    """A29：只有明确的 not_configured 才少列。问不到（403、404、500、答忙、超时、连不上）、答非所问（不是 JSON、不是对象、
    没有 status）或别的状态，都照旧全列；选面不因此失败，也不报忙。"""
    configured, _ = _probed(tmp_path / "configured", "full", _status("unverified"))
    names, seen = _probed(tmp_path / "unknown", "full", answer)
    assert NOTIFICATIONS <= configured and names == configured
    assert [path for path, _ in seen].count(CONNECTION) == 1


KEEP_SECONDS = LOG_RETENTION_DAYS * 86400


def test_run_logs_older_than_30_days_are_removed_at_most_hourly(tmp_path: Path) -> None:
    old, fresh = tmp_path / "old.jsonl", tmp_path / "fresh.jsonl"
    for path in (old, fresh):
        path.write_text("{}\n")
    now = time.time()
    os.utime(old, (now - KEEP_SECONDS - 60, now - KEEP_SECONDS - 60))
    tools = RemoteTools(None, tmp_path, "auto")  # type: ignore[arg-type]
    tools.prune(now)
    assert not old.exists() and fresh.exists()
    os.utime(fresh, (now - KEEP_SECONDS - 60, now - KEEP_SECONDS - 60))
    tools.prune(now + 60)  # 一小时内不再查
    assert fresh.exists()
    tools.prune(now + 3601)
    assert not fresh.exists()


def test_the_authorization_server_issuer_matches_what_the_resource_metadata_names() -> None:
    """RFC 8414 §3.3：客户端逐字核对 issuer。受保护资源元数据里的授权服务地址没有结尾斜杠，授权服务元数据也不能有。"""
    from mcp.client.auth.utils import validate_metadata_issuer
    from mcp.shared.auth import OAuthMetadata
    from starlette.testclient import TestClient

    from memory_service_runtime.governed.oauth_routes import routes

    public = "https://world.example"
    remote = TestClient(create_app("http://127.0.0.1:9", public, Path("/tmp")))
    servers = remote.get("/.well-known/oauth-protected-resource/app/mcp").json()["authorization_servers"]
    metadata = TestClient(Starlette(routes=routes(public))).get("/.well-known/oauth-authorization-server").json()
    assert servers == [public] and metadata["issuer"] == public
    validate_metadata_issuer(OAuthMetadata.model_validate(metadata), servers[0])
