"""Public metadata-first source contracts; raw materials are never an import DTO."""
from typing import Annotated, Any, Literal
from urllib.parse import parse_qs, urlsplit
from datetime import date, timezone
import json
import re
from uuid import UUID
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, StrictBool, StrictInt, StrictStr, field_validator, model_serializer, model_validator
from pydantic.json_schema import SkipJsonSchema
from world_mcp.source_logging import IDENTIFIER_PATTERN

from . import canon
from .strict_types import ResponseModel
from .task_writeback_models import (ObjectBusinessState, TaskChangeNotRecorded, TaskChangeStatus,
                                    TaskChangeVerified, TaskCommand, TaskRead)
from .world_app_common import Binding, DialogueConfirmation
from .world_v03_models import EventRefText, ObjectRefText


INTERFACE_VERSION = "world-app-sources/0.1"
Identifier = Annotated[StrictStr, Field(pattern=IDENTIFIER_PATTERN, max_length=200)]
Fingerprint = Annotated[StrictStr, Field(pattern="^[0-9a-f]{64}$")]
REFERENCE_PATTERN = r"^[a-z][a-z0-9+.-]*:[A-Za-z0-9._:/@%+~#?&=,-]+$"
# 请求模型与响应模型共用的取值集合：请求里加了新值，回显它的响应跟着认，不会因为漏改变成 500。库里存的来源选择也按这几个
# 集合读回（来源观测），删取值前先想到旧行。
SourceAdapter = Literal["work-increment/0.1", "chat-task-handoff/0.1", "tianshu-meeting-v2.sample"]
TianshuInstance = Literal["mvp", "demo", "formal", "preview", "tk"]
PermissionKind = Literal["own_material", "source_owner_approval", "provider_grant"]
VersionScope = Literal["selected_snapshot", "authorized_increments"]


def safe_link(value: str) -> str:
    if not re.fullmatch(r"[\x21-\x7e]+", value):
        raise ValueError("Use a canonical encoded URL, not whitespace or source body text.")
    parsed = urlsplit(value)
    if parsed.scheme not in {"https", "http"} or not parsed.hostname or parsed.username is not None or parsed.password is not None:
        raise ValueError("Use a canonical source link without embedded credentials.")
    keys = {key.lower() for key in parse_qs(parsed.query)}
    if keys & {"access_token", "refresh_token", "token", "authorization", "password", "secret", "signature", "sig", "key"} or any(
            key.startswith("x-amz-") for key in keys):
        raise ValueError("Use the canonical material reference rather than a credential-bearing download URL.")
    return value


def safe_reference(value: str) -> str:
    if value.startswith(("https://", "http://")):
        return safe_link(value)
    if not re.fullmatch(REFERENCE_PATTERN, value):
        raise ValueError("Use a canonical provider reference, not source body text.")
    return value


class SourceModel(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)


class SourceDescriptor(SourceModel):
    adapter: SourceAdapter
    source_id: Identifier
    locator: StrictStr = Field(min_length=1, max_length=2000)
    instance: TianshuInstance | None = None

    @field_validator("locator")
    @classmethod
    def reference_without_credentials(cls, value):
        return safe_reference(value)

    @model_validator(mode="after")
    def instance_belongs_to_tianshu(self):
        if self.instance is not None and self.adapter != "tianshu-meeting-v2.sample":
            raise ValueError("A Tianshu instance is declared only for its source adapter.")
        return self


class PermissionEvidence(SourceModel):
    kind: PermissionKind
    reference: StrictStr = Field(min_length=1, max_length=500)

    @field_validator("reference")
    @classmethod
    def metadata_reference(cls, value):
        return safe_reference(value)


def known_time_zone(value: str) -> str:
    try:
        ZoneInfo(value)
    except (ZoneInfoNotFoundError, ValueError) as exc:
        raise ValueError("Use the person's actual IANA time zone.") from exc
    return value


class CalendarException(SourceModel):
    date: date
    working: StrictBool


class SourceWorkCalendar(SourceModel):
    kind: Literal["weekly", "dated"]
    reference: StrictStr = Field(min_length=1, max_length=500)
    time_zone: StrictStr
    working_weekdays: list[Annotated[StrictInt, Field(ge=1, le=7)]] = Field(min_length=1, max_length=7)
    coverage_start: date | None = None
    coverage_end: date | None = None
    exceptions: list[CalendarException] = Field(default_factory=list, max_length=366)

    _reference = field_validator("reference")(safe_reference)
    _time_zone = field_validator("time_zone")(known_time_zone)

    @model_validator(mode="after")
    def personal_calendar_scope(self):
        if len(set(self.working_weekdays)) != len(self.working_weekdays):
            raise ValueError("List each working weekday once.")
        if self.kind == "weekly":
            if self.coverage_start is not None or self.coverage_end is not None or self.exceptions:
                raise ValueError("A fixed personal week has no dated exceptions; use a covered dated calendar.")
        elif self.coverage_start is None or self.coverage_end is None or self.coverage_start > self.coverage_end:
            raise ValueError("Declare the dated calendar's complete coverage interval.")
        if len({entry.date for entry in self.exceptions}) != len(self.exceptions):
            raise ValueError("List each calendar exception once.")
        if any(not self.coverage_start <= entry.date <= self.coverage_end for entry in self.exceptions):
            raise ValueError("Calendar exceptions must fall inside the declared coverage.")
        return self


class SourceHistory(SourceModel):
    start_at: AwareDatetime
    end_at: AwareDatetime | None = None
    calendar_reference: StrictStr = Field(min_length=1, max_length=500)
    time_zone: StrictStr

    _reference = field_validator("calendar_reference")(safe_reference)
    _time_zone = field_validator("time_zone")(known_time_zone)

    @field_validator("start_at", "end_at")
    @classmethod
    def utc_history(cls, value):
        return value.astimezone(timezone.utc) if value is not None else None

    @model_validator(mode="after")
    def ordered_history(self):
        if self.end_at is not None and self.end_at <= self.start_at:
            raise ValueError("The confirmed historical interval must be ordered.")
        return self


class SourceChoice(SourceModel):
    source: SourceDescriptor
    version_scope: VersionScope
    selected_snapshot: Identifier | None = None
    target_task_ids: list[UUID] = Field(default_factory=list, max_length=50)
    target_mission_ids: list[UUID] = Field(default_factory=list, max_length=50)
    # 按责任单元授权（#22）：提交时目标此刻所在的域在这里就算选中，不展开成对象 id。只有控制面配的来源服务用，
    # 本人的来源选择拒收，所以不进公开 schema。
    target_domain_ids: SkipJsonSchema[list[UUID]] = Field(default_factory=list, max_length=50)
    audience: Literal["current_scope_members"]
    read_evidence: PermissionEvidence | None = None
    transfer_evidence: PermissionEvidence | None = None
    history: SourceHistory | None = None

    @model_serializer(mode="wrap")
    def preserve_existing_request_digest(self, serialize):
        result = serialize(self)
        if self.history is None:
            result.pop("history", None)
        if not self.target_mission_ids:
            result.pop("target_mission_ids", None)
        if not self.target_domain_ids:
            result.pop("target_domain_ids", None)
        return result

    @model_validator(mode="after")
    def exact_selection(self):
        if self.version_scope == "selected_snapshot" and self.selected_snapshot is None:
            raise ValueError("An exact snapshot selection names the selected source version.")
        if len(set(self.target_task_ids)) != len(self.target_task_ids):
            raise ValueError("Each selected Task is listed once.")
        if len(set(self.target_mission_ids)) != len(self.target_mission_ids):
            raise ValueError("Each selected Mission is listed once.")
        if len(set(self.target_domain_ids)) != len(self.target_domain_ids):
            raise ValueError("Each selected domain is listed once.")
        return self


class SourceChoiceRequest(SourceModel):
    interface_version: Literal[INTERFACE_VERSION]
    binding: Binding
    choice: SourceChoice
    request_key: StrictStr = Field(min_length=16, max_length=128)
    digest: Fingerprint

    @model_validator(mode="after")
    def exact_request(self):
        if self.digest != canon.digest(self.model_dump(mode="json", exclude={"digest"})):
            raise ValueError("The source, destination, targets and permission references retain their exact digest.")
        return self


class PrepareSourceChoice(SourceModel):
    choice: SourceChoice
    calendar: SourceWorkCalendar | None = None


class ComponentWindowConfirmation(DialogueConfirmation):
    """本人在 World Capture 窗口点「确认并开始采集」：同样是本人凭证下的自述，只是确认的地方不在 Agent 对话里。"""
    mode: Literal["component_window"]


# 选择记录里的确认依据按确认的地方记，不把窗口里的点击说成对话里的确认。
AUTHORIZATION_BASIS = {"current_dialogue": "reported_current_dialogue", "component_window": "reported_component_window"}


class SourceChoiceSubmission(SourceModel):
    request: SourceChoiceRequest
    confirmation: Annotated[DialogueConfirmation | ComponentWindowConfirmation, Field(discriminator="mode")]

    @model_validator(mode="after")
    def same_choice(self):
        if self.confirmation.approved_digest != self.request.digest:
            raise ValueError("The decision must name this exact source choice.")
        return self


class DialogueSourceChoiceSubmission(SourceChoiceSubmission):
    """Agent 入口只代交本人在对话里的确认；窗口确认只由组件自己提交。"""
    confirmation: DialogueConfirmation


class SourceAssignment(SourceModel):
    action_type: Literal["world_assign"]
    principal_id: UUID


class SourceCompletion(SourceModel):
    action_type: Literal["world_confirm_completion"]


class SourceItem(SourceModel):
    item_id: Identifier
    item_version: Identifier
    classification: Literal["fact", "decision", "suggestion", "question", "unknown"]
    operation: Annotated[SourceAssignment | SourceCompletion, Field(discriminator="action_type")] | None = None
    target_ref: ObjectRefText | None = None
    field_key: StrictStr | None = Field(default=None, min_length=1, max_length=300)
    value: Annotated[StrictStr, Field(max_length=4000)] | list[Annotated[StrictStr, Field(max_length=2048)]] | None = None
    quote: StrictStr | None = Field(default=None, min_length=1, max_length=2000)
    occurred_at: AwareDatetime | None = None
    locator: StrictStr | None = Field(default=None, max_length=500)
    links: list[Annotated[StrictStr, Field(max_length=2048)]] = Field(default_factory=list, max_length=20)
    source_event_ref: EventRefText | None = None
    constraint: Literal["none", "upstream_blocked", "pending_contract_unverified"] = "none"

    @model_serializer(mode="wrap")
    def preserve_existing_item_digest(self, serialize):
        result = serialize(self)
        if self.operation is None:
            result.pop("operation", None)
        return result

    @model_validator(mode="after")
    def operation_is_a_decision_proposal(self):
        if self.operation is not None and (self.classification != "decision" or not isinstance(self.value, str) or not self.value.strip()):
            raise ValueError("A personal operation proposes a decision and retains its concrete business conclusion in value.")
        return self

    @field_validator("occurred_at")
    @classmethod
    def factual_utc(cls, value):
        return value.astimezone(timezone.utc) if value is not None else None

    @field_validator("links")
    @classmethod
    def canonical_links(cls, values):
        return [safe_link(value) for value in values]

    @field_validator("value")
    @classmethod
    def bounded_values(cls, value):
        if isinstance(value, list) and len(value) > 50:
            raise ValueError("An increment names at most fifty links or dependency references.")
        if isinstance(value, list):
            for entry in value:
                if entry.startswith(("https://", "http://")):
                    safe_link(entry)
        return value

    @field_validator("locator")
    @classmethod
    def canonical_locator(cls, value):
        return safe_reference(value) if value is not None else None


def source_item_from_event(event):
    content = json.loads((event["content"] or {}).get("text", ""))
    if not isinstance(content, dict) or content.get("format") != "world-source-evidence/0.1" or not content.get("service"):
        raise ValueError("Use a recorded bounded service source event.")
    source = content["source"]
    return SourceItem.model_validate({"item_id": source["item_id"], "item_version": source["item_version"],
        "classification": content["classification"], "operation": content.get("operation"),
        "target_ref": event["subject_refs"][0]["ref"], "field_key": content["field_key"], "value": content["value"],
        "quote": content["quote"], "occurred_at": event["occurred_at"], "locator": source["locator"],
        "links": event["content"]["artifacts"]})


class SourceIncrement(SourceModel):
    format: Literal["world-source-increment/0.1"] = "world-source-increment/0.1"
    source_id: Identifier
    origin_scope_id: UUID | None = None
    snapshot_version: Identifier
    batch_id: Identifier
    source_ready_at: AwareDatetime | None = None
    items: list[SourceItem] = Field(max_length=50)

    @field_validator("source_ready_at")
    @classmethod
    def ready_utc(cls, value):
        return value.astimezone(timezone.utc) if value is not None else None

    @model_validator(mode="after")
    def distinct_items(self):
        keys = [(item.item_id, item.item_version) for item in self.items]
        if len(set(keys)) != len(keys):
            raise ValueError("A source increment contains each exact item version once.")
        return self


class ImportSource(SourceModel):
    selection_version: Annotated[StrictInt, Field(ge=1)]
    increment: SourceIncrement


class SourceVersion(SourceModel):
    expected_version: Annotated[StrictInt, Field(ge=1)]


class ClarifySource(SourceVersion):
    target_ref: ObjectRefText | None = None
    field_key: str | None = Field(default=None, min_length=1, max_length=300)
    quote: str | None = Field(default=None, min_length=1, max_length=2000)
    occurred_at: AwareDatetime | None = None

    @model_validator(mode="after")
    def has_clarification(self):
        if not any(getattr(self, key) is not None for key in ("target_ref", "field_key", "quote", "occurred_at")):
            raise ValueError("Supply only the missing placement or source evidence.")
        return self


# ---------------------------------------------------------------- 响应（#20）：字段顺序同 world_app_sources_engine 与路由拼 dict 的顺序
# 回执、事件、读投影是别处产出的大投影（readers、world_v03_readers），这里不重述，记作 dict。

class BindingView(ResponseModel):
    scope_id: str
    principal_id: str


class _PersistedRowView(ResponseModel):
    """来源选择、导入的一行（world_app_sources_store 的 selection_view、import_view）：表上的列按列写类型，payload 的键
    平铺在后面原样透传。payload 是只增的历史行里存的 JSON，各版本写进去的键不同（早先的行没有 source_status），按某一版
    的键 forbid 会让读旧行变成 500，所以只这一层放行多出来的键。"""
    model_config = ConfigDict(extra="allow")


class SourceSelectionView(_PersistedRowView):
    selection_id: str
    version: int
    status: Literal["active", "revoked"]
    binding: BindingView
    created_at: str
    recorded_at: str


class SourceImportView(_PersistedRowView):
    import_id: str
    version: int
    status: Literal["received", "event_prepared", "event_recorded", "task_prepared", "state_submitting",
                    "completed", "pending", "blocked", "committed_unverified", "empty"]
    binding: BindingView
    selection_id: str
    selection_version: int
    source_item_id: str
    source_version: str
    source_hash: str
    created_at: str
    recorded_at: str


class ServiceGrantView(ResponseModel):
    """来源服务当前这一版授权（gov_world_source_services 的列，迁移 0058），加此刻是否仍有效。"""
    scope_id: str
    principal_id: str
    version: int
    selection_id: str
    selection_version: int
    enabled: bool
    valid_until: str
    reviewer_id: str
    maintainer_id: str
    reason: str
    created_at: str
    currently_valid: bool


class ServiceConnection(ResponseModel):
    """来源服务自己的连接（GET /v1/world-service/sources/connection）。"""
    binding: BindingView
    grant: ServiceGrantView
    selection: SourceSelectionView
    write_available: bool
    read_scope: Literal["current_company"]
    business_approval: Literal["not_granted"]


class ServiceImportResult(ResponseModel):
    imports: list[SourceImportView]
    business_successes: int


class SourceImportList(ResponseModel):
    imports: list[SourceImportView]


class SourceImportEnvelope(ResponseModel):
    import_: SourceImportView = Field(alias="import")


class SourceRecordView(ResponseModel):
    receipt: dict[str, Any]
    event: dict[str, Any]


class SourceTaskNotRecorded(TaskChangeNotRecorded):
    verification_command: TaskCommand


class SourceTaskVerified(TaskChangeVerified):
    verification_command: TaskCommand


class FactVerification(ResponseModel):
    """普通事实记录的回读（world_app_requests_record.readback_record）。"""
    receipt: dict[str, Any]
    event: dict[str, Any] | None
    readback: Literal["verified", "mismatch"]
    status: Literal["recorded_but_superseded", "recorded_source_superseded", "recorded_unconfirmed",
                    "committed_unverified"]
    formality: Literal["unconfirmed_fact"]
    record_status: Literal["superseded", "active"]
    source_status: Literal["superseded", "active", "not_cited"]
    source_events: list[dict[str, Any]]


class DecisionNotRecorded(ResponseModel):
    recorded: Literal[False]
    readback: Literal["not_recorded"]


class DecisionVerification(ResponseModel):
    """本人就服务来源的候选做的决定（world_app_receipt_mapping.service_decision_result）。"""
    recorded: Literal[True]
    readback: Literal["verified", "mismatch"]
    receipt: dict[str, Any]
    event: dict[str, Any] | None
    current_object: dict[str, Any]
    current_changed: bool
    business_state: ObjectBusinessState
    requires_governance_confirmation: bool
    status: Literal["committed_unverified", "written_awaiting_governance", "written_with_later_changes",
                    "written_unconfirmed_state", "written_verified"]
    source_status: str


class VerificationError(ResponseModel):
    code: str
    message: str


SourceObservationStatus = Literal[TaskChangeStatus, "work_item_replaced", "committed_unverified_exact_submission",
                                  "later_knowledge_requires_review", "source_authorization_changed",
                                  "unverified_or_refused"]
SourceEvidenceStatus = Literal["active", "superseded", "revoked", "unrecorded"]


class SourceResult(ResponseModel):
    """一条来源导入的结果（world_app_sources_engine.source_result）。"""
    import_: SourceImportView = Field(alias="import")
    source_authorization_current: bool
    source_record: SourceRecordView | None
    task_verification: SourceTaskNotRecorded | SourceTaskVerified | None
    service_authorization_current: bool = None
    decision_verification: DecisionNotRecorded | DecisionVerification = None
    fact_verification: FactVerification = None
    current_mission: dict[str, Any] = None
    observation_status: SourceObservationStatus = None
    known_task_receipt: dict[str, Any] = None
    source_evidence_status: SourceEvidenceStatus
    current_task: TaskRead = None
    verification_error: VerificationError = None


# ---------------------------------------------------------------- world-app 来源接口的响应（#20）：字段顺序同 world_app_sources_routes
# 拼 dict 的顺序。导入行、选择行、结果与上面来源服务的接口共用。

class SourceSelectionEnvelope(ResponseModel):
    selection: SourceSelectionView


class SourceSelectionPage(ResponseModel):
    items: list[SourceSelectionView]
    next_cursor: str | None


class SourceImportPage(ResponseModel):
    items: list[SourceImportView]
    next_cursor: str | None


class SourceDestination(ResponseModel):
    """准备来源选择时回显的去处；没选 Mission 时不给 target_mission_ids。"""
    scope_id: str
    audience: Literal["current_scope_members"]
    target_task_ids: list[str]
    target_mission_ids: list[str] = None


class SourceDescriptorView(ResponseModel):
    """SourceDescriptor 按 JSON 导出的样子。"""
    adapter: SourceAdapter
    source_id: str
    locator: str
    instance: TianshuInstance | None


class PermissionEvidenceView(ResponseModel):
    kind: PermissionKind
    reference: str


class SourceHistoryView(ResponseModel):
    start_at: str
    end_at: str | None
    calendar_reference: str
    time_zone: str


class SourceChoiceView(ResponseModel):
    """待确认请求里的 SourceChoice（按它的序列化器：没选 Mission、没给历史区间时不给这两个键）。走到待确认这一步，读取与
    转交两项依据都已给出。"""
    source: SourceDescriptorView
    version_scope: VersionScope
    selected_snapshot: str | None
    target_task_ids: list[str]
    target_mission_ids: list[str] = None
    audience: Literal["current_scope_members"]
    read_evidence: PermissionEvidenceView
    transfer_evidence: PermissionEvidenceView
    history: SourceHistoryView = None


class SourceChoiceRequestView(ResponseModel):
    """待本人确认的准确请求，确认后原样放进 SourceChoiceSubmission.request。"""
    interface_version: Literal[INTERFACE_VERSION]
    binding: BindingView
    choice: SourceChoiceView
    request_key: str
    digest: str


class SourcePermissionMissing(ResponseModel):
    status: Literal["source_permission_missing"]
    missing: list[Literal["read_evidence", "transfer_evidence"]]
    request: None
    destination: SourceDestination


class SuggestedHistory(ResponseModel):
    start_at: str
    end_at: None
    time_zone: str
    calendar_reference: str


class HistorySuggestion(ResponseModel):
    """按本人报的工作日历建议的历史区间（world_app_source_history.suggest_history），只是建议，要本人确认。"""
    confirmed: Literal[False]
    history: SuggestedHistory | None
    working_dates: list[str]
    calendar_basis: Literal["reported_personal_calendar_requires_review"]
    status: Literal["calendar_required", "calendar_coverage_unknown", "suggested"]


class SourceHistoryRequiresConfirmation(ResponseModel):
    status: Literal["source_history_requires_confirmation"]
    request: None
    destination: SourceDestination
    history_suggestion: HistorySuggestion
    business_approval: Literal["not_granted"]


class SourceChoiceRequiresConfirmation(ResponseModel):
    status: Literal["source_choice_requires_confirmation"]
    request: SourceChoiceRequestView
    destination: SourceDestination
    authorization_basis: Literal["reported_current_dialogue"]
    business_approval: Literal["not_granted"]


# 准备来源选择（POST /v1/world-app/sources/prepare）：缺依据、待确认历史区间、待确认请求三种。
PreparedSourceChoice = Annotated[SourcePermissionMissing | SourceHistoryRequiresConfirmation
                                 | SourceChoiceRequiresConfirmation, Field(discriminator="status")]


class SourceCriterion(ResponseModel):
    id: str
    kind: Literal["outcome", "acceptance_criterion", "milestone", "plan_item"]
    text: str


class RecordedSourceFact(ResponseModel):
    occurred_at: str
    source: Literal["daily", "other", "capture", "snapshot"]
    text: str


class SourceTarget(ResponseModel):
    """一个所选目标（world_app_source_capture.targets_view）。选择时已核过所选的都是 Task 或 Mission。"""
    ref: str
    type: Literal["Task", "Mission"]
    title: str
    field_key: Literal["state/current_state", "record/progress"]
    criteria: list[SourceCriterion]
    recorded: list[RecordedSourceFact]


class SourceTargets(ResponseModel):
    selection_id: str
    selection_version: int
    since: str
    targets: list[SourceTarget]


class SourcePersonHandler(ResponseModel):
    role: Literal["current_person"]
    principal_id: str


class SourceMaintainerHandler(ResponseModel):
    role: Literal["component_maintainer"]


SourceHandler = Annotated[SourcePersonHandler | SourceMaintainerHandler, Field(discriminator="role")]


class SourceUnresolved(ResponseModel):
    """一个来源选择下还没办完的导入（world_app_source_pending.unresolved）。每一行是导入行 payload 里挑出的键加上待办
    工作项的核对，随处理阶段不同、键不固定，记作 dict。"""
    meaning: Literal["received_is_not_business_success"]
    unresolved: list[dict[str, Any]]
    more_unresolved: bool


# 个人工作项的状态（迁移 0045 的 CHECK）。
WorkItemStatus = Literal["pending", "prepared", "confirmed", "submitting", "committed_unverified", "completed",
                         "rejected", "stale", "blocked"]


class SourceWorkItemRef(ResponseModel):
    item_id: str
    version: int
    status: WorkItemStatus
