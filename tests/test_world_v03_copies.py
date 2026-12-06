"""0.3 的模块照 0.2 复制再改（ADR-0011 决定 1）：核对每个复制来的模块和 0.2 原模块只在列明的地方不同（不连数据库）。

比法：两边各自按顶层定义拆开（类的方法逐个算，导入合成一项），去掉文档字符串，把 0.2 的名字换成 0.3 的（模块名、
``WorldV02*`` 类名、``world/0.2`` 与 ``world 0.2`` 的文字）之后逐项比源码。下面每张表列出新增、删掉与改了的定义，
每一项都对应契约 0.3 的一处改动（注释里写明）；改了没列、列了没改都会失败。表里没有的定义与 0.2 逐字相同，行为
随冻结的 0.2 一起由 0.2 的测试钉住。
"""
from __future__ import annotations

import ast
from pathlib import Path

import pytest

GOVERNED = Path(__file__).resolve().parents[1] / "src" / "memory_service_runtime" / "governed"
RENAMES = (("world_v02", "world_v03"), ("WorldV02", "WorldV03"), ("V02Stored", "V03Stored"), ("V02Input", "V03Input"),
           ("world/0.2", "world/0.3"), ("world 0.2", "world 0.3"))
IMPORTS = "(imports)"

# 复制来的模块 -> (0.2 原模块, 新增, 删掉, 改了)
COPIES = {
    "world_v03_lifecycle": ("world_v02_lifecycle", {  # #166：多守卫、合成记录者、按版本分段推导（契约 0.3 第 1.2–1.5 节）
        "(V02, V03)", "STATE_MAP", "EraOrder", "split_eras", "_pending_candidate", "seed", "_replay", "_upgraded_from",
    }, set(), {IMPORTS, "_Replay.__init__", "_Replay.choose", "derive", "admit"}),
    "world_v03_registry": ("world_v02_registry", set(), set(), {"REGISTRY_FILE"}),  # #168：随包的 0.3 登记
    "world_v03_list": ("world_v02_list", {  # #168：按每个对象绑定的版本推导与取类型名（契约 0.3 第 1.5 节）
        "_LIFECYCLE", "_REGISTRY", "applies",
        "_HEAD", "ranked_objects",  # #21：公司取材与列对象共用表头，在 SQL 里先打分再取页
    }, {"QUERY", "filters", "lifecycles"},  # 筛选的白名单与校验由路由按 0.2 的模块做，不复制
        {IMPORTS, "_domain", "list_objects", "header"}),
    "world_v03_models": ("world_v02_models", {
        "touches_dri_maintained",  # DRI 维护块自成一类（#170，第 3.2、12 节，决 0.3-3）
        "_candidate_blocks",  # 候选能带的块按登记 rounds.candidate_block_classes（#170，第 12 节，补 33）
        "WorldV03CitingLifecycleParams", "WorldV03CitingLifecycleParams.carries_its_citations", "CITING_ACTIONS",
        "WorldV03ConfirmTaskPlanParams",  # 确认完成、重开必带内容；确认 Task 计划（第 9.1 节）
        "_calendar_date", "Date", "_distinct_ids",  # 结构化字段的日期与组件 id（#172，第 4 节）
        "_OnBehalfWithoutDeclaration", "_OnBehalfWithoutDeclaration.on_behalf_carries_no_declaration",  # 代记（#173）
        "CheckpointExplanation", "WorldV03ConfirmCheckpointChangeParams",  # 确认治理点变更带四项说明（#171，第 9.1 节）
        "WorldV03ConfirmTaskChangeParams",  # 确认 Task 改动（#171，第 9.1 节）
    }, set(), {
        "WorldV03CreateObjectParams", "WorldV03ReviseObjectParams",  # 建对象与修订可以代记（#173，第 14 节）
        "DELEGATION_FAMILIES",  # 委托族加建对象、修订（#173，第 14 节）
        IMPORTS, "_value_type",  # 属性的三种新取值（#172，第 4 节）
        "check_candidate", "written_back",  # Mission 的候选可带 DRI 维护块与 Task 全景，带了的块整块写回（#170，第 12 节）
        "LIFECYCLE_ACTIONS", "GATE_ACTIONS", "ACTION_PARAMS", "ACTION_TARGETS",  # 0.3 的动作表（第 9.1 节）
    }),
    "world_v03_strategy": ("world_v02_strategy", set(), set(), {
        IMPORTS, "events",  # Strategy 的历史两段都读（第 1.4 节：进行中的一轮原样延续）
    }),
    "world_v03_readers": ("world_v02_readers", {
        "ERAS", "EVENT_KIND_REGISTRIES",
        "_gate_events", "task_plan_confirmed", "pending_task_change",  # 守卫要的两项事实（第 10.5、12 节）
        "mission_baseline",  # Mission 的基线与差异（#170，第 15.1 节，决 0.3-6）
        "_revision", "unconfirmed_checkpoint_changes",  # 修订守卫 checkpoint_change_confirmed（#171，第 10.5、12 节）
        "component_changes", "plan_confirmation",  # Task 的计划确认与相对确认版的变化（#171，第 15.1 节，决 0.3-6）
        "context",  # 取上下文的入口，组装在 world_v03_context
        "refuse_replay_if_revoked_after_upgrade",  # 升级前代记的 0.2 回执：0.3 撤了委托就不再重放（#174，ADR-0011 决定 4）
        # 不是契约改动：取事件拆成两段，事件检索（#201，锁版契约之外）共用同一份投影，取事件的行为不变（ADR-0012）
        "event_rows", "event_views",
        # 读侧另给的可读正文，不改记录：来源写入的事件正文是 JSON，结论在最后、常被读的一方截掉（需求 A15）
        "SOURCE_EVIDENCE_LABELS", "readable_text",
        "CITING_TEXT_LIMIT",  # 不是契约改动：读回事件另带引用它的事件，正文首行的长度上限（需求 A15，迁移 0064）
    }, set(), {
        "events",  # 改由 event_rows、event_views 组成（#201，ADR-0012）
        IMPORTS, "readable",  # 读的是 0.3 对象（解释标签 world_v0_3）
        "lifecycle_events", "lifecycle", "object_view",  # 分段推导，读投影带 upgraded_from（第 1.2、1.3 节）；另带基线
        "read_object",  # 取对象时 Mission 另给 business.baseline（#170，第 15.1 节）
        "lifecycle_events", "lifecycle", "object_view",  # 分段推导，读投影带 upgraded_from（第 1.2、1.3 节）
        "read_object",  # Task 另给 plan_confirmation、pending_change（#171，第 15.1 节，决 0.3-6）
        "issue_events", "open_issues", "delegations_in_force", "_IN_FORCE_REVIEW", "review_confirmed",
        "confirmed_review", "event_view",  # 两段都读；事件种类按行的版本查登记（ADR-0011「后果」）
    }),
    "world_v03_context": ("world_v02_context", {
        # 不是契约改动：缺陷修复，事件被裁掉时覆盖与指引原来写「窗口内没有取到事件」（A12 缺口 2）
        "_CUT_REASONS", "cut_events", "_cut_text",  # 取上下文裁掉事件时写明条数与原因（A12 缺口 2）
        # 锁版后改第 15.3 节已定义的每对象事件上限，契约正文不动、不重钉（ADR-0027）
        "_refreshes", "stale_refreshes",  # 状态刷新事件每个对象只留最新一条
        # 不是契约改动：装了读策略的 scope 按调用者的级别整形（ADR-0029，设计稿 A6），没装的照旧
        "Access", "_shaped", "_formal_blocks", "_formal_layer", "_shaped_refs", "_shaped_hop", "_shaped_carried",
        "_held", "_relations",
    }, set(), {
        # 读策略：formal 级读正式内容指针那一修订，跨链对端带 R4c 的标题，公司复盘因权限未取到写明（ADR-0029）
        "_latest", "_layer", "_codes", "_review_text",
        "uncapped_events",  # 上限另不计当前对象的门事件与最新的状态刷新事件（ADR-0027）
        IMPORTS, "_object", "_now_text",  # 表头的生命周期带 upgraded_from，「现在怎样」写出升级前的状态
        "_pending_issues", "_carried_issue",  # 问题按两段推导；处置与之后的门事件可能分在升级前后
        "_items",  # 事件种类的中文名两版登记合起来查
        "_attribute_text",  # 结构化字段的组件 id 与真假值（#172）
        "trim", "cover", "guide", "build",  # 事件被裁掉时覆盖的缺口与指引写明条数、原因与取全的办法（A12 缺口 2）
    }),
    "world_v03": ("world_v02", {
        "claims", "execution",  # 执行分派先认 0.3（#168 起的入口）
        "WorldExecution.task_panorama", "WorldExecution.citations",  # 新守卫（第 10.4–10.6 节）
        "WorldExecution.check_component_ids",  # 指向组件 id 的属性按登记的 target 核对（#172，第 4 节）
        "WorldExecution.checkpoint",  # 确认治理点变更的治理点与守卫 checkpoint_authority（#171，第 9.2、10.5 节）
        "WorldExecution.judged_above",  # 判断人在 Task 之上的治理点由 Mission DRI 记（#171，第 10.5 节）
        "WorldExecution.check_revision_guards",  # 修订守卫（#171，第 10.5、12 节）
        # 不是契约改动：装了 enforce 读策略的 scope 上，看不见的引用按不存在拒（ADR-0029）
        "WorldExecution.reads", "WorldExecution.referenced_head",
        # 不是契约改动：对象别名的改动权借修订的判权（#23，ADR-0034），目标那几步拆成 open_target 两处共用
        "check_activity_reviser", "WorldExecution.open_target",
    }, set(), {
        "WorldExecution.check_components",  # 结构化字段：组件 id 与要求证据的组件（#172，第 4 节）
        "WorldExecution.authorize_on_behalf",  # 代记建对象：目标所在域是新对象要放的域（#173，第 14 节）
        "WorldExecution.authorize_target",  # 修订先过修订守卫（#171，第 12 节）
        IMPORTS,
        "WorldExecution.authorize_responsibility", "WorldExecution.authorize_gate", "WorldExecution.authorize_issue",
        "WorldExecution.authorize_review",  # 新事件带 0.3 版本交给 0.3 引擎，0.2 行由冻结引擎分段推导（第 1.2 节）
        # 门另算治理点变更确认的 checkpoint_authority（#171，第 9.2 节）
        "WorldExecution.guard_facts",  # 守卫事实：Task 计划确认过、Task 改动都已确认或有待确认的、带 Task 全景、引用证据或问题
        "WorldExecution.recorders",  # 合成记录者类别 self_or_parent（第 1.5、9.2 节）
        "WorldExecution.reviser", "WorldExecution.check_revisable",  # DRI 维护块成立后只由 Mission DRI 直接修订（#170，第 12 节）
        "WorldExecution.authorize_record_event", "WorldExecution.check_revocation",
        "WorldExecution.pin",  # 更正、撤销委托、事件引用都认升级前的 0.2 事件（第 1.4 节）
        # 不是契约改动：按 id 找到的引用对象记下来，看不见的按不存在答（ADR-0029）
        "WorldExecution.authorize", "WorldExecution.authorize_refresh_state",
        "WorldExecution.check_versions", "WorldExecution.check_external_refs",  # 期望版本、外部引用冲突同上
    }),
}


def _strip(body: list[ast.stmt]) -> list[ast.stmt]:
    if body and isinstance(body[0], ast.Expr) and isinstance(body[0].value, ast.Constant) \
            and isinstance(body[0].value.value, str):
        return body[1:]
    return body


def definitions(module: str) -> dict[str, str]:
    return definitions_of((GOVERNED / f"{module}.py").read_text(encoding="utf-8"), module)


def definitions_of(text: str, module: str = "<source>") -> dict[str, str]:
    """顶层定义 -> 去掉文档字符串后的源码；类的方法逐个算（类名.方法名），类本身只剩基类、装饰器与字段。"""
    tree = ast.parse(text)
    found: dict[str, str] = {}
    imports = []
    for node in _strip(tree.body):
        if isinstance(node, (ast.Import, ast.ImportFrom)):
            imports.append(ast.unparse(node))
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            node.body = _strip(node.body) or [ast.Pass()]
            found[node.name] = ast.unparse(node)
        elif isinstance(node, ast.ClassDef):
            methods = [item for item in node.body if isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef))]
            for method in methods:
                method.body = _strip(method.body) or [ast.Pass()]
                found[f"{node.name}.{method.name}"] = ast.unparse(method)
            node.body = [item for item in _strip(node.body) if item not in methods] or [ast.Pass()]
            found[node.name] = ast.unparse(node)
        elif isinstance(node, (ast.Assign, ast.AnnAssign)):
            targets = node.targets if isinstance(node, ast.Assign) else [node.target]
            found[", ".join(ast.unparse(target) for target in targets)] = ast.unparse(node)
        else:
            raise AssertionError(f"{module}: a top-level statement this test does not compare: {ast.unparse(node)}")
    found[IMPORTS] = "\n".join(imports)
    return found


def _renamed(text: str) -> str:
    for old, new in RENAMES:
        text = text.replace(old, new)
    return text


@pytest.mark.parametrize("copy", list(COPIES))
def test_a_copied_module_differs_from_0_2_only_where_listed(copy):
    source, added, removed, changed = COPIES[copy]
    before = {_renamed(key): _renamed(text) for key, text in definitions(source).items()}
    after = definitions(copy)
    assert set(after) - set(before) == added
    assert set(before) - set(after) == removed
    assert {key for key in set(after) & set(before) if after[key] != before[key]} == changed


def test_the_comparison_sees_a_change_inside_a_method_but_not_in_docstrings_or_comments():
    base = 'class C:\n    """doc"""\n    def m(self):\n        """doc"""\n        return "a"  # note\n'
    same = 'class C:\n    """other"""\n    def m(self):\n        """other"""\n        return "a"  # other\n'
    changed = 'class C:\n    """doc"""\n    def m(self):\n        """doc"""\n        return "b"\n'
    assert definitions_of(base) == definitions_of(same)
    assert {key for key, text in definitions_of(changed).items() if definitions_of(base)[key] != text} == {"C.m"}
