"""world-mcp 工具调用的追踪：发到 Langfuse，每次工具调用一个 trace，默认关。

开关与凭证（远程入口的容器里设；同事本机的 stdio 入口不设就不开）：
- WORLD_MCP_TRACING=langfuse 才开；空着就关；别的值在 stderr 提示一句，照样关。
- WORLD_LANGFUSE_BASE_URL（例如 http://192.0.2.65:3000）、WORLD_LANGFUSE_PUBLIC_KEY；私钥只从
  WORLD_LANGFUSE_SECRET_KEY_FILE 指的文件读，不收环境变量。WORLD_LANGFUSE_ENVIRONMENT 可选（例如 production）。
- 缺一项、私钥文件读不了或是空的、没装 tracing extra、SDK 起不来：stderr 打一行，服务照常，不追踪。

记什么（2026-11-11 定写入全文、读取只记元数据；11/18 本人改成两头都记全文，来源工具仍只记投影）：
- 一次工具调用一个 trace，根 observation（类型 tool）名就是工具名；session 在远程入口是 threadId 的哈希，没有 threadId
  就按主体加客户端、相邻调用不超过 15 分钟分段（remote 模块，D5），本机入口仍是运行日志的会话；user 是调用主体
  （<scope>/<主体>，本机入口没有）；tags 是 path:plugin（按「插件这一路」筛就用它）、契约版本、入口、客户端名，写入声明
  的 trigger 带 world-daily 的另打 agent:world-daily。
- 这次调用转给 HTTP 面的每个请求都带 X-Request-ID，值就是这次的 trace id（REQUEST_HOOKS 装在转发用的 httpx 客户端上）：
  runtime-api 的运行日志与它自己的追踪（memory_service_runtime.tracing）按这个 id 落在同一个 trace 下。
- 每个转发的请求在 tool observation 下开一跳（类型 span），名字是「转发 方法 路由模板」（HOP）：模板是 Agent 面里 format 之前的那个
  路径，转发时放在请求的 extensions[ROUTE] 里带给钩子，名字里不带实际 id；没带模板的（路径本身没有占位）用原始 path。
  「转发」后面那段与 runtime-api 请求节点的名字一样（测试核每个模板都是 runtime-api 的路由）；加前缀是为了按名字
  只数请求节点时不把插件请求数两遍（11/17 本人定）。请求另带 W3C
  traceparent，父节点就是这一跳：runtime-api 的请求节点挂在它下面，trace 名还是工具名（不带的话 runtime-api 那条也当
  trace 的开头记，trace 名被换成路由模板，A23 问题 a）；这一跳没开成的，父节点退回 tool observation。写入的 prepare、
  提交各是一跳，一次调用发几个请求就有几跳，所以 runtime-api 没记下的读（抽样没抽中）在 Tree 里也看得到。
- 一跳的 input 是实际发出的方法、路径（填好了真实 id）与 query（来源工具的 query 只记 source_log_arguments 的投影：按名字
  找候选的名字可能来自会议原文），output 是状态码；请求体、答复体不在这里记。一条 trace 里
  正文只留一份（11/19 定）：成功的在 tool observation 上（参数与交给 Agent 的返回），下面 runtime-api 的请求节点只记字节数
  与指纹（sha256 前 16 位）；失败的（≥400）runtime-api 的请求节点照旧记全文。一跳的 metadata 只有 status 与 elapsed_ms
  （从发出到读完答复正文），status ≥ 400 记 ERROR。没拿到答复的（连不上、超时、读正文时断了）留到工具调用收尾时以 ERROR、status=None 结束，一跳都不漏结束；SDK 不写值为 None
  的 metadata 键，所以 Langfuse 里这种跳没有 status，只有耗时。
- 没开追踪、或这次没开成 trace 的，两个头都不带、也不开跳，照旧由 runtime-api 自己生成请求编号；不在工具调用里的
  请求（认凭证、选契约版本）同样。
- input 是解析回来的参数；来源工具不分入口一律是 source_log_arguments 的投影（原文留在本机）。metadata 是运行日志
  那一行的其余字段加耗时，另有 principal_name（11/19 本人定，方案 A）：调用主体的显示名，Agent 主体照记（例如「某人的
  Claude Code」）；远程入口取认凭证那次 whoami 的，本机入口取启动自检那次的，不多发请求。只在 tool observation 上，不进
  tags，user 照旧是 <scope>/<主体>；拿不到名字的不带；运行日志那一行不加。用途约定：看是谁在用、排障时认人，不用来按人考核。
- output 是 {status, result}：result 是交给 Agent 的返回全文，读、写一样（取上下文的是交出的那部分 _shown，答复不是
  JSON 的是原文）。失败的是 {status, error}：HTTP 面或本层的错误码与 message，不记 detail。来源工具只记 HTTP 状态
  （错误码在 metadata 里）。
- 交给 SDK 之前抹掉凭证一类的值（redacted），再按 LIMIT_BYTES 截断（capped，input、output 各算一次；上限按 SDK
  发出的 JSON（汉字转义）算；取上下文的 output 按 CONTEXT_LIMIT_BYTES）；SDK 的 mask 再抹一遍。runtime-api 的追踪用的是同一份 redacted、capped。
- 两项规则分：tool_ok（失败为 0，comment 是错误码）、latency_ok（耗时在预算内，comment 是耗时与预算）。

不影响工具调用：结果先算好、运行日志先写，再交给这里；这里出什么错都只在 stderr 提示一次，不往外抛（SDK 与 OTel
自己的 logger 每批发送失败还会各打一行，只有地址与端口）。转发跳也一样；钩子里读答复正文时出的错是那个请求自己的，
原样抛给转发的那一处，和不追踪时同一个错。SDK 在后台线程批量发（trace 走 OTLP 到
/api/public/otel/v1/traces，分数到 /api/public/scores），发不出去只丢 trace。
用自己的 TracerProvider，不接管进程全局的那个：mcp 库自己开的 OTel span 不发出去；trace id 每次自己生成，
trace 不挂到 mcp 或客户端传来的父 span 下。它的 resource 里 service.name 是 world-mcp（11/19 定；以前没设，节点上是
unknown_service:python），部署里显式给了 OTEL_SERVICE_NAME 的照它的（tracer_provider）。
"""
from __future__ import annotations

from contextvars import ContextVar
from dataclasses import dataclass, field
from importlib import metadata as package_metadata
import json
import os
from pathlib import Path
import re
import sys
import time
from typing import Any, Callable, Iterable, Mapping
from uuid import uuid4

from .secret_patterns import REDACTED, redact
from .source_logging import SOURCE_TOOL_PREFIX, source_log_arguments

MODE = "WORLD_MCP_TRACING"
BASE_URL, PUBLIC_KEY, SECRET_KEY_FILE = "WORLD_LANGFUSE_BASE_URL", "WORLD_LANGFUSE_PUBLIC_KEY", "WORLD_LANGFUSE_SECRET_KEY_FILE"
ENVIRONMENT = "WORLD_LANGFUSE_ENVIRONMENT"
# 节点的 service.name：部署里显式给了这个（OTel 的标准变量）就照它的，否则用各进程的默认名（tracer_provider）。
SERVICE_NAME = "OTEL_SERVICE_NAME"
CONTEXT_TOOLS = frozenset({"world_get_context", "world_get_company_context"})
# 耗时预算（毫秒）：初值，运行日志以前没记耗时、没有数据可依；跑一周按 p95 再调。写入是 prepare + commit 两跳。
BUDGET_MS = {"context": 8000, "read": 3000, "write": 5000}
# 一个节点的 input、output 各自的上限（字节），超了截断（capped）。上限按 SDK 发出的 JSON（汉字转义）算：Langfuse 服务端
# 原样入库、不截，一批 512 条最坏也在客户端 64 MiB 整批丢弃线以下（11/18 核过）。world-mcp 与 runtime-api 都用这一个数。
LIMIT_BYTES = 64 * 1024
# 取上下文（CONTEXT_TOOLS 的 tool 节点、runtime-api 里 CONTEXT_ROUTES 的请求节点）的 output 另用这个上限，好看全交出的
# 上下文（11/19 本人定）：生产上对象上下文的答复有 110 KB 的，Markdown 上限 10 万字转义后约 600 KB。input 仍按 LIMIT_BYTES。
# 一批 512 条要有 30 条以上顶到这个数才碰 64 MiB 整批丢弃线；11/12–18 生产取上下文一天 4–14 次。
CONTEXT_LIMIT_BYTES = 2 * 1024 * 1024
# 本次工具调用的 Span：WorldTools.call_tool 开了 trace 才设，调用结束复位；转发请求时由 REQUEST_HOOKS 开一跳，
# 带成 X-Request-ID 与 traceparent。
SPAN: ContextVar["Span | None"] = ContextVar("world_mcp_span", default=None)
# 转发时放在 httpx 请求 extensions 里的键：ROUTE 是路由模板（Agent 面里 format 之前的路径），_HOP 是钩子开的那一跳。
ROUTE, _HOP = "world_mcp.route", "world_mcp.hop"
# 转发跳名字的前缀：后面是「方法 路由模板」，和 runtime-api 的请求节点区开。
HOP = "转发"
_SECRET_KEY = re.compile(r"(?i)token|secret|password|passwd|authorization|cookie|credential|api[_-]?key|private[_-]?key")
# 键名以 tokens 结尾、值是数的是 token 计数（取上下文预算里的 estimated_tokens），不是凭证，不抹（11/19）。
_TOKEN_COUNT = re.compile(r"(?i)tokens\Z")


def _counted(key: str, item: Any) -> bool:
    return bool(_TOKEN_COUNT.search(key)) and isinstance(item, (int, float)) and not isinstance(item, bool)


def redacted(value: Any) -> Any:
    """抹掉凭证一类的值：键名像凭证的整项换掉（token 计数除外，见 _counted）；字符串里像凭据的形状换掉（共用的
    world_mcp.secret_patterns：写入侧拒收的那套形状，加 Bearer 头、赋值形、像随机凭证的长串这些宽松规则）。"""
    if isinstance(value, dict):
        return {key: REDACTED if isinstance(key, str) and _SECRET_KEY.search(key) and not _counted(key, item)
                else redacted(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [redacted(item) for item in value]
    if isinstance(value, str):
        return redact(value)
    return value


def _sent(value: Any) -> int:
    # SDK（5.2.0）发出的样子：json.dumps(cls=EventSerializer)，ensure_ascii、默认分隔符，汉字是 \uXXXX（6 字节一个），
    # Langfuse 原样入库。结果全是 ASCII，长度就是字节数。
    return len(json.dumps(value, default=str))


def capped(value: Any, limit: int = LIMIT_BYTES) -> Any:
    """一个节点的 input 或 output 不超过 limit（默认 LIMIT_BYTES；按 SDK 发出的 JSON 量，汉字转义）：不超就原样交回；超了交回
    {truncated, bytes, head}，bytes 是截断前的字节数，head 是紧凑 JSON 开头那一段（按字符切，不切坏字符），整个结果
    照同样的量法也不超过上限。先 redacted 再 capped：截下来的那一段已经抹过凭证。"""
    size = _sent(value)
    if size <= limit:
        return value
    text = json.dumps(value, ensure_ascii=False, separators=(",", ":"), default=str)
    # 放得下的最长开头：每个字符转义后至少 1 字节，所以至多 limit 个；开头越长越大，二分找。
    low, high = 0, min(len(text), limit)
    while low < high:
        middle = (low + high + 1) // 2
        if _sent({"truncated": True, "bytes": size, "head": text[:middle]}) <= limit:
            low = middle
        else:
            high = middle - 1
    return {"truncated": True, "bytes": size, "head": text[:low]}


def query_of(pairs: Iterable[tuple[str, str]]) -> dict[str, Any]:
    """query 的键值对折成 {键: 值}，同一个键出现几次的是值的列表（没抹凭证，交给 redacted）。"""
    folded: dict[str, Any] = {}
    for key, value in pairs:
        if key not in folded:
            folded[key] = value
        elif isinstance(folded[key], list):
            folded[key].append(value)
        else:
            folded[key] = [folded[key], value]
    return folded


def _mask(*, data: Any, **_: Any) -> Any:
    return redacted(data)


async def _trace_headers(request: Any) -> None:
    span = SPAN.get()
    if span is not None:
        request.headers["X-Request-ID"] = span.trace_id
        request.headers["traceparent"] = f"00-{span.trace_id}-{span.hop(request)}-01"


async def _answered(response: Any) -> None:
    span, hop = SPAN.get(), response.request.extensions.get(_HOP)
    if span is not None and hop is not None:
        # 先读完正文，耗时才算到答复收全；读的时候出的错不接，原样抛给转发的那一处，这一跳留给工具调用收尾。
        await response.aread()
        span.answered(hop, response.status_code)


# 转发到 HTTP 面的 httpx.AsyncClient 都装这两个钩子（本机入口与远程入口）；认凭证、选面那几个请求不在工具调用里，
# 不带头、不开跳。
REQUEST_HOOKS = {"request": [_trace_headers], "response": [_answered]}


def kind(tool: str, reads: Mapping[str, Any]) -> str:
    """耗时预算按哪一类算：取上下文、其余的读、写入。"""
    return "context" if tool in CONTEXT_TOOLS else "read" if tool in reads else "write"


def _trigger(arguments: Any) -> str:
    """写入声明里的 trigger；声明可能还是 JSON 字符串（新版 Codex 的传法），这时解析一次，解析不了当没有。"""
    declaration = arguments.get("declaration") if isinstance(arguments, dict) else None
    if isinstance(declaration, str):
        try:
            declaration = json.loads(declaration)
        except ValueError:
            return ""
    trigger = declaration.get("trigger") if isinstance(declaration, dict) else None
    return trigger if isinstance(trigger, str) else ""


# 回执级投影留下的字段：键名是 id、状态、版本、类型、时刻一类的标量；*_ids、*_versions 底下整个留（只有标识与版本号）。
_RECEIPT_SCALAR = re.compile(r"(?:^|_)(id|status|state|version|type|epoch|at)$")
_RECEIPT_COLLECTION = re.compile(r"(?:^|_)(ids|versions)$")
_EMPTY = (None, {}, [])


def receipt(value: Any, keep: bool = False) -> Any:
    """答复的回执级投影：逐层只留标识、状态、版本、时刻，正文、摘录、说明、标题一律不留，留空的层去掉。runtime-api 来源
    与服务候选路由的答复只记这一份（来源原文留在本机）。"""
    if isinstance(value, dict):
        kept = {}
        for key, item in value.items():
            name = key if isinstance(key, str) else ""
            if isinstance(item, (dict, list)):
                inner = receipt(item, keep or bool(_RECEIPT_COLLECTION.search(name)))
            else:
                inner = item if keep or _RECEIPT_SCALAR.search(name) or _RECEIPT_COLLECTION.search(name) else None
            if inner not in _EMPTY:
                kept[key] = inner
        return kept
    if isinstance(value, list):
        inners = (receipt(item, keep) if isinstance(item, (dict, list)) else item if keep else None for item in value)
        return [inner for inner in inners if inner not in _EMPTY]
    return value if keep else None


def payload(tool: str, *, arguments: Any, line: Mapping[str, Any], status: int | None, failed: bool, body: Any,
            shown: Any, text: str | None) -> tuple[Any, dict[str, Any], dict[str, Any]]:
    """trace 的 input、output、metadata（抹过凭证，input、output 另按 LIMIT_BYTES 截断，取上下文的 output 按
    CONTEXT_LIMIT_BYTES）。arguments 是解析回来的参数，
    line 是运行日志的那一行，body 是解析回来的答复（不是 JSON 为 None），shown 是取上下文交出的那部分，text 是交给 Agent
    的原文。来源工具的参数不分入口一律先投影：本机入口上没有来源工具，调了也会带着原文来。"""
    source = tool.startswith(SOURCE_TOOL_PREFIX)
    output: dict[str, Any] = {"status": status}
    error = body.get("error") if isinstance(body, dict) else None
    if source:
        pass  # 来源正文与报错都不进（同运行日志）
    elif failed:
        if isinstance(error, dict):  # 错误码与 HTTP 面（或本层）的 message，不记 detail
            output["error"] = {key: error[key] for key in ("code", "message") if key in error}
    else:
        output["result"] = shown if shown is not None else body if body is not None else text
    given = source_log_arguments(tool, arguments) if source else arguments
    meta = {key: value for key, value in line.items() if key != "arguments"}
    limit = CONTEXT_LIMIT_BYTES if tool in CONTEXT_TOOLS else LIMIT_BYTES
    return capped(redacted(given)), capped(redacted(output), limit), redacted(meta)


@dataclass
class Hop:
    """一个转发的 HTTP 请求：tool observation 下的那一跳，与发出的时刻。"""
    observation: Any
    started: float


@dataclass
class Span:
    observation: Any
    trace_id: str
    started: float
    budget_ms: int
    warn: Callable[[BaseException], None]  # 追踪出错时提示（LangfuseTracer._warn，只提示一次）
    unanswered: list[Hop] = field(default_factory=list)  # 开了还没结束的跳
    principal_name: str | None = None  # 调用主体的显示名：收尾时并进 tool observation 的 metadata
    source: bool = False  # 来源工具：跳的 query 只记投影

    def hop(self, request: Any) -> str:
        """给这个请求在 tool observation 下开一跳「转发 方法 路由模板」，input 是实际的方法、路径与 query（没有 query 不带
        这个键，来源工具的只记投影）；交回 traceparent 的父节点 id（16 位十六进制 span id）：开成了是这一跳，开不成退回 tool observation。"""
        try:
            route = request.extensions.get(ROUTE) or request.url.path
            given: dict[str, Any] = {"method": request.method, "path": request.url.path}
            query = query_of(request.url.params.multi_items())
            if self.source:
                query = source_log_arguments(SOURCE_TOOL_PREFIX, query)
            if query:
                given["query"] = query
            hop = Hop(self.observation.start_observation(name=f"{HOP} {request.method} {route}", as_type="span",
                                                         input=capped(redacted(given))), time.perf_counter())
            request.extensions[_HOP] = hop
        except Exception as exc:  # noqa: BLE001 追踪的任何错都不能变成工具调用的错
            self.warn(exc)
            return self.observation.id
        self.unanswered.append(hop)
        return hop.observation.id

    def answered(self, hop: Hop, status: int | None) -> None:
        """结束一跳：output 是 {status}，metadata 记 status 与 elapsed_ms；没拿到答复（status 为 None）或 status ≥ 400 记 ERROR。"""
        try:
            self.unanswered.remove(hop)
            elapsed = round((time.perf_counter() - hop.started) * 1000)
            hop.observation.update(output={"status": status}, metadata={"status": status, "elapsed_ms": elapsed},
                                   level="ERROR" if status is None or status >= 400 else None)
            hop.observation.end()
        except Exception as exc:  # noqa: BLE001
            self.warn(exc)

    def close(self) -> None:
        """工具调用收尾：还没结束的跳（连不上、超时、读正文时断了）都以 ERROR、status=None 结束。"""
        for hop in list(self.unanswered):
            self.answered(hop, None)


class Tracer:
    """不追踪（默认）：每个方法什么都不做。"""

    def start(self, tool: str, arguments: Any, *, kind: str, session: str, principal: str | None,
              client: Mapping[str, str] | None, contract_version: str, channel: str,
              principal_name: str | None = None) -> Span | None:
        return None

    def end(self, span: Span | None, tool: str, *, arguments: Any, line: Mapping[str, Any], status: int | None,
            failed: bool, body: Any = None, shown: Any = None, text: str | None = None,
            error_code: str | None = None) -> None:
        return None

    def shutdown(self) -> None:
        return None


class LangfuseTracer(Tracer):
    def __init__(self, client: Any, propagate: Callable[..., Any]) -> None:
        self.client, self.propagate = client, propagate
        self.warned = False

    def _warn(self, exc: BaseException) -> None:
        if not self.warned:  # 只提示一次：Langfuse 一直不可用时不刷屏
            self.warned = True
            print(f"world-mcp: tracing skipped ({exc.__class__.__name__}); tool calls are unaffected.", file=sys.stderr)

    def start(self, tool: str, arguments: Any, *, kind: str, session: str, principal: str | None,
              client: Mapping[str, str] | None, contract_version: str, channel: str,
              principal_name: str | None = None) -> Span | None:
        try:
            tags = ["path:plugin", contract_version, f"channel:{channel}"]
            if client and isinstance(client.get("name"), str):
                tags.append(f"client:{client['name'][:80]}")
            if "world-daily" in _trigger(arguments):
                tags.append("agent:world-daily")
            trace_id = uuid4().hex
            with self.propagate(user_id=principal, session_id=session, tags=tags, trace_name=tool):
                observation = self.client.start_observation(trace_context={"trace_id": trace_id}, name=tool,
                                                            as_type="tool")
            named = principal_name if isinstance(principal_name, str) and principal_name else None
            return Span(observation, trace_id, time.perf_counter(), BUDGET_MS[kind], self._warn, principal_name=named,
                        source=tool.startswith(SOURCE_TOOL_PREFIX))
        except Exception as exc:  # noqa: BLE001 追踪的任何错都不能变成工具调用的错
            self._warn(exc)
            return None

    def end(self, span: Span | None, tool: str, *, arguments: Any, line: Mapping[str, Any], status: int | None,
            failed: bool, body: Any = None, shown: Any = None, text: str | None = None,
            error_code: str | None = None) -> None:
        if span is None:
            return
        span.close()  # 跳先结束，tool observation 后结束
        try:
            elapsed = round((time.perf_counter() - span.started) * 1000)
            given, output, meta = payload(tool, arguments=arguments, line=line, status=status, failed=failed,
                                          body=body, shown=shown, text=text)
            named = {"principal_name": span.principal_name} if span.principal_name else {}
            span.observation.update(input=given, output=output, metadata={**meta, "elapsed_ms": elapsed, **named},
                                    level="ERROR" if failed else None, status_message=error_code)
            span.observation.end()
            scored = {"trace_id": span.trace_id, "observation_id": span.observation.id, "data_type": "BOOLEAN"}
            self.client.create_score(name="tool_ok", value=0 if failed else 1, comment=error_code, **scored)
            self.client.create_score(name="latency_ok", value=1 if elapsed <= span.budget_ms else 0,
                                     comment=f"{elapsed} ms / budget {span.budget_ms} ms", **scored)
        except Exception as exc:  # noqa: BLE001
            self._warn(exc)

    def shutdown(self) -> None:
        try:
            # 发完缓冲里的：先刷 span（上限 30 秒），再等分数队列（每批最多 3 次、每次 5 秒超时，另加退避）。
            # 连接被拒时几秒就完；Langfuse 挂住（18:21 实测 17 秒）或丢包时可能超过 docker stop 的 10 秒，被强杀的只丢 trace。
            self.client.shutdown()
        except Exception as exc:  # noqa: BLE001
            self._warn(exc)


def _off(reason: str) -> Tracer:
    print(f"world-mcp: tracing is off: {reason}.", file=sys.stderr)
    return Tracer()


def _release() -> str | None:
    try:
        return package_metadata.version("world-ontology")
    except package_metadata.PackageNotFoundError:
        return None


def tracer_provider(environ: Mapping[str, str], default: str) -> Any:
    """本进程自己的 TracerProvider（不接管进程全局的那个）：resource 的 service.name 取 environ 里的 OTEL_SERVICE_NAME，
    空着用 default（world-mcp、runtime-api 各给自己的，11/19 定；不给时 OTel 记成 unknown_service:python）。
    runtime-api 的追踪也用它。"""
    from opentelemetry.sdk.resources import Resource
    from opentelemetry.sdk.trace import TracerProvider

    name = environ.get(SERVICE_NAME, "").strip() or default
    return TracerProvider(resource=Resource.create({"service.name": name}))


def from_env(environ: Mapping[str, str] = os.environ) -> Tracer:
    """按环境变量建追踪；不开或开不了都交回不追踪的 Tracer，不让服务起不来。"""
    mode = environ.get(MODE, "").strip()
    if not mode:
        return Tracer()
    if mode != "langfuse":
        return _off(f"{MODE} must be langfuse or empty, not {mode[:40]!r}")
    base_url = environ.get(BASE_URL, "").strip().rstrip("/")
    public_key = environ.get(PUBLIC_KEY, "").strip()
    secret_file = environ.get(SECRET_KEY_FILE, "").strip()
    missing = [name for name, value in ((BASE_URL, base_url), (PUBLIC_KEY, public_key), (SECRET_KEY_FILE, secret_file))
               if not value]
    if missing:
        return _off(f"{', '.join(missing)} not set")
    try:
        secret_key = Path(secret_file).read_text(encoding="utf-8").strip()
    except (OSError, UnicodeDecodeError) as exc:
        return _off(f"cannot read {SECRET_KEY_FILE} ({exc.__class__.__name__})")
    if not secret_key:
        return _off(f"{SECRET_KEY_FILE} is empty")
    try:
        from langfuse import Langfuse, propagate_attributes
    except ImportError:
        return _off("the tracing extra (langfuse) is not installed")
    try:
        client = Langfuse(public_key=public_key, secret_key=secret_key, base_url=base_url, timeout=5,
                          environment=environ.get(ENVIRONMENT, "").strip() or None, release=_release(),
                          tracer_provider=tracer_provider(environ, "world-mcp"), mask=_mask)
    except Exception as exc:  # noqa: BLE001
        return _off(f"the Langfuse client did not start ({exc.__class__.__name__})")
    print(f"world-mcp: tracing tool calls to Langfuse at {base_url}.", file=sys.stderr)
    return LangfuseTracer(client, propagate_attributes)
