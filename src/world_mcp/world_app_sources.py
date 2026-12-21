"""Source application schemas share the public bounded DTOs; authorization stays in HTTP."""
from copy import deepcopy

from memory_service_runtime.governed.world_app_sources_models import PrepareSourceChoice, DialogueSourceChoiceSubmission, ImportSource, SourceVersion, ClarifySource
from .server import _OBJECT_ID, _schema


def _with_path(model, key):
    schema = deepcopy(model.model_json_schema())
    schema["properties"][key] = _OBJECT_ID
    schema.setdefault("required", []).append(key)
    return schema


TOOLS = {
    "world_app_sources_prepare": (
        "world 来源应用：只用来源定位/版本、必要指纹、目标映射和分别的读取/转存依据准备选择。"
        "所有持续来源先展示按本人calendar计算的七工作日建议，缺日历不猜；本人可选择实际history范围，建议本身不授权。"
        "此阶段不传材料正文。target_task_ids选择Task；target_mission_ids仅选择Mission普通事实记录，不改正文、状态或门。"
        "展示目标公司及可见人群；应用同意记录不授平台ACL或world角色，也不批准Task字段。",
        PrepareSourceChoice.model_json_schema()),
    "world_app_sources_select": (
        "world 来源应用：本人在当前对话明确同意准确来源选择后提交原request和confirmation。"
        "read/transfer两项依据分别保留，只接受元数据与实际同意原话，不传聊天/纪要原文。",
        DialogueSourceChoiceSubmission.model_json_schema()),
    "world_app_sources_list": (
        "world 来源应用：读取本人当前公司已保存来源选择，包含当前版本、目标、授权依据及撤销状态。",
        _schema({"limit": {"type": "integer", "minimum": 1, "maximum": 100}, "cursor": {"type": "string"}}, [])),
    "world_app_sources_read": (
        "world 来源应用：读一项本人来源选择；version可读历史。当前是否允许新写入由实际事务重新核验。",
        _schema({"selection_id": _OBJECT_ID, "version": {"type": "integer", "minimum": 1}}, ["selection_id"])),
    "world_app_sources_revoke": (
        "world 来源应用：按当前选择版本撤销本人来源选择，后续受管理的新写入停止。历史事实与原回执保留。",
        _with_path(SourceVersion, "selection_id")),
    "world_app_sources_ingest": (
        "world 来源应用：仅在读取与转存已获准后导入严格的必要单项增量、证据引用与真实事实时间。"
        "不接整份handoff、原始聊天或完整纪要。普通进展按当前合法权限走原事实/状态路径；定义、计划、标准和依赖只准备持久待本人。"
        "找不到或冲突形成有原因/处理人的待办，不猜建Task；原版本/项id保持幂等。来源就绪、接收与事实时间分开。",
        _with_path(ImportSource, "selection_id")),
    "world_app_sources_imports": (
        "world 来源应用：列本人来源处理回执及待处理项；来源缺口和业务成功分别显示，未接通不说无进展。",
        _schema({"selection_id": _OBJECT_ID, "limit": {"type": "integer", "minimum": 1, "maximum": 100},
                 "cursor": {"type": "string"}}, [])),
    "world_app_sources_targets": (
        "world 来源应用：读一项生效来源选择所选 Task、Mission 的 ref、该写的 field_key、验收条目和 since 以来已记的事实，"
        "供原来源 Agent 判断该不该记、记到哪条。since 传这一批条目里最早的上报时刻往前 24 小时；缺省为现在往前 24 小时，"
        "不早于选择的历史起点。只读，不授权写入。",
        _schema({"selection_id": _OBJECT_ID, "since": {"type": "string", "format": "date-time"}}, ["selection_id"])),
    "world_app_sources_find_candidates": (
        "world 来源应用：拿材料里提到的名字（简称、旧名、代号），在一项生效来源选择所选的 Task、Mission 里按标题与别名找候选，"
        "先精确后相近。每个候选带 ref 与匹配依据 match、matched_on、score；全部返回，不代挑：有歧义交本人定，没有候选不猜建 Task。"
        "truncated 为 true 表示还有没列出的，可加大 limit（缺省 10，最多 50）。只读，不授权写入。",
        _schema({"selection_id": _OBJECT_ID, "name": {"type": "string", "minLength": 1, "maxLength": 200},
                 "limit": {"type": "integer", "minimum": 1, "maximum": 50}}, ["selection_id", "name"])),
    "world_app_sources_result": (
        "world 来源应用：只读核对原来源处理回执、真实事件及当前Task字段/业务状态或Mission普通事实。"
        "已提交、独立核验、待本人、未经确认状态和后续新知识分开；旧回执不批准另一项新动作。",
        _schema({"import_id": _OBJECT_ID}, ["import_id"])),
    "world_app_sources_retry": (
        "world 来源应用：先读原结果，对 retryable 中断或已持久保存的未完成处理阶段，按当前版本恢复原事项。"
        "不重交材料、不换业务键、身份、来源版本或权限；仍失败交维护方，不让成员重复确认。",
        _with_path(SourceVersion, "import_id")),
    "world_app_sources_clarify": (
        "world 来源应用：仅补原 pending 事项缺少的准确任务/位置或来源依据，沿原 import 和工作项接续。"
        "保留原材料和来源指纹，不能改已知事实、分类或值；重要变更仍只准备待本人决定。",
        _with_path(ClarifySource, "import_id")),
}
READS = {
    "world_app_sources_list": ("GET", "/v1/world-app/sources", ("limit", "cursor")),
    "world_app_sources_read": ("GET", "/v1/world-app/sources/{selection_id}", ("version",)),
    "world_app_sources_imports": ("GET", "/v1/world-app/sources/imports", ("limit", "cursor", "selection_id")),
    "world_app_sources_targets": ("GET", "/v1/world-app/sources/{selection_id}/targets", ("since",)),
    "world_app_sources_find_candidates": ("GET", "/v1/world-app/sources/{selection_id}/candidates", ("name", "limit")),
    "world_app_sources_result": ("GET", "/v1/world-app/sources/imports/{import_id}/result", ()),
}
POSTS = {
    "world_app_sources_prepare": "/v1/world-app/sources/prepare",
    "world_app_sources_select": "/v1/world-app/sources",
    "world_app_sources_revoke": "/v1/world-app/sources/{selection_id}/revoke",
    "world_app_sources_ingest": "/v1/world-app/sources/{selection_id}/imports",
    "world_app_sources_retry": "/v1/world-app/sources/imports/{import_id}/retry",
    "world_app_sources_clarify": "/v1/world-app/sources/imports/{import_id}/clarify",
}
