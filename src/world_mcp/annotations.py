"""MCP 工具标注（#64）：tools/list 里每个工具带 annotations，客户端据此决定调用前要不要人确认。

只读以面为准：工具在所在面的 reads 里（server.Face）就标 readOnlyHint=true，不另立登记。取上下文（world_get_context）
每次落一行上下文包，按审计看待，仍算只读；这和 Harbor「审计行也算写」的口径不同，是有意的（本人 2026-12-11 定）。
其余是写工具，标 readOnlyHint=false，destructiveHint 看下面两个集合：可能撤回、撤销、驳回、吊销、停用已生效或已提交的
东西，或覆盖、删掉现有业务内容的在 DESTRUCTIVE；只新建记录或把流程往前推的在 ADDITIVE。所有面上的每个写工具恰好在
一个里（tests/test_world_mcp_annotations.py 穷举），漏登记的按破坏性标，同规范的缺省。
openWorldHint 等别的项都不写、取缺省值，Codex 对写工具照样弹确认。标注不计入 Codex 的工具预算。
"""
from __future__ import annotations

from typing import TYPE_CHECKING

from mcp import types

if TYPE_CHECKING:
    from .server import Face

DESTRUCTIVE = frozenset({
    "world_record_event", "world_revise_object", "world_start", "world_deliver", "world_route_issue",
    "world_return_issue",
    "world_app_submit_task_change", "world_app_submit_personal_action", "world_app_attach_work_request",
    "world_app_submit_work_item", "world_app_retry_work_item", "world_app_reject_work_item",
    "world_app_sources_revoke", "world_app_sources_reconcile", "world_app_sources_prepare_service_candidate",
    "world_app_sources_confirm_notification_binding", "world_app_sources_revoke_notification_binding",
    "world_app_sources_disable_notifications",
})
ADDITIVE = frozenset({
    "world_refresh_state", "world_raise_issue",
    "world_app_save_work_item", "world_app_confirm_work_item", "world_app_recover_work_item",
    "world_app_sources_prepare", "world_app_sources_select", "world_app_sources_ingest", "world_app_sources_retry",
    "world_app_sources_clarify", "world_app_sources_report_run", "world_app_sources_prepare_notification_binding",
    "world_app_sources_enable_notifications", "world_app_sources_check_notifications",
    "world_app_sources_retry_notification",
})


def tool_annotations(face: Face, name: str) -> types.ToolAnnotations:
    """面上一个工具的标注：读工具只标只读，写工具另标会不会破坏。"""
    if name in face.reads:
        return types.ToolAnnotations(read_only_hint=True)
    return types.ToolAnnotations(read_only_hint=False, destructive_hint=name not in ADDITIVE)
