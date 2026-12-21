"""world-mcp 的追踪（tracing 模块）：默认关；开了每次工具调用一个 trace；参数与交给 Agent 的返回都记全文（11/18 定），
来源工具只记投影；每个节点的 input、output 各按 LIMIT_BYTES 截断（取上下文的 output 按 CONTEXT_LIMIT_BYTES）；转发的每个请求是 tool 下的一跳，input 是实际的方法、
路径与 query，output 是状态码，traceparent 指向它；凭证一类的值抹掉；追踪出任何错都不影响工具调用；真 SDK 把 trace
与两项规则分发到 Langfuse 的两个端点。

不连数据库、不连真 Langfuse：HTTP 面用 httpx.MockTransport，Langfuse 用本进程起的假服务。
"""
from __future__ import annotations

from contextlib import contextmanager
import gzip
import hashlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import secrets
import socket
import subprocess
import sys
import threading
import time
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

from world_mcp import tracing  # noqa: E402
from world_mcp.application import NOTIFICATION_CONNECTION  # noqa: E402
from world_mcp.remote import RemoteTools  # noqa: E402

OBJECT, EVENT, SELECTION = (str(uuid4()) for _ in range(3))
PRINCIPAL = f"{uuid4()}/{uuid4()}"
DISPLAY_NAME = "测试同事的 Claude Code"  # 调用主体的显示名（whoami 的 principal.display_name）
CLIENT = {"name": "tracing-test-client", "version": "9"}
WORLD_TOKEN = secrets.token_urlsafe(48)  # 和 world 签的凭证同一形态
DECLARATION = {"scene": f"{OBJECT}@1", "trigger": "world-daily 每日定时任务 2026-11-11",
               "human_acceptance": {"required": True, "acceptor": OBJECT}}
EVENT_ARGS = {"category": "other", "subject_refs": [f"{OBJECT}@1"], "occurred_at": "2026-11-11T09:00:00+08:00",
              "content": {"summary": "今日摘要：完成追踪方案", "note": f"误贴的凭证 {WORLD_TOKEN}"},
              "declaration": DECLARATION, "idempotency_key": f"world-mcp-{uuid4()}"}
RECEIPT = {"receipt_id": str(uuid4()), "event_id": EVENT, "status": "committed"}
MARKDOWN = "# 只给模型看的上下文正文"
PACK = {"context_pack_id": str(uuid4()), "context_pack": {"markdown": MARKDOWN, "chars": len(MARKDOWN)},
        "coverage": {"why": True}, "budget": {"used_chars": len(MARKDOWN), "max_chars": 4000}, "plan": {"trimmed": []}}
PRIVATE = "仅限来源的私密摘录"
TRACE = uuid4().hex
THREAD = str(uuid4())  # Codex 在 tools/call 的 _meta 里带的对话标识（UUIDv7 那样的串）


def thread_session(subject: str, thread: str) -> str:
    """带 threadId 的调用该落的 Langfuse sessionId（D5）：sha256(<scope>/<主体>、threadId) 的前 16 位。"""
    return hashlib.sha256(f"{subject}\n{thread}".encode()).hexdigest()[:16]


class Session:
    """mcp 2.2 的 ServerSession 每个请求新建，同一会话的请求共用背后的 Connection；这里一个对象兼作两者。"""
    client_params = SimpleNamespace(client_info=types.Implementation(**CLIENT))
    _connection = property(lambda self: self)


TOOL_ID = "0123456789abcdef"


def hop_id(n: int) -> str:
    """第 n 跳（从 1 起）的 observation id。"""
    return f"{n:016x}"


class FakeObservation:
    """kind 是记进 calls 的前缀：tool observation 记 update、end，它下面的跳记 hop、hop.update、hop.end。"""

    def __init__(self, calls: list, fail: str | None, id: str = TOOL_ID, kind: str = "") -> None:
        self.calls, self.fail, self.id, self.kind = calls, fail, id, kind
        self.hops: list[FakeObservation] = []

    def start_observation(self, **fields):
        if self.fail == "hop":
            raise RuntimeError("hop broke")
        self.calls.append(("hop", fields))
        self.hops.append(FakeObservation(self.calls, self.fail, hop_id(len(self.hops) + 1), "hop."))
        return self.hops[-1]

    def update(self, **fields):
        if self.fail == f"{self.kind}update":
            raise RuntimeError("update broke")
        self.calls.append((f"{self.kind}update", fields))

    def end(self):
        self.calls.append((f"{self.kind}end", {}))


def _unexpected(exc: BaseException) -> None:
    raise AssertionError(f"tracing warned: {exc!r}")


class FakeLangfuse:
    """记下追踪交给 SDK 的每一步；fail 指定哪一步抛错。"""

    def __init__(self, fail: str | None = None) -> None:
        self.calls: list = []
        self.fail = fail
        self.propagated: list[dict] = []

    @contextmanager
    def propagate(self, **attributes):
        self.propagated.append(attributes)
        yield

    def start_observation(self, **fields):
        if self.fail == "start":
            raise RuntimeError("start broke")
        self.calls.append(("start", fields))
        return FakeObservation(self.calls, self.fail)

    def create_score(self, **fields):
        if self.fail == "score":
            raise RuntimeError("score broke")
        self.calls.append(("score", fields))

    def shutdown(self):
        self.calls.append(("shutdown", {}))

    def step(self, kind: str) -> list[dict]:
        return [fields for name, fields in self.calls if name == kind]


def call(tmp_path, tracer, name, arguments, response, *, version="world/0.3", display_name=DISPLAY_NAME,
         meta=None):
    """经远程入口的 RemoteTools 办一次工具调用，交回结果、HTTP 面收到的请求、运行日志那一行与运行日志的会话。凭证的
    claims 同 WorldTokens 认出来的（display_name 为 None 的不带这一项）；meta 是 tools/call 的 _meta。
    选面时问的提醒连接（A29）照配置了提醒答，不算这次调用转发的请求。"""
    requests = []

    def reply(request):
        if request.url.path == NOTIFICATION_CONNECTION:
            return httpx.Response(200, json={"status": "unverified"})
        requests.append(request)
        return response(request) if callable(response) else response

    async def run():
        token = AccessToken(token="fake-tracing-test-token", client_id="test-client", scopes=[], subject=PRINCIPAL,
                            claims={"access_level": "full", **({"display_name": display_name} if display_name else {})})
        ctx = SimpleNamespace(session=Session(), request=Request({"type": "http", "user": AuthenticatedUser(token)}))
        # 和两个入口一样装上 REQUEST_HOOKS：开了 trace 的调用，转发的请求带 X-Request-ID。
        async with httpx.AsyncClient(base_url="https://world.invalid", transport=httpx.MockTransport(reply),
                                     event_hooks=tracing.REQUEST_HOOKS) as http:
            remote = RemoteTools(http, tmp_path, version, tracer=tracer)
            result = await remote.call_tool(ctx, types.CallToolRequestParams(name=name, arguments=arguments, _meta=meta))
            tools = await remote.tools_for(ctx)
            return result, requests, json.loads(tools.log.path.read_text().splitlines()[-1]), tools.log.session

    return anyio.run(run)


def prepared(request):
    if request.url.path == "/v1/actions/prepare":
        return httpx.Response(200, json={"expected_versions": []})
    return httpx.Response(200, json=RECEIPT)


def test_redaction_removes_credentials_and_keeps_ids_refs_digests_and_generated_keys():
    key = f"world-mcp-{uuid4()}"
    digest = "a" * 64
    value = {"token": "x", "Authorization": "y", "api_key": "z", "secret_note": "w", "password": "p",
             "idempotency_key": key, "digest": digest, "ref": f"{OBJECT}@3#why",
             "text": f"头 Bearer {WORLD_TOKEN} 尾，私钥 sk-lf-{uuid4()}，凭证 {WORLD_TOKEN}",
             "list": [WORLD_TOKEN, OBJECT]}
    clean = tracing.redacted(value)
    assert all(clean[name] == tracing.REDACTED for name in ("token", "Authorization", "api_key", "secret_note", "password"))
    assert (clean["idempotency_key"], clean["digest"], clean["ref"]) == (key, digest, f"{OBJECT}@3#why")
    assert WORLD_TOKEN not in json.dumps(clean) and "sk-lf-" not in json.dumps(clean)
    assert clean["text"].startswith("头 [redacted] 尾") and clean["list"] == [tracing.REDACTED, OBJECT]


def test_a_token_count_is_kept_and_anything_else_under_a_tokens_key_is_still_wiped():
    """11/19：取上下文预算里的 estimated_tokens 是个数，不是凭证，照记；键名以 tokens 结尾、值不是数的照旧整项抹。"""
    budget = {"max_chars": 24000, "used_chars": 763, "estimated_tokens": 191, "max_tokens": 4096.0}
    assert tracing.redacted({"budget": budget}) == {"budget": budget}
    for value in (WORLD_TOKEN, [WORLD_TOKEN], {"a": 1}, True, None):
        assert tracing.redacted({"refresh_tokens": value}) == {"refresh_tokens": tracing.REDACTED}
    assert tracing.redacted({"access_token": 191, "token_count": 3}) == {"access_token": tracing.REDACTED,
                                                                         "token_count": tracing.REDACTED}


def test_the_shared_read_content_module_imports_none_of_the_mcp_libraries():
    """runtime-api 进程也 import world_mcp.read_content（直调读的 read_refs、read_event_ids 用同一份判据）：它只用标准库，
    不拉进 mcp、httpx、jsonschema、anyio。"""
    code = ("import sys, world_mcp.read_content; "
            "print(sorted(name for name in ('mcp', 'httpx', 'jsonschema', 'anyio') if name in sys.modules))")
    run = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, check=True)
    assert run.stdout.strip() == "[]"


def test_tracing_is_off_unless_asked_and_a_bad_setup_only_warns(tmp_path, capsys):
    assert type(tracing.from_env({})) is tracing.Tracer and capsys.readouterr().err == ""
    assert type(tracing.from_env({tracing.MODE: "otel"})) is tracing.Tracer
    assert "must be langfuse" in capsys.readouterr().err
    assert type(tracing.from_env({tracing.MODE: "langfuse"})) is tracing.Tracer
    said = capsys.readouterr().err
    assert all(name in said for name in (tracing.BASE_URL, tracing.PUBLIC_KEY, tracing.SECRET_KEY_FILE))
    env = {tracing.MODE: "langfuse", tracing.BASE_URL: "http://127.0.0.1:9", tracing.PUBLIC_KEY: "pk-lf-test",
           tracing.SECRET_KEY_FILE: str(tmp_path / "missing")}
    assert type(tracing.from_env(env)) is tracing.Tracer and "cannot read" in capsys.readouterr().err
    (tmp_path / "empty").write_text("\n")
    assert type(tracing.from_env({**env, tracing.SECRET_KEY_FILE: str(tmp_path / "empty")})) is tracing.Tracer
    assert "is empty" in capsys.readouterr().err


def test_a_write_is_traced_in_full_with_its_trace_attributes_and_two_rule_scores(tmp_path):
    fake = FakeLangfuse()
    result, requests, line, _ = call(tmp_path, tracing.LangfuseTracer(fake, fake.propagate),
                                     "world_record_event", EVENT_ARGS, prepared, meta={"threadId": THREAD})
    assert not result.is_error and [r.url.path for r in requests] == ["/v1/actions/prepare", "/v1/actions"]
    [attributes] = fake.propagated
    assert attributes["user_id"] == PRINCIPAL and attributes["session_id"] == thread_session(PRINCIPAL, THREAD)
    assert THREAD not in json.dumps([fake.propagated, fake.calls], ensure_ascii=False)
    assert attributes["trace_name"] == "world_record_event"
    assert attributes["tags"] == ["path:plugin", "world/0.3", "channel:app", "client:tracing-test-client",
                                  "agent:world-daily"]
    [started] = fake.step("start")
    assert started["name"] == "world_record_event" and started["as_type"] == "tool"
    assert started["trace_context"]["trace_id"] == line["trace_id"] and len(line["trace_id"]) == 32
    [updated] = fake.step("update")
    assert updated["input"]["content"]["summary"] == EVENT_ARGS["content"]["summary"]
    assert WORLD_TOKEN not in json.dumps(fake.calls, ensure_ascii=False)
    assert updated["output"] == {"status": 200, "result": RECEIPT}
    assert updated["metadata"]["idempotency_key"] == EVENT_ARGS["idempotency_key"]
    assert "arguments" not in updated["metadata"] and updated["metadata"]["elapsed_ms"] >= 0
    assert updated["level"] is None and updated["status_message"] is None
    # 两跳（prepare、提交）各自开了又结束，都在 tool observation 之前结束。
    assert [name for name, _ in fake.calls] == ["start", "hop", "hop.update", "hop.end", "hop", "hop.update", "hop.end",
                                                "update", "end", "score", "score"]
    scores = {score["name"]: score for score in fake.step("score")}
    assert scores["tool_ok"]["value"] == 1 and scores["latency_ok"]["value"] == 1
    assert {score["trace_id"] for score in scores.values()} == {line["trace_id"]}
    assert {score["data_type"] for score in scores.values()} == {"BOOLEAN"}


def test_a_remote_tool_root_names_its_principal_without_changing_the_user_or_the_tags(tmp_path):
    """11/19 本人定（方案 A）：工具根节点 metadata 另记 principal_name（远程入口取认凭证那次 whoami 的显示名）；user 照旧是
    <scope>/<主体>，名字不进 tags；没拿到名字的不带这个键。运行日志那一行不加。"""
    named, unnamed = FakeLangfuse(), FakeLangfuse()
    _, _, line, _ = call(tmp_path / "named", tracing.LangfuseTracer(named, named.propagate), "world_record_event",
                         EVENT_ARGS, prepared)
    call(tmp_path / "unnamed", tracing.LangfuseTracer(unnamed, unnamed.propagate), "world_record_event", EVENT_ARGS,
         prepared, display_name=None)
    [updated] = named.step("update")
    assert updated["metadata"]["principal_name"] == DISPLAY_NAME and "principal_name" not in line
    assert named.propagated[0]["user_id"] == PRINCIPAL
    assert DISPLAY_NAME not in json.dumps(named.propagated, ensure_ascii=False)  # 不进 tags、user
    assert all("principal_name" not in hop["metadata"] for hop in named.step("hop.update"))  # 只上根节点
    assert "principal_name" not in unnamed.step("update")[0]["metadata"]


def test_a_tool_call_that_raised_still_names_its_principal_on_the_root(tmp_path):
    def broken(request):
        raise RuntimeError("the transport broke")

    fake = FakeLangfuse()
    with pytest.raises(RuntimeError):
        call(tmp_path, tracing.LangfuseTracer(fake, fake.propagate), "world_get_object", {"object_id": OBJECT}, broken)
    [updated] = fake.step("update")
    assert (updated["level"], updated["status_message"]) == ("ERROR", "RuntimeError")
    assert updated["metadata"]["principal_name"] == DISPLAY_NAME


class Fresh:
    """MCP 2026-07-28 的一个请求（Claude Code 2.1.327 实测，O4）：没有会话，mcp 2.2 每个请求新建 ServerSession 和背后的
    Connection，这里每次一个新对象兼作两者。client 为 None 是信封里没带 clientInfo。"""

    def __init__(self, client: dict | None = CLIENT) -> None:
        self.client_params = client and SimpleNamespace(client_info=types.Implementation(**client))

    _connection = property(lambda self: self)


class Sessions(tracing.Tracer):
    """只记下每次工具调用交给追踪的 session（Langfuse 的 sessionId），别的同不追踪。"""

    def __init__(self) -> None:
        self.given: list[str] = []

    def start(self, tool, arguments, *, session, **_):
        self.given.append(session)


def sessions(tmp_path, calls) -> list[str]:
    """经远程入口的 RemoteTools 逐个办 calls，每次都是 2026-07-28 的新 Connection，交回每次交给追踪的 session。
    calls 的每项是 (假时钟的秒数, 主体, 客户端, tools/call 的 _meta)。"""
    now, tracer = [0.0], Sessions()

    async def run():
        async with httpx.AsyncClient(base_url="https://world.invalid", transport=httpx.MockTransport(
                lambda request: httpx.Response(200, json={"object_id": OBJECT}))) as http:
            tools = RemoteTools(http, tmp_path, "world/0.3", tracer=tracer, clock=lambda: now[0])
            for at, subject, client, meta in calls:
                now[0] = at
                token = AccessToken(token="fake-tracing-test-token", client_id="test-client", scopes=[],
                                    subject=subject, claims={"access_level": "full"})
                ctx = SimpleNamespace(session=Fresh(client), request=Request({"type": "http", "user": AuthenticatedUser(token)}))
                result = await tools.call_tool(ctx, types.CallToolRequestParams(
                    name="world_get_object", arguments={"object_id": OBJECT}, _meta=meta))
                assert not result.is_error

    anyio.run(run)
    return tracer.given


MINUTE = 60


def test_on_2026_07_28_a_thread_id_groups_calls_by_its_hash_whatever_the_gap(tmp_path):
    """Codex 每次 tools/call 的 _meta 带 threadId（同一次对话不变），没有就看 x-codex-turn-metadata.thread_id：sessionId 是
    sha256(<scope>/<主体>、threadId) 的前 16 位，隔多久都一样，不同对话、不同主体各是各的；原始 threadId 不出现。"""
    other, second, someone = str(uuid4()), str(uuid4()), f"{uuid4()}/{uuid4()}"
    given = sessions(tmp_path, [(0, PRINCIPAL, CLIENT, {"threadId": THREAD}),
                                (120 * MINUTE, PRINCIPAL, CLIENT, {"threadId": THREAD, "sessionId": THREAD}),
                                (120 * MINUTE, PRINCIPAL, CLIENT, {"threadId": other}),
                                (120 * MINUTE, someone, CLIENT, {"threadId": THREAD}),
                                (120 * MINUTE, PRINCIPAL, CLIENT, {"x-codex-turn-metadata": {"thread_id": second,
                                                                                             "turn_id": "turn-1"}})])
    assert given == [thread_session(PRINCIPAL, THREAD), thread_session(PRINCIPAL, THREAD), thread_session(PRINCIPAL, other),
                     thread_session(someone, THREAD), thread_session(PRINCIPAL, second)]
    assert len(set(given)) == 4
    assert not any(thread in session for thread in (THREAD, other, second) for session in given)


def test_on_2026_07_28_without_a_thread_id_calls_at_most_15_minutes_apart_share_a_session(tmp_path):
    """Claude Code 每个请求一个新 Connection、也不带对话标识：同一主体、同一客户端，距上一次调用不超过 15 分钟就沿用上一个
    sessionId（14 分钟一次连着三次还是同一个），隔了 16 分钟另开一个。"""
    gaps = [(at * MINUTE, PRINCIPAL, CLIENT, None) for at in (0, 14, 28, 44, 45)]
    given = sessions(tmp_path, gaps)
    assert given[0] == given[1] == given[2] != given[3] == given[4]


def test_on_2026_07_28_without_a_thread_id_principals_and_clients_are_grouped_apart(tmp_path):
    someone, codex = f"{uuid4()}/{uuid4()}", {"name": "codex-mcp-client", "version": "0.167.0"}
    given = sessions(tmp_path, [(0, PRINCIPAL, CLIENT, None), (MINUTE, someone, CLIENT, None),
                                (2 * MINUTE, PRINCIPAL, codex, None), (3 * MINUTE, PRINCIPAL, None, None),
                                (4 * MINUTE, PRINCIPAL, CLIENT, None)])
    assert len(set(given[:4])) == 4 and given[4] == given[0]


def test_on_2026_07_28_unusable_thread_keys_fall_back_to_time_segments(tmp_path):
    """threadId、x-codex-turn-metadata 是客户端自己的扩展键，不在 MCP 规范里：类型不对、是空串就当没有，按时间分段，不报错。"""
    unusable = [None, {}, {"threadId": 7}, {"threadId": ""}, {"threadId": None, "x-codex-turn-metadata": "thread"},
                {"x-codex-turn-metadata": {"thread_id": ["x"]}}, {"x-codex-turn-metadata": {"thread_id": ""}}]
    given = sessions(tmp_path, [(index * MINUTE, PRINCIPAL, CLIENT, meta) for index, meta in enumerate(unusable)])
    assert len(set(given)) == 1


def test_the_session_table_is_capped_and_drops_its_oldest_entry(tmp_path, monkeypatch):
    """按主体加客户端记的表有条数上限（进程级，只增不减不行）：超出时最旧的一项先走，再来就另开一个。"""
    monkeypatch.setattr("world_mcp.remote.REMEMBERED", 2)
    first, second, third = (f"{uuid4()}/{uuid4()}" for _ in range(3))
    given = sessions(tmp_path, [(0, first, CLIENT, None), (1, second, CLIENT, None), (2, third, CLIENT, None),
                                (3, third, CLIENT, None), (4, first, CLIENT, None)])
    assert len(set(given[:3])) == 3 and given[3] == given[2] and given[4] not in given[:4]


def test_the_local_self_check_hands_back_the_principal_name_from_its_one_whoami(capsys):
    from world_mcp import server

    asked = []
    identity = {"principal": {"principal_type": "agent", "display_name": DISPLAY_NAME},
                "credential": {"access_level": "read"}}
    with httpx.Client(base_url="http://world.test", transport=httpx.MockTransport(
            lambda request: asked.append(request) or httpx.Response(200, json=identity))) as http:
        assert server.access_level(http) == ("read", DISPLAY_NAME) and len(asked) == 1
    with httpx.Client(base_url="http://world.test", transport=httpx.MockTransport(
            lambda request: httpx.Response(404, json={"detail": "Not Found"}))) as http:
        assert server.access_level(http) == ("full", None)  # 早于 whoami 的服务端：没有名字


def test_the_local_entry_names_its_principal_on_the_tool_root(tmp_path, monkeypatch):
    """本机 stdio 入口：main 启动自检那一次 whoami 拿到的显示名交给 _serve 建的 WorldTools，工具根节点上就有 principal_name。"""
    from contextlib import asynccontextmanager
    from world_mcp import server

    fake, made, results = FakeLangfuse(), {}, []
    real_client, real_async, real_server = httpx.Client, httpx.AsyncClient, server.Server

    def world(request):
        if request.url.path == "/v1/whoami":
            return httpx.Response(200, json={"principal": {"principal_type": "human", "display_name": DISPLAY_NAME},
                                             "credential": {"access_level": "full"}})
        if request.url.path == f"/v1/world/objects/{OBJECT}":
            return httpx.Response(200, json={"object_id": OBJECT})
        return httpx.Response(404, json={"error": {"code": "NOT_FOUND"}})

    class Stop(Exception):
        pass

    @asynccontextmanager
    async def no_stdio():  # 不真起 stdio：拿 _serve 装好的处理函数办一次工具调用就停
        params = types.CallToolRequestParams(name="world_get_object", arguments={"object_id": OBJECT})
        results.append(await made["on_call_tool"](SimpleNamespace(session=Session()), params))
        raise Stop
        yield

    for name, value in (("WORLD_API_URL", "https://world.invalid"), ("WORLD_AGENT_TOKEN", "fake-local-token"),
                        ("WORLD_CONTRACT_VERSION", "world/0.3"), ("WORLD_MCP_LOG_DIR", str(tmp_path))):
        monkeypatch.setenv(name, value)
    monkeypatch.setattr(server.httpx, "Client",
                        lambda *args, **kwargs: real_client(*args, **kwargs, transport=httpx.MockTransport(world)))
    monkeypatch.setattr(server.httpx, "AsyncClient",
                        lambda *args, **kwargs: real_async(*args, **kwargs, transport=httpx.MockTransport(world)))
    monkeypatch.setattr(server, "Server", lambda *args, **kwargs: made.update(kwargs) or real_server(*args, **kwargs))
    monkeypatch.setattr(server, "stdio_server", no_stdio)
    monkeypatch.setattr(server.tracing, "from_env", lambda: tracing.LangfuseTracer(fake, fake.propagate))
    with pytest.raises(Stop):
        server.main()
    [result] = results
    assert not result.is_error and json.loads(result.content[0].text) == {"object_id": OBJECT}
    [updated] = fake.step("update")
    assert updated["metadata"]["principal_name"] == DISPLAY_NAME


def test_a_refused_write_scores_zero_with_its_error_code(tmp_path):
    fake = FakeLangfuse()
    refusal = {"error": {"code": "INVALID_REQUEST", "message": "An Agent write must declare its scene."}}
    result, _, line, _ = call(tmp_path, tracing.LangfuseTracer(fake, fake.propagate), "world_record_event",
                              {**EVENT_ARGS, "declaration": None}, httpx.Response(422, json=refusal))
    assert result.is_error and line["error_code"] == "INVALID_REQUEST"
    [updated] = fake.step("update")
    assert updated["output"] == {"status": 422, "error": refusal["error"]}
    assert updated["level"] == "ERROR" and updated["status_message"] == "INVALID_REQUEST"
    [hop] = fake.step("hop.update")  # prepare 被拒就没有提交那一跳；被拒的这一跳记 ERROR
    assert hop["metadata"]["status"] == 422 and hop["level"] == "ERROR"
    assert "agent:world-daily" not in fake.propagated[0]["tags"]
    scores = {score["name"]: score for score in fake.step("score")}
    assert scores["tool_ok"]["value"] == 0 and scores["tool_ok"]["comment"] == "INVALID_REQUEST"


def test_a_context_read_hands_the_trace_exactly_what_the_agent_got(tmp_path):
    """11/18：读也记交给 Agent 的返回全文；取上下文交出的是 _shown 那部分（正文、六问覆盖、预算），答复里别的不交也不记。"""
    fake = FakeLangfuse()
    arguments = {"object_id": OBJECT, "question": "为什么做这件事？"}
    result, _, line, _ = call(tmp_path, tracing.LangfuseTracer(fake, fake.propagate), "world_get_context",
                              arguments, httpx.Response(200, json={**PACK, "plan": {"trimmed": [], "taken": PRIVATE}}))
    assert not result.is_error and MARKDOWN in result.content[0].text
    [updated] = fake.step("update")
    assert updated["input"] == arguments
    assert updated["output"] == {"status": 200, "result": json.loads(result.content[0].text)}
    assert updated["output"]["result"]["markdown"] == MARKDOWN and PRIVATE not in json.dumps(fake.calls, ensure_ascii=False)
    assert updated["metadata"]["context_pack_id"] == line["context_pack_id"]
    latency = {score["name"]: score for score in fake.step("score")}["latency_ok"]
    assert latency["comment"].endswith("budget 8000 ms")


@pytest.mark.parametrize("tool", sorted(tracing.CONTEXT_TOOLS))
def test_a_context_read_keeps_its_output_whole_up_to_the_context_limit(tmp_path, tool):
    """11/19：取上下文的 output 按 CONTEXT_LIMIT_BYTES（2 MiB）截，好看全交给 Agent 的上下文；input 仍按 LIMIT_BYTES
    （参数有长度上限，到不了 64 KiB，这里只核 output）。"""
    assert tracing.CONTEXT_LIMIT_BYTES == 2 * 1024 * 1024 and tracing.CONTEXT_TOOLS == {"world_get_context",
                                                                                         "world_get_company_context"}
    arguments = {"object_id": OBJECT, "question": "为什么？"} if tool == "world_get_context" else {"question": "为什么？"}
    outputs = []
    for markdown in ("长" * 100_000, "长" * 400_000):  # 发出去约 600 KB：64 KiB 以上、2 MiB 以内；约 2.4 MB：超了
        fake = FakeLangfuse()
        pack = {**PACK, "context_pack": {"markdown": markdown, "chars": len(markdown)}}
        result, _, _, _ = call(tmp_path, tracing.LangfuseTracer(fake, fake.propagate), tool, arguments,
                               httpx.Response(200, json=pack))
        assert not result.is_error
        [updated] = fake.step("update")
        assert updated["input"] == arguments
        outputs.append((json.loads(result.content[0].text), updated["output"]))
    (whole, kept), (_, cut) = outputs
    assert kept == {"status": 200, "result": whole} and tracing.LIMIT_BYTES < _size(kept) <= tracing.CONTEXT_LIMIT_BYTES
    assert cut["truncated"] is True and cut["bytes"] > tracing.CONTEXT_LIMIT_BYTES >= _size(cut)
    assert _size(cut) > tracing.CONTEXT_LIMIT_BYTES - 1024


@pytest.mark.parametrize("status", [200, 403])
def test_a_source_tool_hands_the_trace_only_the_logged_projection(tmp_path, status):
    fake = FakeLangfuse()
    increment = {"source_id": "source:1", "snapshot_version": "snapshot:2", "batch_id": "batch:3",
                 "items": [{"item_id": "item:1", "item_version": "v1", "classification": "fact", "quote": PRIVATE,
                            "value": PRIVATE}]}  # 形状同 test_world_source_logging_mcp
    body = {"items": [{"text": PRIVATE}]} if status == 200 else {"error": {"code": "SOURCE_REVOKED", "message": PRIVATE}}
    result, _, line, _ = call(tmp_path, tracing.LangfuseTracer(fake, fake.propagate), "world_app_sources_ingest",
                              {"selection_id": SELECTION, "selection_version": 1, "increment": increment},
                              httpx.Response(status, json=body))
    assert result.is_error == (status == 403)
    assert PRIVATE not in json.dumps(fake.calls, ensure_ascii=False)
    [updated] = fake.step("update")
    assert updated["input"] == line["arguments"] and updated["output"] == {"status": status}
    assert "channel:app" in fake.propagated[0]["tags"]


def test_a_write_answer_reaches_the_trace_as_the_agent_got_it(tmp_path):
    """11/18 改了规则：写入的答复整份记（带回的工作项、被引事件都在），不再只留回执级字段；来源工具另说（见上）。"""
    fake = FakeLangfuse()
    item = str(uuid4())
    body = {"synced": True, "item": {"item_id": item, "version": 2, "status": "rejected", "title": PRIVATE,
                                     "request": {"source": {"quote": PRIVATE}}, "pending": {"message": PRIVATE},
                                     "recorded_at": "2026-11-11T10:00:00Z"},
            "source_events": [{"event_id": EVENT, "content": {"text": PRIVATE}}]}
    result, _, _, _ = call(tmp_path, tracing.LangfuseTracer(fake, fake.propagate), "world_app_reject_work_item",
                           {"item_id": item, "expected_version": 1, "reason": None}, httpx.Response(200, json=body))
    assert not result.is_error and PRIVATE in result.content[0].text
    [updated] = fake.step("update")
    assert updated["output"] == {"status": 200, "result": body}


def test_a_source_tool_not_on_the_face_still_reaches_the_trace_only_projected(tmp_path):
    """面上没有的来源工具（这里是不存在的名字；本机入口上全部来源工具都是这样）调了答 INVALID_ARGUMENTS；
    trace 的参数照样先投影，不看工具在不在面上（独立核验第 2 条）。"""
    fake = FakeLangfuse()
    increment = {"source_id": "source:1", "snapshot_version": "snapshot:2", "batch_id": "batch:3",
                 "items": [{"item_id": "item:1", "item_version": "v1", "classification": "fact", "quote": PRIVATE}]}
    result, _, _, _ = call(tmp_path, tracing.LangfuseTracer(fake, fake.propagate), "world_app_sources_unknown",
                           {"selection_id": SELECTION, "selection_version": 1, "increment": increment},
                           httpx.Response(200, json={}))
    assert result.is_error and json.loads(result.content[0].text)["error"]["code"] == "INVALID_ARGUMENTS"
    assert PRIVATE not in json.dumps(fake.calls, ensure_ascii=False)
    [updated] = fake.step("update")
    assert updated["input"]["source_id"] == "source:1" and updated["output"] == {"status": None}


def test_a_failed_read_reaches_the_trace_with_its_error_code_and_message_but_no_detail(tmp_path):
    fake = FakeLangfuse()
    echo = "只在 detail 里的回显"
    refusal = {"error": {"code": "NOT_FOUND", "message": f"没有 {PRIVATE}", "detail": {"echo": echo}}}
    result, _, _, _ = call(tmp_path, tracing.LangfuseTracer(fake, fake.propagate), "world_get_object",
                           {"object_id": OBJECT}, httpx.Response(404, json=refusal))
    assert result.is_error
    assert echo not in json.dumps(fake.calls, ensure_ascii=False)
    assert fake.step("update")[0]["output"] == {"status": 404, "error": {"code": "NOT_FOUND", "message": f"没有 {PRIVATE}"}}


@pytest.mark.parametrize(("reply", "result"), [
    (httpx.Response(200, json={"object_id": OBJECT, "business": {"title": PRIVATE}}),
     {"object_id": OBJECT, "business": {"title": PRIVATE}}),
    (httpx.Response(200, text="不是 JSON 的答复"), "不是 JSON 的答复"),
])
def test_a_read_hands_the_trace_its_whole_answer_and_a_non_json_answer_as_text(tmp_path, reply, result):
    fake = FakeLangfuse()
    called, _, _, _ = call(tmp_path, tracing.LangfuseTracer(fake, fake.propagate), "world_get_object",
                           {"object_id": OBJECT}, reply)
    assert not called.is_error
    assert fake.step("update")[0]["output"] == {"status": 200, "result": result}


@pytest.mark.parametrize("fail", ["start", "update", "score", "hop", "hop.update"])
def test_a_broken_tracer_never_changes_the_tool_call(tmp_path, capsys, fail):
    fake = FakeLangfuse(fail)
    tracer = tracing.LangfuseTracer(fake, fake.propagate)
    result, requests, line, _ = call(tmp_path, tracer, "world_record_event", EVENT_ARGS, prepared)
    assert not result.is_error and json.loads(result.content[0].text) == RECEIPT
    assert [r.url.path for r in requests] == ["/v1/actions/prepare", "/v1/actions"]
    assert ("trace_id" in line) == (fail != "start")
    said = capsys.readouterr().err
    assert said.count("tracing skipped") == 1 and "tool calls are unaffected" in said


def test_an_untraced_call_logs_no_trace_id(tmp_path):
    _, requests, line, _ = call(tmp_path, tracing.Tracer(), "world_record_event", EVENT_ARGS, prepared)
    assert "trace_id" not in line
    # 没开追踪：不带 X-Request-ID、traceparent，照旧由 runtime-api 自己生成请求编号（A23 验收第 1 条）。
    assert [r.url.path for r in requests] == ["/v1/actions/prepare", "/v1/actions"]
    assert all("x-request-id" not in r.headers and "traceparent" not in r.headers for r in requests)


def test_every_request_of_a_traced_call_is_a_hop_under_the_tool_and_the_parent_of_its_traceparent(tmp_path):
    """A23：prepare 与提交都带同一个 X-Request-ID，就是这次的 trace id；runtime-api 的 span 据此落进同一条 trace。
    11/17 第 4 项：两个请求各是 tool 下的一跳「转发 方法 路由模板」，各自的 traceparent 指向自己那一跳：runtime-api 的请求节点
    挂在跳下面；跳的 metadata 只有 status 与耗时。"""
    fake = FakeLangfuse()
    result, requests, line, _ = call(tmp_path, tracing.LangfuseTracer(fake, fake.propagate), "world_record_event",
                                     EVENT_ARGS, prepared)
    assert not result.is_error and [r.url.path for r in requests] == ["/v1/actions/prepare", "/v1/actions"]
    assert {r.headers["x-request-id"] for r in requests} == {line["trace_id"]}
    assert [r.headers["traceparent"] for r in requests] == [f"00-{line['trace_id']}-{hop_id(n)}-01" for n in (1, 2)]
    # 11/18：跳的 input 是实际发出的方法与路径，output 是状态码；请求体、答复体不重复记（runtime-api 的请求节点有）。
    assert fake.step("hop") == [
        {"name": "转发 POST /v1/actions/prepare", "as_type": "span", "input": {"method": "POST", "path": "/v1/actions/prepare"}},
        {"name": "转发 POST /v1/actions", "as_type": "span", "input": {"method": "POST", "path": "/v1/actions"}}]
    hops = fake.step("hop.update")
    assert [hop["metadata"]["status"] for hop in hops] == [200, 200] and {hop["level"] for hop in hops} == {None}
    assert [hop["output"] for hop in hops] == [{"status": 200}, {"status": 200}]
    assert all(set(hop) == {"output", "metadata", "level"} and set(hop["metadata"]) == {"status", "elapsed_ms"}
               and isinstance(hop["metadata"]["elapsed_ms"], int) and hop["metadata"]["elapsed_ms"] >= 0 for hop in hops)
    assert EVENT_ARGS["content"]["summary"] not in json.dumps(fake.step("hop") + hops, ensure_ascii=False)
    assert "path:plugin" in fake.propagated[0]["tags"]
    assert tracing.SPAN.get() is None  # 调用结束就复位，下一次调用不会带上这一次的


def _work_item_rejected(request):
    return httpx.Response(200, json={"item": {"item_id": SELECTION, "version": 2}})


@pytest.mark.parametrize("tool, arguments, reply, hop", [
    ("world_get_object", {"object_id": OBJECT}, httpx.Response(200, json={}), "转发 GET /v1/world/objects/{object_id}"),
    ("world_get_context", {"object_id": OBJECT, "question": "为什么？"}, httpx.Response(200, json=PACK),
     "转发 POST /v1/world/objects/{object_id}/context"),
    ("world_prepare_record", EVENT_ARGS, httpx.Response(200, json={"expected_versions": []}),
     "转发 POST /v1/actions/prepare"),
    ("world_app_reject_work_item", {"item_id": SELECTION, "expected_version": 1, "reason": None}, _work_item_rejected,
     "转发 POST /v1/world-app/work-items/{item_id}/reject"),
])
def test_a_hop_is_named_by_the_route_template_without_the_actual_id(tmp_path, tool, arguments, reply, hop):
    """跳的名字取 Agent 面里 format 之前的模板（读、本人应用的写都一样），前缀「转发」后面和 runtime-api 请求节点的名字对得上，不带实际 id。"""
    fake = FakeLangfuse()
    result, requests, _, _ = call(tmp_path, tracing.LangfuseTracer(fake, fake.propagate), tool, arguments, reply)
    assert not result.is_error, result.content[0].text
    [request] = requests
    assert [opened["name"] for opened in fake.step("hop")] == [hop]
    assert f"{tracing.HOP} {request.method} {request.url.path}" == hop.format(object_id=OBJECT, item_id=SELECTION)
    assert OBJECT not in hop and SELECTION not in hop


def test_a_hop_input_is_the_actual_path_and_query_with_credentials_wiped(tmp_path):
    """跳的 input 是实际发出的路径（填好了真实 id）与 query：同一个键几次的是列表，凭证一类的值抹掉。"""
    fake = FakeLangfuse()
    result, requests, _, _ = call(tmp_path, tracing.LangfuseTracer(fake, fake.propagate), "world_find_events",
                                  {"subject": OBJECT, "q": f"误贴的凭证 {WORLD_TOKEN}", "limit": 5},
                                  httpx.Response(200, json={"events": []}))
    assert not result.is_error
    [request] = requests
    [opened] = fake.step("hop")
    assert opened["input"] == {"method": "GET", "path": "/v1/world/events",
                               "query": {"subject": OBJECT, "q": f"误贴的凭证 {tracing.REDACTED}", "limit": "5"}}
    assert WORLD_TOKEN not in json.dumps(fake.calls, ensure_ascii=False) and WORLD_TOKEN in str(request.url)
    observation = FakeObservation([], None)
    span = tracing.Span(observation, TRACE, 0.0, 1, _unexpected)
    span.hop(httpx.Request("GET", f"https://world.invalid/v1/world/objects/{OBJECT}?cursor=a&cursor=b&token=s"))
    assert observation.calls[0][1]["input"] == {"method": "GET", "path": f"/v1/world/objects/{OBJECT}",
                                                "query": {"cursor": ["a", "b"], "token": tracing.REDACTED}}


def test_a_source_tool_hop_records_only_the_projection_of_its_query(tmp_path):
    """#66：按名字找候选，名字走 query、可能来自会议原文：请求照发，跳的 query 同工具参数一样只记投影。"""
    fake = FakeLangfuse()
    result, requests, _, _ = call(tmp_path, tracing.LangfuseTracer(fake, fake.propagate),
                                  "world_app_sources_find_candidates",
                                  {"selection_id": SELECTION, "name": PRIVATE, "limit": 5},
                                  httpx.Response(200, json={"candidates": [{"title": PRIVATE}]}))
    assert not result.is_error
    [request] = requests
    assert dict(request.url.params) == {"name": PRIVATE, "limit": "5"}
    assert PRIVATE not in json.dumps(fake.calls, ensure_ascii=False)
    [opened] = fake.step("hop")
    assert opened["input"] == {"method": "GET", "path": f"/v1/world-app/sources/{SELECTION}/candidates"}


def _size(value) -> int:
    """SDK 发出的字节数：langfuse 5.2.0 序列化 input、output 用 json.dumps(cls=EventSerializer)，汉字转义成 6 字节。"""
    try:
        from langfuse._utils.serializer import EventSerializer
    except ImportError:
        return len(json.dumps(value).encode())
    return len(json.dumps(value, cls=EventSerializer).encode())


def test_a_value_over_the_limit_is_cut_to_a_marked_head_that_fits_as_the_sdk_sends_it():
    """上限按 SDK 发出的 JSON 量（汉字 6 字节一个）：12000 个汉字的 UTF-8 不到 64 KiB，发出去却超了，照样截。"""
    small = {"text": "短"}
    assert tracing.capped(small) is small and tracing.LIMIT_BYTES == 64 * 1024
    for text in ("中" * 12_000, "a" * 70_000, '"\\' * 30_000, "e\u0301" * 8_000 + "😀" * 5_000):
        value = {"content": text, "n": 1}
        cut = tracing.capped(value)
        assert set(cut) == {"truncated", "bytes", "head"} and cut["truncated"] is True
        assert cut["bytes"] == _size(value) > tracing.LIMIT_BYTES
        assert tracing.LIMIT_BYTES - 1024 < _size(cut) <= tracing.LIMIT_BYTES
        assert json.dumps(value, ensure_ascii=False, separators=(",", ":")).startswith(cut["head"])
        cut["head"].encode("utf-8")  # 没有切坏的字符（半个代理对编不成 UTF-8）
    assert tracing.capped("x" * tracing.LIMIT_BYTES)["bytes"] == tracing.LIMIT_BYTES + 2  # 量的是 JSON：带引号
    assert tracing.capped("中" * 10_000) == "中" * 10_000  # 发出去 60002 字节，不截
    wide = tracing.capped("中" * 12_000, limit=80_000)  # 上限可以另给：取上下文的 output 用 CONTEXT_LIMIT_BYTES
    assert wide == "中" * 12_000 and tracing.capped("中" * 12_000, limit=1024)["bytes"] == 72_002
    assert 0 < _size(tracing.capped("中" * 12_000, limit=1024)) <= 1024


def test_a_tool_input_and_output_over_the_limit_are_each_cut_and_credentials_are_wiped_first(tmp_path):
    fake = FakeLangfuse()
    long = f"开头误贴的凭证 {WORLD_TOKEN} " + "长" * 30_000  # 先抹再截：截下来的开头里也没有凭证
    arguments = {**EVENT_ARGS, "content": {"summary": long}}
    answer = {**RECEIPT, "echo": long}
    result, _, _, _ = call(tmp_path, tracing.LangfuseTracer(fake, fake.propagate), "world_record_event", arguments,
                           lambda request: httpx.Response(200, json={"expected_versions": []})
                           if request.url.path == "/v1/actions/prepare" else httpx.Response(200, json=answer))
    assert not result.is_error and json.loads(result.content[0].text) == answer  # 调用方拿到的不截
    [updated] = fake.step("update")
    for given in (updated["input"], updated["output"]):
        assert given["truncated"] is True and given["bytes"] > tracing.LIMIT_BYTES >= _size(given)
        assert given["head"].startswith("{") and tracing.REDACTED in given["head"]
    assert WORLD_TOKEN not in json.dumps(fake.calls, ensure_ascii=False)
    assert updated["metadata"]["idempotency_key"] == EVENT_ARGS["idempotency_key"]  # metadata 不截


def test_a_request_that_got_no_answer_ends_its_hop_as_an_error_when_the_tool_call_ends(tmp_path):
    """连不上、超时：答复钩子等不到，这一跳在工具调用收尾时以 ERROR、status=None 结束，在 tool 之前，不留着不结束。"""
    def refuse(request):
        raise httpx.ConnectError("connection refused", request=request)

    fake = FakeLangfuse()
    result, requests, _, _ = call(tmp_path, tracing.LangfuseTracer(fake, fake.propagate), "world_record_event",
                                  EVENT_ARGS, refuse)
    assert json.loads(result.content[0].text)["error"]["code"] == "HTTP_UNAVAILABLE"
    assert requests[0].headers["traceparent"].split("-")[2] == hop_id(1)
    [hop] = fake.step("hop.update")
    assert hop["metadata"]["status"] is None and hop["level"] == "ERROR" and hop["metadata"]["elapsed_ms"] >= 0
    assert [name for name, _ in fake.calls][:5] == ["start", "hop", "hop.update", "hop.end", "update"]


class Body(httpx.AsyncByteStream):
    """答复正文：等 delay 秒再给；broken 的给不完，读到一半断掉。"""

    def __init__(self, delay: float = 0.0, broken: bool = False) -> None:
        self.delay, self.broken = delay, broken

    async def __aiter__(self):
        await anyio.sleep(self.delay)
        if self.broken:
            raise httpx.ReadError("connection dropped while reading the body")
        yield json.dumps({"object_id": OBJECT}).encode()


def test_a_hop_lasts_until_the_answer_body_is_read(tmp_path):
    fake = FakeLangfuse()
    slow = lambda request: httpx.Response(200, headers={"Content-Type": "application/json"}, stream=Body(delay=0.3))  # noqa: E731
    result, _, _, _ = call(tmp_path, tracing.LangfuseTracer(fake, fake.propagate), "world_get_object",
                           {"object_id": OBJECT}, slow)
    assert json.loads(result.content[0].text) == {"object_id": OBJECT}
    [hop] = fake.step("hop.update")
    assert hop["metadata"]["status"] == 200 and hop["metadata"]["elapsed_ms"] >= 300


def test_a_body_that_breaks_off_fails_the_call_as_it_does_untraced_and_its_hop_ends_as_an_error(tmp_path):
    """钩子里读正文断了：错原样抛给转发的那一处，工具调用的结果和不追踪时一样；这一跳没拿到完整答复，收尾时 ERROR。"""
    broken = lambda request: httpx.Response(200, stream=Body(broken=True))  # noqa: E731
    fake = FakeLangfuse()
    traced, _, _, _ = call(tmp_path / "traced", tracing.LangfuseTracer(fake, fake.propagate), "world_get_object",
                           {"object_id": OBJECT}, broken)
    untraced, _, _, _ = call(tmp_path / "untraced", tracing.Tracer(), "world_get_object", {"object_id": OBJECT}, broken)
    assert traced.content[0].text == untraced.content[0].text
    assert json.loads(traced.content[0].text)["error"] == {"code": "HTTP_UNAVAILABLE", "message": "ReadError"}
    [hop] = fake.step("hop.update")
    assert hop["metadata"]["status"] is None and hop["level"] == "ERROR"


def test_a_hop_that_failed_to_open_leaves_the_tool_observation_as_the_parent(tmp_path, capsys):
    fake = FakeLangfuse("hop")
    result, requests, line, _ = call(tmp_path, tracing.LangfuseTracer(fake, fake.propagate), "world_record_event",
                                     EVENT_ARGS, prepared)
    assert not result.is_error
    assert {r.headers["traceparent"] for r in requests} == {f"00-{line['trace_id']}-{TOOL_ID}-01"}
    assert fake.step("update") and fake.step("hop.update") == []
    assert capsys.readouterr().err.count("tracing skipped") == 1


def test_choosing_the_contract_version_is_outside_the_tool_call_and_opens_no_hop(tmp_path):
    """远程入口 auto 选面时列的那一个对象不在工具调用里：不带头、不开跳（C2「不带头的请求」）。选面时问的提醒连接（A29）
    同样不开跳：开了的跳只有工具转发的那一个。"""
    def reply(request):
        if request.url.path == "/v1/world/objects":
            return httpx.Response(200, json={"items": [{"contract_version": "world/0.3"}]})
        return httpx.Response(200, json={})

    fake = FakeLangfuse()
    _, requests, _, _ = call(tmp_path, tracing.LangfuseTracer(fake, fake.propagate), "world_get_object",
                             {"object_id": OBJECT}, reply, version="auto")
    assert [r.url.path for r in requests] == ["/v1/world/objects", f"/v1/world/objects/{OBJECT}"]
    assert "x-request-id" not in requests[0].headers and "traceparent" not in requests[0].headers
    assert [opened["name"] for opened in fake.step("hop")] == ["转发 GET /v1/world/objects/{object_id}"]


def test_a_trace_that_failed_to_open_sends_no_request_id(tmp_path):
    fake = FakeLangfuse("start")
    _, requests, line, _ = call(tmp_path, tracing.LangfuseTracer(fake, fake.propagate), "world_record_event",
                                EVENT_ARGS, prepared)
    assert "trace_id" not in line
    assert all("x-request-id" not in r.headers and "traceparent" not in r.headers for r in requests)


def test_the_remote_channel_forwards_through_a_client_with_the_request_id_hook(tmp_path, monkeypatch):
    from world_mcp import remote

    made = []
    real = httpx.AsyncClient

    def recording(*args, **kwargs):
        made.append(kwargs)
        return real(*args, **kwargs)

    monkeypatch.setattr(remote.httpx, "AsyncClient", recording)
    remote.create_app("http://127.0.0.1:9", "https://world.invalid", tmp_path)
    assert len(made) == 1 and made[0]["event_hooks"] is tracing.REQUEST_HOOKS


def test_the_local_entry_forwards_through_a_client_that_sends_the_request_id(tmp_path, monkeypatch):
    """本机 stdio 入口（server._serve，独立核验 g）：按它实际建客户端的参数发一个请求，开了 trace 就带 X-Request-ID，
    开一跳、答复回来把它结束。"""
    from contextlib import asynccontextmanager
    from world_mcp import server

    made, seen, calls = [], [], []
    real = httpx.AsyncClient

    class Stop(Exception):
        pass

    @asynccontextmanager
    async def no_stdio():
        raise Stop  # 不真起 stdio：客户端已经建好，到这里就够了
        yield

    monkeypatch.setattr(server.httpx, "AsyncClient", lambda *args, **kwargs: made.append(kwargs) or real(*args, **kwargs))
    monkeypatch.setattr(server, "stdio_server", no_stdio)
    with pytest.raises(Stop):
        anyio.run(server._serve, "https://world.invalid", "fake-local-token", tmp_path, server.FACE)
    [kwargs] = made
    assert kwargs["event_hooks"] is tracing.REQUEST_HOOKS

    async def send():
        transport = httpx.MockTransport(lambda request: seen.append(request) or httpx.Response(200, json={}))
        async with real(**kwargs, transport=transport) as http:
            await http.get("/v1/whoami")  # 不在工具调用里：不带
            marker = tracing.SPAN.set(tracing.Span(FakeObservation(calls, None), TRACE, 0.0, 1, _unexpected))
            try:
                await http.post("/v1/actions", json={})
            finally:
                tracing.SPAN.reset(marker)

    anyio.run(send)
    assert [request.headers.get("x-request-id") for request in seen] == [None, TRACE]
    assert [request.headers.get("traceparent") for request in seen] == [None, f"00-{TRACE}-{hop_id(1)}-01"]
    assert [name for name, _ in calls] == ["hop", "hop.update", "hop.end"]  # 不在工具调用里的 whoami 没开跳


class FakeLangfuseServer:
    """假的 Langfuse：收 OTLP（gzip 的 protobuf）与分数（JSON），只记下来（span 另记每批 resource 的属性），一律答 200。"""

    def __init__(self) -> None:
        self.spans: list = []
        self.resources: list[dict] = []
        self.scores: list[dict] = []
        self.authorized: set[bool] = set()
        server = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_POST(self):
                raw = self.rfile.read(int(self.headers.get("Content-Length") or 0))
                server.authorized.add(self.headers.get("Authorization", "").startswith("Basic "))
                if self.path == "/api/public/otel/v1/traces":
                    from opentelemetry.proto.collector.trace.v1.trace_service_pb2 import ExportTraceServiceRequest
                    if self.headers.get("Content-Encoding") == "gzip":
                        raw = gzip.decompress(raw)
                    request = ExportTraceServiceRequest.FromString(raw)
                    server.spans.extend(span for resource in request.resource_spans
                                        for scope in resource.scope_spans for span in scope.spans)
                    server.resources.extend({attribute.key: attribute.value.string_value
                                             for attribute in resource.resource.attributes}
                                            for resource in request.resource_spans)
                    self.send_response(200)
                    self.send_header("Content-Type", "application/x-protobuf")
                    self.end_headers()
                    return
                if self.path == "/api/public/scores":
                    body = json.loads(raw)
                    server.scores.extend(body if isinstance(body, list) else body.get("scores", [body]))
                    reply = json.dumps({"successes": [], "errors": []}).encode()
                else:
                    reply = b"{}"
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(reply)))
                self.end_headers()
                self.wfile.write(reply)

        self.http = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.http.server_address[1]}"
        threading.Thread(target=self.http.serve_forever, daemon=True).start()

    def close(self) -> None:
        self.http.shutdown()


def _attributes(span) -> dict:
    return {attribute.key: attribute.value.string_value or list(attribute.value.array_value.values)
            for attribute in span.attributes}


def _environment(url: str, tmp_path) -> dict:
    secret = tmp_path / "langfuse-secret-key"
    secret.write_text(f"sk-lf-{uuid4()}\n")
    return {tracing.MODE: "langfuse", tracing.BASE_URL: url, tracing.PUBLIC_KEY: f"pk-lf-{uuid4()}",
            tracing.SECRET_KEY_FILE: str(secret), tracing.ENVIRONMENT: "test"}


def test_the_real_sdk_sends_the_trace_and_both_scores_to_langfuse(tmp_path):
    pytest.importorskip("langfuse")
    langfuse = FakeLangfuseServer()
    try:
        tracer = tracing.from_env(_environment(langfuse.url, tmp_path))
        assert isinstance(tracer, tracing.LangfuseTracer)
        _, requests, line, _ = call(tmp_path, tracer, "world_record_event", EVENT_ARGS, prepared,
                                    meta={"threadId": THREAD})
        tracer.shutdown()
    finally:
        langfuse.close()
    [span] = [span for span in langfuse.spans if span.name == "world_record_event"]
    assert span.trace_id.hex() == line["trace_id"]
    # 两跳是 tool observation 的子节点；转发请求带的 traceparent 指的正是发出去的那一跳（runtime-api 据此把它的请求节点
    # 挂在下面）。
    hops = [hop for hop in langfuse.spans if hop.name.startswith("转发 ")]
    assert [hop.name for hop in hops] == ["转发 POST /v1/actions/prepare", "转发 POST /v1/actions"]
    assert {(hop.trace_id.hex(), hop.parent_span_id.hex()) for hop in hops} == {(line["trace_id"], span.span_id.hex())}
    assert [r.headers["traceparent"] for r in requests] == [f"00-{line['trace_id']}-{hop.span_id.hex()}-01" for hop in hops]
    for hop, path in zip(hops, ("/v1/actions/prepare", "/v1/actions")):
        given = _attributes(hop)
        assert given["langfuse.observation.type"] == "span"
        assert json.loads(given["langfuse.observation.input"]) == {"method": "POST", "path": path}
        assert json.loads(given["langfuse.observation.output"]) == {"status": 200}
        assert given["langfuse.observation.metadata.status"] == "200" and "langfuse.observation.metadata.elapsed_ms" in given
        assert "langfuse.observation.level" not in given and hop.end_time_unix_nano <= span.end_time_unix_nano
    attributes = _attributes(span)
    assert attributes["langfuse.observation.type"] == "tool"
    assert attributes["user.id"] == PRINCIPAL and attributes["session.id"] == thread_session(PRINCIPAL, THREAD)
    assert json.loads(attributes["langfuse.observation.input"])["content"]["summary"] == EVENT_ARGS["content"]["summary"]
    assert json.loads(attributes["langfuse.observation.output"]) == {"status": 200, "result": RECEIPT}
    assert WORLD_TOKEN not in json.dumps({key: str(value) for key, value in attributes.items()}, ensure_ascii=False)
    assert [tag.string_value for tag in attributes["langfuse.trace.tags"]][-1] == "agent:world-daily"
    assert {(score["name"], score["value"], score["traceId"]) for score in langfuse.scores} == {
        ("tool_ok", 1.0, line["trace_id"]), ("latency_ok", 1.0, line["trace_id"])}
    assert langfuse.authorized == {True}
    # 用自己的 TracerProvider，没接管进程全局的那个：mcp 库用全局 tracer 开的 span 仍是空操作，发不到 Langfuse。
    from opentelemetry import trace
    assert isinstance(trace.get_tracer_provider(), trace.ProxyTracerProvider)


@pytest.mark.parametrize(("given", "named"), [(None, "world-mcp"), ("  ", "world-mcp"),
                                             ("world-mcp-staging", "world-mcp-staging")])
def test_the_real_sdk_names_the_service_world_mcp_unless_otel_service_name_is_set(tmp_path, given, named):
    """11/19 定：节点的 service.name 在代码里给默认值 world-mcp（以前是 unknown_service:python）；部署里显式设了
    OTEL_SERVICE_NAME 的照它的。"""
    pytest.importorskip("langfuse")
    langfuse = FakeLangfuseServer()
    try:
        tracer = tracing.from_env({**_environment(langfuse.url, tmp_path),
                                   **({"OTEL_SERVICE_NAME": given} if given else {})})
        call(tmp_path, tracer, "world_record_event", EVENT_ARGS, prepared)
        tracer.shutdown()
    finally:
        langfuse.close()
    assert len(langfuse.spans) == 3 and {resource["service.name"] for resource in langfuse.resources} == {named}


def test_the_real_sdk_sends_a_hop_that_got_no_answer_as_an_error(tmp_path):
    """真 SDK：连不上的那一跳以 ERROR 发出去；status=None 的键 SDK 不写，Langfuse 里就是没有 status、只有耗时。"""
    pytest.importorskip("langfuse")

    def refuse(request):
        raise httpx.ConnectError("connection refused", request=request)

    langfuse = FakeLangfuseServer()
    try:
        tracer = tracing.from_env(_environment(langfuse.url, tmp_path))
        call(tmp_path, tracer, "world_get_object", {"object_id": OBJECT}, refuse)
        tracer.shutdown()
    finally:
        langfuse.close()
    [tool] = [span for span in langfuse.spans if span.name == "world_get_object"]
    [hop] = [span for span in langfuse.spans if span.name == "转发 GET /v1/world/objects/{object_id}"]
    given = _attributes(hop)
    assert hop.parent_span_id == tool.span_id and given["langfuse.observation.level"] == "ERROR"
    assert "langfuse.observation.metadata.status" not in given and "langfuse.observation.metadata.elapsed_ms" in given
    assert hop.end_time_unix_nano <= tool.end_time_unix_nano


def test_runtime_api_reads_the_traceparent_world_mcp_sends_as_the_hop(tmp_path):
    """两边对上（问题 a）：world-mcp 带的 traceparent，runtime-api 解出来就是这次的 trace id 和这个请求那一跳的 id。"""
    from memory_service_runtime import tracing as runtime_tracing

    fake = FakeLangfuse()
    _, requests, line, _ = call(tmp_path, tracing.LangfuseTracer(fake, fake.propagate), "world_record_event",
                                EVENT_ARGS, prepared)
    assert [runtime_tracing.parent_of([r.headers["traceparent"]]) for r in requests] == [
        (line["trace_id"], hop_id(1)), (line["trace_id"], hop_id(2))]


def test_every_route_world_mcp_forwards_to_is_a_runtime_api_route():
    """跳的名字「转发」后面的「方法 路由模板」要和 runtime-api 请求节点的名字对得上（那边取路由的模板）：各面转发的每个模板都得是
    runtime-api 路由表里的一条，方法也对。加工具、改路径时漏改一边，这里就不过。"""
    from memory_service_app.main import app
    from world_mcp import application, server

    faces = [server.face_for(version) for version in server.CONTRACT_VERSIONS]
    faces.append(application.face(server.face_for("world/0.3")))  # 本人应用入口只跟 0.3
    forwarded = {(method, path) for face in faces for method, path, _ in face.reads.values()}
    forwarded |= {("POST", path) for face in faces for path in face.posts.values()}
    forwarded |= {("POST", server.PREPARE), ("POST", server.COMMIT), ("GET", application.NOTIFICATION_CONNECTION)}
    routes = {(method.upper(), path) for path, operations in app.openapi()["paths"].items() for method in operations}
    assert len(forwarded) > 50 and forwarded - routes == set()


def test_an_unreachable_langfuse_does_not_slow_the_tool_call(tmp_path):
    pytest.importorskip("langfuse")
    with socket.socket() as probe:  # 拿一个刚空出来、没人听的端口
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    tracer = tracing.from_env(_environment(f"http://127.0.0.1:{port}", tmp_path))
    began = time.monotonic()
    result, _, line, _ = call(tmp_path, tracer, "world_record_event", EVENT_ARGS, prepared)
    took = time.monotonic() - began
    assert not result.is_error and "trace_id" in line and took < 2
    began = time.monotonic()
    tracer.shutdown()
    assert time.monotonic() - began < 30  # 退出时最多等发送超时与重试，不卡死
