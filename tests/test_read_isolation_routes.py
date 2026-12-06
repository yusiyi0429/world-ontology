"""读隔离防漏改的两道测试（ADR-0029 代价一节，设计稿 A5）。不连数据库。

- 路由归类：按 OpenAPI 列出全部读操作（GET，加只读凭证也放行的读式 POST），每一个要么经读策略（world_read_policy.WIRED，
  也就是泄漏矩阵 tests/test_read_isolation_db.py 的 ``COVERED``），要么写明还没接（world_read_policy.UNWIRED：不为空时
  install-read-policy 拒绝 enforce）、还是不变以及为什么；MCP 的每个读工具都要落在归过类的路由上。新加一个读接口而不归类，
  这里就失败。
- 静态检查：读模块里直接查 gov_objects、gov_object_revisions、gov_world_events 的语句按函数计数，要与 ``QUERIES`` 的
  清单对上，每处写明原因。新加一处读查询，要么经 world_read_policy 判级或整形，要么在清单里写明为什么不用。
"""
from __future__ import annotations

import ast
from pathlib import Path
import re

from memory_service_runtime.governed.world_read_policy import UNWIRED, WIRED
from tests.test_read_isolation_db import COVERED
from tests.test_read_only_credential import ALLOWED

GOVERNED = Path(__file__).resolve().parents[1] / "src" / "memory_service_runtime" / "governed"

# 还没接读策略的读面（2b 之后为空）：留在这里的读面让 install-read-policy 拒绝 enforce。
LATER = UNWIRED
_LEGACY = "legacy 与 Contract-A：db.object_row 按域的激活策略判读，越界 404（A5：不变）"
_SOURCES = "来源选择、导入、运行与提醒：按凭证摘要做属主 RLS（迁移 0045、0047 起），只是本人的（A5：不变）"
_WORK = "工作项：按凭证摘要做属主 RLS（迁移 0045、0046），只是本人的（A5：不变）"
_CLARK = "Clark GraphKnowledge 只读 façade：走 ADAPTER_AUTH，不读 world 治理表（A7）"
_ALIASES = ("对象别名与按名字找候选（#23，ADR-0034）：经 Reading.require_full 与 objects_condition 判，别名只给 full 的；"
            "不收代读头，不在泄漏矩阵，formal 与看不见的读者由 test_world_object_aliases_db 测")
UNCHANGED = {
    ("GET", "/v1/world/roster"): "名册：身份投影，不含业务内容（A5：不变）",
    ("GET", "/v1/whoami"): "调用者本人的身份与指派，不含业务内容",
    ("GET", "/v1/world/client"): "客户端版本与 wheel 摘要，不含业务内容",
    ("GET", "/v1/world/client/wheel"): "客户端安装包，不含业务内容",
    ("GET", "/v1/health"): "进程健康", ("GET", "/healthz"): "进程健康",
    ("GET", "/v1/objects/{object_id}"): _LEGACY, ("GET", "/v1/objects"): _LEGACY,
    ("GET", "/v1/objects/{object_id}/revisions"): _LEGACY, ("GET", "/v1/objects/{object_id}/revisions/{revision_id}"): _LEGACY,
    ("GET", "/v1/objects/{object_id}/relations"): _LEGACY, ("GET", "/v1/objects/{object_id}/responsibility"): _LEGACY,
    ("GET", "/v1/objects/{object_id}/action-receipts"): _LEGACY + "；列出的只有回执的 id、动作与时刻",
    ("GET", "/v1/domains"): _LEGACY, ("GET", "/v1/object-types"): "登记的对象类型，不含业务内容",
    ("POST", "/v1/context-packs"): _LEGACY, ("GET", "/v1/context-packs/{snapshot_id}"): _LEGACY,
    ("GET", "/v1/evidence-assets/{object_id}/revisions/{revision_id}"): _LEGACY,
    ("POST", "/v1/context-graph/narrative"): "叙述兼容：WORLD_NARRATIVE_ENABLED 默认关，走自己的身份（A7）",
    ("GET", "/api/v1/context/dynamic"): _CLARK, ("GET", "/api/v1/context/static"): _CLARK,
    ("GET", "/api/v1/entities"): _CLARK, ("GET", "/api/v1/entities/{code}"): _CLARK,
    ("GET", "/v1/world-app/personal-actions"): "本人动作目录：只有登记里的动作名与要求",
    ("GET", "/v1/world-app/service-candidates"): "服务来源的待决候选：只列调用者本人负责的工作上的，他在那个域里持角色",
    ("GET", "/v1/world-app/work-items"): _WORK, ("GET", "/v1/world-app/work-items/{item_id}"): _WORK,
    ("GET", "/v1/world-app/work-items/{item_id}/result"): _WORK,
    ("GET", "/v1/world-app/objects/{object_id}/aliases"): _ALIASES,
    ("GET", "/v1/world-app/sources/{selection_id}/candidates"): _ALIASES,
    ("GET", "/v1/world-service/sources/candidates"): _ALIASES,
    **{("GET", path): _SOURCES for path in (
        "/v1/world-app/sources", "/v1/world-app/sources/imports", "/v1/world-app/sources/imports/{import_id}/impact",
        "/v1/world-app/sources/imports/{import_id}/result", "/v1/world-app/sources/{selection_id}",
        "/v1/world-app/sources/{selection_id}/runs", "/v1/world-app/sources/{selection_id}/targets",
        "/v1/world-app/source-observations", "/v1/world-app/source-observations/imports",
        "/v1/world-app/source-notifications/bindings/challenges/{challenge_id}",
        "/v1/world-app/source-notifications/connection", "/v1/world-app/source-notifications/oauth/callback",
        "/v1/world-app/source-notifications/selections/{selection_id}", "/v1/world-app/source-notifications/watches",
        "/v1/world-service/sources/connection", "/v1/world-service/sources/imports/{import_id}/result")},
}


def _read_operations() -> set[tuple[str, str]]:
    from memory_service_app.main import app
    paths = app.openapi()["paths"]
    found = {("GET", path) for path, operations in paths.items() if "get" in operations}
    return found | {("POST", path) for path in ALLOWED}


def mcp_reads() -> dict[str, tuple[str, str, tuple[str, ...]]]:
    """MCP 各个面的读工具 → (方法, 路径模板, 查询参数)：0.1、0.2、0.3 的 Agent 面，加应用入口（它带上各 world-app 面）。"""
    from world_mcp import application, server, tools_v02, tools_v03
    return {**server.FACE.reads, **tools_v02.FACE.reads, **application.face(tools_v03.FACE).reads}


def test_every_read_operation_is_in_the_leak_matrix_or_listed_with_a_reason():
    assert set(COVERED) == WIRED, "a read surface wired through the read policy is in the leak matrix, and only those"
    reads = _read_operations()
    classified = [set(COVERED), set(LATER), set(UNCHANGED)]
    assert sum(len(part) for part in classified) == len(set().union(*classified)), "a route is classified twice"
    assert reads - set().union(*classified) == set(), "classify each new read route: leak matrix, 2b, or unchanged"
    assert set().union(*classified) - reads == set(), "a classified route no longer exists"
    assert all(reason.strip() for reason in [*LATER.values(), *UNCHANGED.values()])


# MCP 当读工具用、其实是写入口的 prepare（只读凭证在那里被拒，见 tests/test_read_only_credential.py 的 REFUSED）：先按写权判。
WRITE_PREPARES = {("POST", "/v1/actions/prepare"): "记录准备（world_prepare_record）：走动作的 prepare，先判写权，只校验",
                  ("POST", "/v1/world-app/personal-actions/prepare"): "本人动作的准备：先 service.prepare_action 判写权"}


def test_every_mcp_read_tool_forwards_to_a_classified_route():
    from tests.test_read_only_credential import REFUSED
    assert {path for _, path in WRITE_PREPARES} <= REFUSED
    classified = set(COVERED) | set(LATER) | set(UNCHANGED) | set(WRITE_PREPARES)
    stray = {name: (method, template) for name, (method, template, _) in mcp_reads().items()
             if (method, template) not in classified}
    assert stray == {}


# ------------------------------------------------------------------ 静态检查
# 读模块：服务直接读面的，与取上下文、公司取材。冻结的 0.1、0.2 读侧不在其中：那里的对象在路由分派时只认 full。
READ_MODULES = ("world_read_policy", "world_v03_readers", "world_v03_list", "world_event_search", "world_v03_gates",
                "world_v03_strategy", "world_v03_context", "world_company_context", "world_object_aliases")
TABLES = re.compile(r"\b(?:FROM|JOIN)\s+(?:gov_objects|gov_object_revisions|gov_world_events)\b")
POLICY = "判级本身：读策略、授权、参与与对象、事件的级别（world_read_policy）"
SAME = "只取读面已判过级的对象本身，或与它同域的快照、以它为主体的事件（契约第 7 节）"
CROSS = "跨对象：结果经 world_read_policy 按对端的级别整形（关系、referenced_by、投影项、子对象、cited_by）"
WRITE = "写路径与重放复核用，不出读投影；读回执另由 Reading.require_receipt 判"
GATES = ("等我记的门：清单算完后由 Reading.pending_gates 去掉调用者不能 full 读的对象，门在等的上游（简头只有 id、标题与"
         "生命周期）调用者列不出来的也去掉")
CONTEXT = ("取上下文：出发对象由 Reading.require_full 判过；各层、多取的一跳与形成时带入（公司复盘、长期目标、问题）由 "
           "world_v03_context._shaped 按各自的级别整形；正式内容指针那一修订按 formal 级读")
# (模块, 函数或模块级常量) -> (出现次数, 为什么可以)
QUERIES = {
    ("world_read_policy", "load"): (1, POLICY),
    ("world_read_policy", "participation"): (4, POLICY),
    ("world_read_policy", "Reading._heads"): (1, POLICY),
    ("world_read_policy", "Reading.formal_version"): (1, "formal 级读哪一修订：正式内容指针（没有时最新）的修订序号"),
    ("world_read_policy", "Reading._formal_heads"): (2, "低于 full 的表头取正式内容指针那一修订：修订序号、id 与标题"),
    ("world_read_policy", "Reading.referable"): (2, "写路径引用的快照能不能引：只取它主体的 id 与问题块的组件 id，再判主体"),
    ("world_read_policy", "Reading.visible_events"): (1, POLICY),
    ("world_read_policy", "Reading.events_condition"): (1, POLICY),
    ("world_v03_readers", "head_and_binding"): (1, "对象行本身：读面拿它判级（Reading.target），写路径拿它取目标"),
    ("world_v03_readers", "projections"): (2, CROSS),
    ("world_v03_readers", "lifecycle_events"): (2, SAME),
    ("world_v03_readers", "round_view"): (1, SAME),
    ("world_v03_readers", "_gate_events"): (1, SAME),
    ("world_v03_readers", "_revision"): (1, SAME),
    ("world_v03_readers", "pending_task_change"): (1, SAME),
    ("world_v03_readers", "mission_baseline"): (3, SAME),
    ("world_v03_readers", "read_object"): (2, SAME),
    ("world_v03_readers", "supersedes"): (1, SAME),
    ("world_v03_readers", "referenced_by"): (2, CROSS),
    ("world_v03_readers", "children"): (2, CROSS),
    ("world_v03_readers", "issue_events"): (1, SAME),
    ("world_v03_readers", "open_issues"): (2, SAME),
    ("world_v03_readers", "delegations_in_force"): (2, "委托：身份投影，覆盖对象所在域的当前有效委托；formal 级不给"),
    ("world_v03_readers", "latest_snapshot"): (2, SAME),
    ("world_v03_readers", "_IN_FORCE_REVIEW"): (1, SAME),
    ("world_v03_readers", "review_confirmed"): (1, SAME),
    ("world_v03_readers", "confirmed_review"): (2, SAME),
    ("world_v03_readers", "confirmed_company_review"): (1, "公司复盘：写路径（周期目标的形成锚定）、R3 与门的等待对象用"),
    ("world_v03_readers", "event_rows"): (3, "事件行：取事件按已判 full 的对象取，事件检索另加 Reading.events_condition；"
                                             "迟记的子查询只给真假"),
    ("world_v03_readers", "event_views"): (2, CROSS),
    ("world_v03_readers", "authorize_receipt"): (2, WRITE),
    ("world_v03_readers", "refuse_replay_if_revoked_after_upgrade"): (1, WRITE),
    ("world_v03_list", "_LATEST_PAYLOAD"): (2, "周期口径：从列出的行往上取周期，只用来筛选，不出内容"),
    ("world_v03_list", "_HEAD"): (2, "列对象与公司取材的表头：调用方 enforce 时加 Reading.objects_condition，shadow 时 "
                                    "Reading.listed 逐行记下"),
    ("world_v03_list", "ranked_objects"): (2, "公司取材打分读哪一修订：full 的读最新修订，只到 formal 的读正式内容指针那一"
                                             "修订、只按正式块或标题打分（Reading.objects_condition 的 full_only）"),
    ("world_event_search", "find_events"): (1, "cites 的存在性：不存在 404，存在的再由 Reading.require_event 判可见"),
    ("world_v03_gates", "_require_v03"): (1, "只看绑定的契约版本，不出内容"),
    ("world_v03_gates", "_objects"): (2, GATES),
    ("world_v03_gates", "_waiting_on"): (1, GATES),
    ("world_v03_gates", "_brief"): (2, GATES),
    ("world_v03_gates", "_created"): (1, GATES),
    ("world_v03_gates", "_event_time"): (1, GATES),
    ("world_v03_strategy", "events"): (1, SAME),
    ("world_v03_strategy", "round_view"): (2, SAME),
    ("world_v03_context", "_latest"): (1, CONTEXT),
    ("world_v03_context", "_carried_in"): (1, CONTEXT),
    ("world_v03_context", "_carried_issue"): (6, CONTEXT),
    ("world_object_aliases", "_POOL"): (2, "按名字找候选的池：调用方加 Reading.objects_condition，别名只连 full_only 的行，"
                                         "表头经 Reading.listed（formal 的换成正式内容指针那一修订）"),
    ("world_company_context", "_events"): (1, "公司取材：只取 full 的对象的事件（formal 级扣下），cited_by 经 "
                                              "Reading.event_views；对象经列对象与取对象的判级"),
}


def _units(tree: ast.Module):
    """模块顶层的函数、类的方法与模块级常量，各带名字。"""
    for node in tree.body:
        if isinstance(node, ast.FunctionDef):
            yield node.name, node
        elif isinstance(node, ast.ClassDef):
            yield from ((f"{node.name}.{item.name}", item) for item in node.body if isinstance(item, ast.FunctionDef))
        elif isinstance(node, (ast.Assign, ast.AnnAssign)):
            target = node.targets[0] if isinstance(node, ast.Assign) else node.target
            yield getattr(target, "id", ast.unparse(target)), node


def test_direct_queries_in_read_modules_are_on_the_allowlist_with_a_reason():
    found = {}
    for module in READ_MODULES:
        for name, unit in _units(ast.parse((GOVERNED / f"{module}.py").read_text(encoding="utf-8"))):
            count = sum(len(TABLES.findall(node.value)) for node in ast.walk(unit)
                        if isinstance(node, ast.Constant) and isinstance(node.value, str))
            if count:
                found[(module, name)] = count
    assert found == {key: count for key, (count, _) in QUERIES.items()}, (
        "a read module queries gov_objects / gov_object_revisions / gov_world_events in a new place: judge it through "
        "world_read_policy, or list it in QUERIES with the reason it needs no judging")
    assert all(reason.strip() for _, reason in QUERIES.values())
