"""MCP 工具按用途分组（#25）：连接时选组，面上只留选中组的工具。

有的客户端对 MCP 工具定义的总字节有预算：Codex 0.167 对 Agent Plugin 的 MCP 工具共 64,000 字节、单个 8,000 字节，
按名字顺序计入，放不下的静默隐藏（openai/codex#44308）。world 的完整清单贴着这条线，所以 Codex 插件只选默认组，
不带参数的连接仍是完整清单（Claude Code 没有这条限制）。

TOOLSETS 是全仓库唯一的分组登记：每个面上的每个工具恰好属于一个组（tests/test_world_mcp_toolsets.py 穷举）。
选组在边界上解析一次：远程 /app/mcp 取查询参数 toolsets 或请求头 X-World-Toolsets，本机 stdio 取环境变量
WORLD_MCP_TOOLSETS；写法都是逗号分隔的组名，default 展开成 DEFAULT，all 是全部。不认识的组名报错，不忽略。
过滤和 server.narrowed 在同一层，先按凭证收窄、再按组过滤；运行中不增删工具。
"""
from __future__ import annotations

from dataclasses import replace
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from .server import Face

TOOLSETS: dict[str, tuple[str, ...]] = {
    # 读对象、上下文、事件、状态与连接，记普通事件与状态快照：world-ask、world-connect、world-daily、world-record
    "core": ("world_get_object", "world_get_context", "world_get_events", "world_get_state", "world_list_objects",
             "world_find_events", "world_pending_gates", "world_get_connection", "world_get_company_context",
             "world_get_roster", "world_get_action_receipt", "world_prepare_record", "world_record_event",
             "world_refresh_state"),
    # 锁版 Agent 面的业务写入，只在本机入口的 0.2、0.3 面上（本人应用不放行）
    "agent_writes": ("world_revise_object", "world_start", "world_deliver", "world_raise_issue", "world_return_issue",
                     "world_route_issue"),
    # Task 修改：world-task-change
    "tasks": ("world_app_get_task", "world_app_prepare_task_change", "world_app_submit_task_change",
              "world_app_verify_task_change"),
    # 有限本人动作：world-personal
    "personal": ("world_app_list_personal_actions", "world_app_prepare_personal_action",
                 "world_app_submit_personal_action", "world_app_verify_personal_action"),
    # 工作项：world-requests，以及 world-record、world-task-change、world-personal 的保存与恢复
    "work_items": ("world_app_list_work_items", "world_app_get_work_item", "world_app_save_work_item",
                   "world_app_attach_work_request", "world_app_confirm_work_item", "world_app_submit_work_item",
                   "world_app_get_work_result", "world_app_recover_work_item", "world_app_retry_work_item",
                   "world_app_reject_work_item"),
    # 来源选择、导入、运行与会议候选：world-sources、world-capture-start、world-daily，以及 world-capture 的后台轮
    "sources": ("world_app_sources_prepare", "world_app_sources_select", "world_app_sources_list",
                "world_app_sources_read", "world_app_sources_revoke", "world_app_sources_ingest",
                "world_app_sources_imports", "world_app_sources_targets", "world_app_sources_find_candidates",
                "world_app_sources_result", "world_app_sources_retry", "world_app_sources_clarify",
                "world_app_sources_report_run", "world_app_sources_runs", "world_app_sources_service_candidates",
                "world_app_sources_prepare_service_candidate"),
    # 来源更正：world-source-corrections
    "source_corrections": ("world_app_sources_impact", "world_app_sources_reconcile"),
    # 来源覆盖与耗时：world-source-status
    "source_status": ("world_app_sources_observability", "world_app_sources_timing"),
    # 来源异常的飞书提醒：没有技能用到，公司没配飞书适配时面上本来就没有（A29）
    "notifications": ("world_app_sources_notification_connection", "world_app_sources_prepare_notification_binding",
                      "world_app_sources_notification_binding_proof",
                      "world_app_sources_confirm_notification_binding",
                      "world_app_sources_revoke_notification_binding", "world_app_sources_notification_watches",
                      "world_app_sources_notification_watch", "world_app_sources_enable_notifications",
                      "world_app_sources_disable_notifications", "world_app_sources_check_notifications",
                      "world_app_sources_retry_notification"),
}
# 默认组：插件技能用到的组都在里面，不在的只有没有技能用到的提醒。量法见 scripts/mcp_tool_budget.py，余量见
# tests/test_world_mcp_remote.py 的 CODEX_MARGIN。
DEFAULT = ("core", "agent_writes", "tasks", "personal", "work_items", "sources", "source_corrections", "source_status")
GROUP_OF = {tool: group for group, tools in TOOLSETS.items() for tool in tools}
HEADER = "X-World-Toolsets"
QUERY = "toolsets"
ENV = "WORLD_MCP_TOOLSETS"


class InvalidToolsets(ValueError):
    """选组写错了：有不认识的组名，或远程入口在查询参数和请求头两处都给了。"""


def parse(raw: str | None) -> frozenset[str] | None:
    """逗号分隔的组名 → 选中的组；没给（None 或空白）与 all 是 None，即不过滤；default 展开成 DEFAULT。"""
    names = {name.strip() for name in (raw or "").split(",")} - {""}
    unknown = names - set(TOOLSETS) - {"default", "all"}
    if unknown:
        raise InvalidToolsets(f"unknown toolsets {', '.join(sorted(unknown))[:200]}; "
                              f"choose from {', '.join(TOOLSETS)}, default or all.")
    if not names or "all" in names:
        return None
    return frozenset(DEFAULT if "default" in names else ()) | (names - {"default"})


def selected(face: Face, groups: frozenset[str] | None) -> Face:
    """只留选中组的工具；None 原样交回。和 narrowed 一样只改 tools：面外的工具在发请求之前就答 INVALID_ARGUMENTS。"""
    if groups is None:
        return face
    return replace(face, tools={name: tool for name, tool in face.tools.items() if GROUP_OF[name] in groups})
