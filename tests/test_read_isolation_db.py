"""读隔离第一步接到直接读面（ADR-0029，#163）：泄漏矩阵、shadow 与没有读策略一字不差、shadow 记下的等于 enforce 拦下的、
撤权栅栏，在隔离库上测。

世界见 tests/read_isolation_fixture.py：两个单元加公司域，每个块、事件、快照、问题与候选里埋一个金丝雀。同一批请求
（每个主体 × 每个直接读路由，``COVERED``）跑三遍：没有读策略、装 shadow、装 enforce；MCP 的读工具在进程内经同一个 HTTP
面再走一遍。期望照 ADR-0029 的规则表手写（``LEVELS``），事件的主体、正式内容指针与回执涉及的对象另开控制面事务读，
不从被测函数推。

装策略、发授权、撤指派走控制面（迁移所有者），标 owner。
"""
from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
import json
from types import SimpleNamespace
from urllib.parse import quote
from uuid import uuid4

import pytest

from memory_service_runtime import observability
from memory_service_runtime.governed import control
from memory_service_runtime.governed.world_read_policy import POLICY_SCHEMA
from tests.read_isolation_fixture import seeded

# 模块夹具 runs 把约 5000 个请求算进第一个用例的 setup（本机 84 秒，CI 慢的机器上超过全局的 120 秒），上限单独放宽。
pytestmark = [pytest.mark.db, pytest.mark.owner, pytest.mark.timeout(600)]

PRINCIPALS = ("ceo", "svc", "a_ic", "a_dri", "b_ic", "b_dri", "assignee", "designee", "mover")
SNAPSHOTS = frozenset({"company.review", "company.review_draft", "ua.snapshot", "ub.snapshot"})
COMPANY = frozenset({"company", "strategy", "company.ltg", "company.ltg_draft"})  # 公司域里不是快照的对象


def _unit(u: str) -> frozenset[str]:
    return frozenset(f"{u}.{part}" for part in ("unit", "ltg", "pg", "mission", "task", "activity", "snapshot"))


# 每个主体能 full 读、只能读到 formal 的对象（fixture 的键），照 ADR-0029 的规则表写：
# R1 本域成员 full；R2 公司域不是快照的对象 formal；R3 已确认的公司复盘对 CEO、DOMAIN_DRI full；R4a 问题当前的承接人
# 对主受影响对象 full；R4b Strategy 本轮被指定的人对它 full；R5 svc 持 scope 级 full 授权。
def _levels(made: dict[str, str]) -> dict[str, tuple[frozenset[str], frozenset[str]]]:
    everything = frozenset(made)
    return {
        "ceo": (everything, frozenset()),  # 三个域都持 CEO
        "svc": (everything, frozenset()),  # scope 级 full 授权
        "a_ic": (_unit("ua"), COMPANY),
        "a_dri": (_unit("ua") | {"company.review"}, COMPANY),
        "b_ic": (_unit("ub"), COMPANY),
        "b_dri": (_unit("ub") | {"company.review"}, COMPANY),
        "assignee": (_unit("ub") | {"ua.mission"}, COMPANY),
        "designee": (_unit("ub") | {"strategy"}, COMPANY - {"strategy"}),
        "mover": (_unit("ua") | _unit("ub"), COMPANY),
    }


# 快照内容还会内联在主体的读投影里：最新状态快照（records.latest_state）与最近的已确认复盘（records.confirmed_review）。
INLINE = {"ua.snapshot": ("ua.mission",), "ub.snapshot": ("ub.mission",), "company.review_draft": ("company",),
          "company.review": ("company",)}
# 本模块覆盖的读路由（直接读面、取上下文、公司取材与读式 POST）；路由归类（tests/test_read_isolation_routes.py）拿它核对，
# 它与 world_read_policy.WIRED 相同。
COVERED = frozenset({
    ("GET", "/v1/world/objects"), ("GET", "/v1/world/objects/{object_id}"),
    ("GET", "/v1/world/objects/{object_id}/state"), ("GET", "/v1/world/objects/{object_id}/events"),
    ("GET", "/v1/world/objects/{object_id}/children"), ("GET", "/v1/world/events"),
    ("GET", "/v1/world/gates/pending"), ("GET", "/v1/action-receipts/{receipt_id}"),
    ("GET", "/v1/task-writeback/tasks/{task_id}"), ("POST", "/v1/world/objects/{object_id}/context"),
    ("POST", "/v1/world/company-context"), ("POST", "/v1/task-writeback/prepare"), ("POST", "/v1/task-writeback/verify"),
    ("POST", "/v1/world-app/task-changes/prepare"), ("POST", "/v1/world-app/task-changes/verify"),
    ("POST", "/v1/world-app/personal-actions/verify"),
})
OBJECT_ROUTES = {"object": "", "state": "/state", "events": "/events", "children": "/children"}
# 事件检索的 cites 只取带金丝雀的事件与几条门事件，免得请求数随事件数翻倍。
CITED = ("company.meeting", "ua.task.meeting", "ub.task.meeting", "cross_unit", "ub.task.cites", "strategy.round2",
         "ua.issue.owned", "company.review.confirm")
# Task 回写的取 Task 带着按当前时刻算的新鲜度与质量（observed_at），三遍之间比的是其余部分。
VOLATILE = {"task": ("freshness", "quality")}
# 读式 POST 的答复里按当前时刻或每次新生成的值（包 id、时刻、按时刻算的摘要），三遍之间比的是其余部分。
STAMPS = frozenset({"context_pack_id", "created_at", "window_start", "observed_at", "events_occurred_from",
                    "events_occurred_to", "prepared_at", "as_of", "idempotency_key", "approval_digest", "digest",
                    "readback_checked_at"})
TASK_POSTS = ("tw.prepare", "tw.verify", "app.prepare", "app.verify", "personal.verify")


@dataclass
class Answer:
    status: int
    text: str
    logs: list[dict] = field(default_factory=list)

    @property
    def body(self):
        return json.loads(self.text)


def _moment(**delta) -> str:
    return (datetime.now(timezone.utc) + timedelta(**delta)).isoformat(timespec="seconds")


def _cmd(handler, **kwargs) -> dict:
    with control._connect() as conn:
        return handler(conn, SimpleNamespace(**{"actor": "test operator", "reason": "读隔离测试（合成数据）", **kwargs}))


def _install(world, tmp_path_factory, mode: str, **content) -> None:
    path = tmp_path_factory.mktemp("read-policy") / "policy.json"
    path.write_text(json.dumps({"schema_version": POLICY_SCHEMA, "mode": mode, **content}), encoding="utf-8")
    _cmd(control.install_read_policy, scope_id=world.scope, content_json=str(path))


def _grant(world, principal: str, level: str, **target) -> str:
    return str(_cmd(control.grant_read, scope_id=world.scope, principal_id=world.pid[principal], level=level,
                    read_as=False, valid_until=_moment(days=1), scope_wide=not target, domain_id=target.get("domain"),
                    object_id=target.get("object"))["grant_id"])


def _facts(world) -> SimpleNamespace:
    """另开控制面事务读回的事实：事件的主体与正文，对象的正式内容指针，回执的记录者与涉及的对象。"""
    with control._connect() as conn:
        control._begin(conn, world.scope)
        subjects: dict[str, set[str]] = defaultdict(set)
        for row in conn.execute("SELECT event_id::text AS event_id, object_id FROM gov_world_event_subjects"
                                " WHERE scope_id=%s", (world.scope,)).fetchall():
            subjects[row["event_id"]].add(row["object_id"])
        texts = {row["event_id"]: row["text"] for row in conn.execute(
            "SELECT event_id::text AS event_id, content->>'text' AS text FROM gov_world_events WHERE scope_id=%s",
            (world.scope,)).fetchall()}
        formal_now = {str(row["object_id"]) for row in conn.execute(
            "SELECT object_id FROM gov_objects WHERE scope_id=%s AND effective_revision_id IS NOT NULL"
            " AND effective_revision_id=latest_revision_id", (world.scope,)).fetchall()}
        receipts = {}
        for row in conn.execute("SELECT receipt_id::text AS receipt_id, principal_id::text AS principal_id,"
                                " object_versions, result, target_object_id::text AS target FROM gov_action_receipts"
                                " WHERE scope_id=%s", (world.scope,)).fetchall():
            ids = {str(item["object_id"]) for item in row["object_versions"]}
            ids.update(str(item["object_id"]) for item in row["result"].get("subject_refs", []))
            if row["target"]:
                ids.add(row["target"])
            receipts[row["receipt_id"]] = (row["principal_id"], ids)
    return SimpleNamespace(subjects=subjects, texts=texts, formal_now=formal_now, receipts=receipts)


@dataclass
class Expect:
    """一个主体在 enforce 下该看到什么（照 LEVELS 与事实算）。"""
    full: frozenset[str]  # 键
    formal: frozenset[str]
    full_ids: frozenset[str]
    events: frozenset[str]  # 可见事件 id
    canaries: frozenset[str]

    def object_status(self, key: str, route: str) -> int:
        if key in self.full or (route == "object" and key in self.formal and key not in SNAPSHOTS):
            return 200
        return 404

    def listed(self, made: dict[str, str]) -> set[str]:
        return {made[key] for key in made if key in self.full or (key in self.formal and key not in SNAPSHOTS)}


def _expect(world, facts, principal: str) -> Expect:
    full, formal = _levels(world.made)[principal]
    full_ids = frozenset(world.made[key] for key in full)
    events = frozenset(event_id for event_id, objects in facts.subjects.items() if objects & full_ids)
    allowed = set()
    for record in world.canaries:
        kind, key = record["kind"], record["object"]
        if kind == "event":
            seen = world.events[record["event"]] in events
        elif kind == "block":
            seen = key in full
        elif kind == "formal_block":
            seen = key in full or (key in formal and world.made[key] in facts.formal_now)
        elif kind in ("snapshot_block", "issue"):
            seen = key in full or any(subject in full for subject in INLINE.get(key, ()))
        else:  # candidate：Strategy 本轮的候选，在 business.round 与开轮的门事件里
            seen = "strategy" in full
        if seen:
            allowed.add(record["canary"])
    return Expect(frozenset(full), frozenset(formal), full_ids, events, frozenset(allowed))


def _stable(value):
    """去掉 STAMPS 里的键，Markdown 去掉写读取时点与事件窗口的两行：三遍之间比的是其余部分。"""
    if isinstance(value, dict):
        return {key: (_stable(item) if key != "markdown" else "\n".join(
            line for line in item.splitlines() if not line.startswith(("读取时点", "事件窗口"))))
            for key, item in value.items() if key not in STAMPS}
    if isinstance(value, list):
        return [_stable(item) for item in value]
    return value


def _task_bodies(world) -> dict:
    """读式 POST 的请求体（没装读策略时备好）：每个 Task 一份 Task 回写的准备（来源是它那次会议），CEO 准备出的命令拿来
    核对；应用入口的 Task 修改核对与本人动作核对按各主体重新绑定（摘要随之重算），本人动作是确认 Task 计划。"""
    from memory_service_runtime.governed import canon
    from memory_service_runtime.governed.models import ActionRequest
    from memory_service_runtime.governed.task_writeback_models import GuardedTaskAction
    from memory_service_runtime.governed.world_app_personal_routes import INTERFACE_VERSION as PERSONAL, TargetBaseline
    from memory_service_runtime.governed.world_app_tasks import INTERFACE_VERSION as TASKS

    bodies, confirmed = {}, _moment()
    for task in ("ua.task", "ub.task"):
        prepare = {"task_id": world.made[task],
                   "source": {"event_ref": f"event:{world.events[f'{task}.meeting']}", "conclusion_id": "c-1",
                              "source_version": "v1", "classification": "fact", "quote": "合成会议结论"},
                   "change": {"kind": "state", "block_id": "current_state", "value": {"text": "合成进展"}}}
        card = world.w.clients["ceo"].post("/v1/task-writeback/prepare", json=prepare)
        assert card.status_code == 200 and card.json()["command"], card.text
        command = GuardedTaskAction.model_validate(card.json()["command"]).model_dump(mode="json")
        business = world.w.read(world.made[task])["business"]
        action = ActionRequest.model_validate({
            "action_type": "world_confirm_task_plan", "contract_version": "world/0.3", "expected_versions": [],
            "target": {"object_id": world.made[task], "revision_id": business["revision_id"],
                       "expected_version": business["object_version"]},
            "idempotency_key": f"read-isolation-{uuid4()}", "reason": "读隔离测试（合成数据）", "params": {}}
        ).model_dump(mode="json")
        baseline = TargetBaseline(projection_digest="0" * 64, event_count=0).model_dump(mode="json")

        def submission(principal, request, version):
            binding = {"scope_id": world.scope, "principal_id": world.pid[principal]}
            request = {"interface_version": version, "binding": binding, **request}
            request["digest"] = canon.digest(request)
            return {"request": request, "confirmation": {
                "mode": "current_dialogue", "decision": "confirm", "approved_digest": request["digest"],
                "text": "确认（合成数据）", "confirmed_at": confirmed}}
        bodies[task] = {
            "tw.prepare": lambda principal, body=prepare: body, "app.prepare": lambda principal, body=prepare: body,
            "tw.verify": lambda principal, body={"command": command}: body,
            "app.verify": lambda principal, command=command, submission=submission: {
                "submission": submission(principal, {"command": command}, TASKS)},
            "personal.verify": lambda principal, action=action, baseline=baseline, submission=submission: {
                "submission": submission(principal, {"command": action, "baseline": baseline}, PERSONAL)},
        }
    return bodies


TASK_PATHS = {"tw.prepare": "/v1/task-writeback/prepare", "tw.verify": "/v1/task-writeback/verify",
              "app.prepare": "/v1/world-app/task-changes/prepare", "app.verify": "/v1/world-app/task-changes/verify",
              "personal.verify": "/v1/world-app/personal-actions/verify"}


def _requests(world, principal: str) -> list[tuple[tuple, str, bool, dict | None]]:
    """(标签, 路径, 是否翻页, POST 的请求体) 一批：每个对象四个读与取上下文，列对象（含按单元筛），事件检索（全部、按子串、
    按对象、按引用），每张回执，等我记的门（本人或替 CEO 看），两个 Task 的回写取 Task 与五个读式 POST，公司取材。"""
    made, found = world.made, []
    for key, oid in made.items():
        for route, suffix in OBJECT_ROUTES.items():
            found.append(((route, key), f"/v1/world/objects/{oid}{suffix}", False, None))
        found.append((("context", key), f"/v1/world/objects/{oid}/context", False, {"question": "这件事为什么做、进展到哪"}))
    found.append((("company",), "/v1/world/company-context", False,
                  {"question": "合成 进展", "object_limit": 100, "max_chars": 200000}))
    for task in ("ua.task", "ub.task"):
        found += [((post, task), TASK_PATHS[post], False, world.task_bodies[task][post](principal)) for post in TASK_POSTS]
    found.append((("list",), "/v1/world/objects?limit=7", True, None))
    for unit in ("ua.unit", "ub.unit"):
        found.append((("list.unit", unit), f"/v1/world/objects?limit=7&unit_id={made[unit]}", True, None))
    found.append((("search",), "/v1/world/events?limit=25", True, None))
    found.append((("search.q",), "/v1/world/events?limit=25&q=CANARY-", True, None))
    for key, oid in made.items():
        found.append((("search.subject", key), f"/v1/world/events?limit=25&subject={oid}", True, None))
    for key in CITED:
        found.append((("search.cites", key), f"/v1/world/events?limit=25&cites={world.events[key]}", True, None))
    for key, receipt in world.receipts.items():
        found.append((("receipt", key), f"/v1/action-receipts/{receipt}", False, None))
    if principal != "svc":
        found.append((("gates", "self"), "/v1/world/gates/pending", False, None))
    found.append((("gates", "ceo"), f"/v1/world/gates/pending?principal={world.pid['ceo']}", False, None))
    for task in ("ua.task", "ub.task"):
        found.append((("task", task), f"/v1/task-writeback/tasks/{made[task]}", False, None))
    return found


def _run(world, logs: list[dict], principals=PRINCIPALS, headers=None) -> dict[str, dict[tuple, list[Answer]]]:
    """每个主体跑一遍 _requests；翻页的跟着 next_cursor 读完。每个答复带上它那次请求记下的读策略运行日志。headers 另加
    在每个请求上（代读头）：键是主体，值是头。"""
    def call(client, path, body, extra) -> Answer:
        start = len(logs)
        response = client.get(path, headers=extra) if body is None else client.post(path, json=body, headers=extra)
        return Answer(response.status_code, response.text, logs[start:])

    out = {}
    for principal in principals:
        client, answers = world.w.clients[principal], {}
        extra = (headers or {}).get(principal)
        for label, path, paged, body in _requests(world, principal):
            pages = [call(client, path, body, extra)]
            while paged and pages[-1].status == 200 and pages[-1].body["next_cursor"]:
                pages.append(call(client, f"{path}&cursor={quote(pages[-1].body['next_cursor'])}", None, extra))
            answers[label] = pages
        out[principal] = answers
    return out


@pytest.fixture(scope="module")
def world(tmp_path_factory):
    with seeded(tmp_path_factory) as seeded_world:
        # 服务主体的 scope 级授权（没有读策略时不起作用），与它代人读的 read_as 授权
        seeded_world.svc_grant = _grant(seeded_world, "svc", "full")
        seeded_world.facts = _facts(seeded_world)
        seeded_world.task_bodies = _task_bodies(seeded_world)
        yield seeded_world


@pytest.fixture(scope="module")
def runs(world, tmp_path_factory):
    """同一批请求跑三遍：没有读策略、shadow、enforce（跑完停在 enforce）；运行日志只收 governed_read_policy。"""
    logs: list[dict] = []
    original = observability.log

    def capture(event: str, **fields) -> None:
        if event in ("governed_read_policy", "governed_read"):
            logs.append({"event": event, **fields})
        original(event, **fields)

    patch = pytest.MonkeyPatch()
    patch.setattr(observability, "log", capture)
    try:
        none = _run(world, logs)
        none_logs = list(logs)
        _install(world, tmp_path_factory, "shadow")
        shadow = _run(world, logs)
        _install(world, tmp_path_factory, "enforce")
        enforce = _run(world, logs)
    finally:
        patch.undo()
    return SimpleNamespace(none=none, shadow=shadow, enforce=enforce, none_logs=none_logs)


def _canaries(world, text: str) -> set[str]:
    return {record["canary"] for record in world.canaries if record["canary"] in text}


def _ids(pages: list[Answer], key: str = "items", field_name: str = "object_id") -> list[str]:
    return [item[field_name] for page in pages if page.status == 200 for item in page.body[key]]


def _comparable(label: tuple, answer: Answer):
    body = answer.body
    for key in VOLATILE.get(label[0], ()):
        body.pop(key, None)
    return answer.status, _stable(body)


def _policy_logs(answer: Answer) -> list[dict]:
    return [entry for entry in answer.logs if entry["event"] == "governed_read_policy"]


# ------------------------------------------------------------------ 夹具与没有读策略
def test_without_a_policy_every_principal_reads_every_canary_and_nothing_is_logged(world, runs):
    kinds = {record["kind"] for record in world.canaries}
    assert kinds == {"formal_block", "block", "event", "snapshot_block", "issue", "candidate"}
    everything = {record["canary"] for record in world.canaries}
    for principal in PRINCIPALS:
        seen = set().union(*(_canaries(world, page.text) for pages in runs.none[principal].values() for page in pages))
        assert seen == everything, principal
        # 0.3 契约第 15.1 节：scope 内有生效指派即可读全部，每个对象的四个读与取上下文都是 200。
        assert {label for label, pages in runs.none[principal].items()
                if label[0] in {*OBJECT_ROUTES, "context"} and pages[0].status != 200} == set(), principal
    assert runs.none_logs == []
    mission_b = runs.none["ceo"][("object", "ub.mission")][0].body
    assert [(item["field"], item["source"]["object_id"]) for item in mission_b["business"]["referenced_by"]] == [
        ("depends_on", world.made["ua.mission"])]
    cited = next(event for event in runs.none["ceo"][("events", "ua.task")][0].body["events"]
                 if event["event_id"] == world.events["ua.task.meeting"])
    assert [item["event_id"] for item in cited["cited_by"]] == [world.events["ub.task.cites"]]
    # 夹具播成了期望里假定的样子：单元甲的问题由 assignee 承接着，Strategy 生效后开着第二轮、指定了 designee。
    issue, = runs.none["ceo"][("object", "ua.mission")][0].body["records"]["open_issues"]
    assert (issue["lifecycle"]["status"], issue["route_target"]["principal_id"], issue["owner"]["principal_id"]) == (
        "owned", world.pid["assignee"], world.pid["assignee"])
    strategy = runs.none["ceo"][("object", "strategy")][0].body
    assert strategy["records"]["lifecycle"]["status"] == "effective"
    assert strategy["business"]["round"]["designated"] == [world.pid["designee"]]
    assert strategy["business"]["round"]["opened_by_event_id"] == world.events["strategy.round2"]


def test_shadow_answers_every_read_byte_for_byte_as_without_a_policy(runs):
    for principal in PRINCIPALS:
        for label, pages in runs.none[principal].items():
            shadowed = runs.shadow[principal][label]
            assert [_comparable(label, page) for page in shadowed] == [_comparable(label, page) for page in pages], (
                principal, label)


# ------------------------------------------------------------------ enforce：泄漏矩阵
def test_enforce_shows_each_principal_exactly_the_canaries_its_level_allows(world, runs):
    leaks, missing = [], {}
    for principal in PRINCIPALS:
        expect = _expect(world, world.facts, principal)
        seen = set()
        for label, pages in runs.enforce[principal].items():
            for page in pages:
                found = _canaries(world, page.text)
                leaks.extend((principal, label, canary) for canary in found - expect.canaries)
                seen |= found
        if expect.canaries - seen:
            missing[principal] = sorted(expect.canaries - seen)
    assert leaks == []
    assert missing == {}


def test_enforce_answers_each_object_read_per_its_level_and_a_denial_is_a_plain_not_found(world, runs):
    not_found = world.w.clients["a_ic"].get(f"/v1/world/objects/{uuid4()}")
    assert not_found.status_code == 404
    for principal in PRINCIPALS:
        expect = _expect(world, world.facts, principal)
        for key in world.made:
            for route in OBJECT_ROUTES:
                answer = runs.enforce[principal][(route, key)][0]
                assert answer.status == expect.object_status(key, route), (principal, route, key, answer.text)
                if answer.status == 404:
                    assert answer.text == not_found.text, (principal, route, key)
        for task in ("ua.task", "ub.task"):
            assert runs.enforce[principal][("task", task)][0].status == (200 if task in expect.full else 404)


def test_enforce_takes_context_only_from_an_object_read_in_full_and_the_read_like_posts_need_the_task_in_full(
        world, runs):
    not_found = world.w.clients["a_ic"].get(f"/v1/world/objects/{uuid4()}").text
    subject = {key: subjects[0] for key, subjects in INLINE.items()}  # 从快照出发，当前对象是它的主体，也要 full
    for principal in PRINCIPALS:
        expect = _expect(world, world.facts, principal)
        for key in world.made:
            answer = runs.enforce[principal][("context", key)][0]
            readable = key in expect.full and subject.get(key, key) in expect.full
            assert answer.status == (200 if readable else 404), (principal, key, answer.text)
            if answer.status == 404:
                assert answer.text == not_found, (principal, key)
        for task in ("ua.task", "ub.task"):
            for post in TASK_POSTS:
                before, after = runs.none[principal][(post, task)][0], runs.enforce[principal][(post, task)][0]
                if before.status != 200:  # svc 是 Agent：应用入口要本人（403），与读策略无关
                    assert principal == "svc" and after.status == before.status, (principal, post, after.text)
                    continue
                assert after.status == (200 if task in expect.full else 404), (principal, post, task, after.text)
                if after.status == 404:
                    assert after.text == not_found, (principal, post, task)


def test_enforce_lists_only_full_and_formal_objects_and_snapshots_only_in_full(world, runs):
    for principal in PRINCIPALS:
        expect = _expect(world, world.facts, principal)
        listed = _ids(runs.enforce[principal][("list",)])
        assert sorted(listed) == sorted(expect.listed(world.made)), principal
        assert len(listed) == len(set(listed))  # 翻页不重不漏
        for unit, domain in (("ua.unit", "ua"), ("ub.unit", "ub")):
            pages = runs.enforce[principal][("list.unit", unit)]
            if unit in expect.full or unit in expect.formal:
                assert sorted(_ids(pages)) == sorted(oid for key, oid in world.made.items()
                                                     if key.startswith(f"{domain}.") and oid in listed), principal
            else:  # 看不见的单元同不存在的单元
                assert [page.status for page in pages] == [404], principal


def test_enforce_event_search_lists_only_events_with_a_full_subject(world, runs):
    for principal in PRINCIPALS:
        expect = _expect(world, world.facts, principal)
        everything = set(_ids(runs.none[principal][("search",)], field_name="event_id"))
        assert set(_ids(runs.enforce[principal][("search",)], field_name="event_id")) == everything & expect.events
        matched = {event_id for event_id in everything if "CANARY-" in (world.facts.texts.get(event_id) or "")}
        assert set(_ids(runs.enforce[principal][("search.q",)], field_name="event_id")) == matched & expect.events
        for key, oid in world.made.items():
            pages = runs.enforce[principal][("search.subject", key)]
            assert pages[0].status == (200 if key in expect.full else 404), (principal, key)
        for key in CITED:
            pages = runs.enforce[principal][("search.cites", key)]
            assert pages[0].status == (200 if world.events[key] in expect.events else 404), (principal, key)
            assert not {item for page in pages if page.status == 200 for item in page.body} - {"items", "next_cursor"}


def test_enforce_reads_own_receipts_and_others_only_with_full_on_every_object(world, runs):
    for principal in PRINCIPALS:
        expect = _expect(world, world.facts, principal)
        for key, receipt in world.receipts.items():
            owner, objects = world.facts.receipts[receipt]
            readable = owner == world.pid[principal] or objects <= expect.full_ids
            assert runs.enforce[principal][("receipt", key)][0].status == (200 if readable else 404), (principal, key)


def test_enforce_drops_gates_on_objects_the_caller_cannot_read_in_full_and_counts_them(world, runs):
    for principal in PRINCIPALS:
        expect = _expect(world, world.facts, principal)
        for label in [label for label in runs.enforce[principal] if label[0] == "gates"]:
            before, after = runs.none[principal][label][0].body, runs.enforce[principal][label][0].body
            ids = [item["object"]["object_id"] for item in [*before["gates"], *before["optional"]]]
            kept = [oid for oid in ids if oid in expect.full_ids]
            assert [item["object"]["object_id"] for item in [*after["gates"], *after["optional"]]] == kept
            dropped = len(ids) - len(kept)
            assert after["withheld"] == ([{"kind": "gates", "count": dropped, "reason": "not_visible"}]
                                         if dropped else []), (principal, label)


def test_enforce_formal_view_gives_the_formal_definition_blocks_and_marks_a_draft(world, runs):
    def view(key):
        return runs.enforce["a_ic"][("object", key)][0].body

    confirmed, draft, strategy = view("company.ltg"), view("company.ltg_draft"), view("strategy")
    assert (confirmed["business"]["access"], [block["id"] for block in confirmed["business"]["blocks"]]) == (
        "formal", ["alignment", "target"])
    assert confirmed["business"]["withheld"] == []
    assert (draft["business"]["blocks"], draft["business"]["withheld"]) == (
        [], [{"kind": "blocks", "count": 2, "reason": "not_formal_yet"},
             {"kind": "attributes", "count": 2, "reason": "not_formal_yet"}])  # scope、horizon 还没正式
    assert strategy["business"]["round"] is None and len(strategy["business"]["blocks"]) == 3
    company = view("company")
    assert company["records"]["latest_state"] is None and company["records"]["confirmed_review"] is None
    assert company["identity"]["delegations"] == [] and company["records"]["open_issues"] == []
    # full 的对象另带 access=full；Mission A 的依赖对端（单元乙）按 R4c 是 stub，钉定引用照列。
    mission = runs.enforce["a_ic"][("object", "ua.mission")][0].body["business"]
    assert (mission["access"], mission["withheld"]) == ("full", [])
    depends = next(item for item in mission["relations"] if item["field"] == "depends_on")["value"]
    assert [pin["object_id"] for pin in depends] == [world.made["ub.mission"]]
    # 承接人凭 R4a 读 Mission A：投影项（单元甲的 Task）他看不见，只计条数。
    held = runs.enforce["assignee"][("object", "ua.mission")][0].body["business"]
    assert held["projection"]["items"] == [] and held["withheld"] == [
        {"kind": "projection", "count": 1, "reason": "not_visible"}]


def test_a_formal_domain_grant_gives_formal_views_and_still_no_snapshots_or_events(world, runs):
    # R5 按域给 formal：单元甲不是快照的对象都是 formal 视图；快照、事件、状态、子对象仍要 full。
    grant = _grant(world, "b_ic", "formal", domain=world.domain["ua"])
    client, made = world.w.clients["b_ic"], world.made
    try:
        mission = client.get(f"/v1/world/objects/{made['ua.mission']}").json()["business"]
        assert (mission["access"], [block["id"] for block in mission["blocks"]]) == ("formal", ["definition"])
        assert mission["withheld"] == [{"kind": "blocks", "count": 2, "reason": "formal_only"}]
        task = client.get(f"/v1/world/objects/{made['ua.task']}").json()["business"]  # 无门类型：定义类块都给
        assert [block["id"] for block in task["blocks"]] == ["definition", "task_plan"]
        for path in (made["ua.snapshot"], f"{made['ua.mission']}/events", f"{made['ua.mission']}/state",
                     f"{made['ua.mission']}/children"):
            assert client.get(f"/v1/world/objects/{path}").status_code == 404, path
        listed = {item["object_id"] for item in client.get("/v1/world/objects?limit=100").json()["items"]}
        assert {made[key] for key in _unit("ua") - {"ua.snapshot"}} <= listed and made["ua.snapshot"] not in listed
    finally:
        _cmd(control.revoke_read, scope_id=world.scope, grant_id=grant)


def test_enforce_cited_by_keeps_only_citing_events_the_caller_can_see(world, runs):
    def cited_by(principal):
        events = runs.enforce[principal][("events", "ua.task")][0].body["events"]
        return [item["event_id"] for event in events if event["event_id"] == world.events["ua.task.meeting"]
                for item in event["cited_by"]]
    assert cited_by("a_ic") == []  # 引用它的那条只挂在 Task B 上
    assert cited_by("mover") == [world.events["ub.task.cites"]]


# ------------------------------------------------------------------ enforce：取上下文与公司取材（设计稿 A6）
def _layer_of(body: dict, key_id: str) -> dict:
    return next(layer for layer in body["context_pack"]["layers"] if layer["object"]["object_id"] == key_id)


def test_enforce_context_keeps_the_unit_layers_gives_the_company_layers_formal_and_says_what_was_withheld(
        world, runs):
    made = world.made
    body = runs.enforce["a_ic"][("context", "ua.pg")][0].body
    # 同单元的上层照旧；公司域的上层（Strategy、Company）只给已成为正式内容的定义类块，不带快照与事件。
    assert [layer["object"]["object_type"] for layer in body["context_pack"]["layers"]] == [
        "PeriodGoal", "LongTermGoal", "ResponsibilityUnit", "Strategy", "Company"]
    strategy = _layer_of(body, made["strategy"])
    assert {block["id"] for block in strategy["blocks"]} <= {"strategy_core", "business_logic",
                                                             "responsibility_structure"}
    assert (strategy["state"], strategy["events"]) == (None, [])
    hop = _layer_of(body, made["ua.ltg"])["hop"]  # 单元长期目标沿 goal_ref 多取一跳到公司长期目标：formal
    assert hop["object"]["object_id"] == made["company.ltg"] and [block["id"] for block in hop["blocks"]] == [
        "alignment", "target"]
    # 公司复盘只给持 R3 角色的人：IC 拿到的是缺口，写明是权限；DRI 拿得到。
    assert body["context_pack"]["carried"]["company_review"] is None
    assert {"kind": "carried", "item": "company_review", "count": 1, "reason": "role_required"} in body["plan"]["withheld"]
    assert "已确认的公司复盘因权限未取到" in body["context_pack"]["markdown"]
    assert body["coverage"]["basis"]["answered"] or "因权限未取到" in body["coverage"]["basis"]["gap"]
    dri = runs.enforce["a_dri"][("context", "ua.pg")][0].body
    assert dri["context_pack"]["carried"]["company_review"]["snapshot"]["object_id"] == made["company.review"]
    assert not [entry for entry in dri["plan"]["withheld"] if entry["kind"] == "carried"]
    # 没有读策略时同一个包里有公司复盘，没有 withheld。
    assert "withheld" not in runs.none["a_ic"][("context", "ua.pg")][0].body["plan"]


def test_enforce_context_lists_a_cross_unit_counterpart_as_a_stub_and_cuts_what_the_caller_cannot_see(world, runs):
    made = world.made
    mission = runs.enforce["a_ic"][("context", "ua.mission")][0].body
    depends = next(item for item in _layer_of(mission, made["ua.mission"])["relations"] if item["field"] == "depends_on")
    assert [(ref["object_id"], ref["title"]) for ref in depends["refs"]] == [(made["ub.mission"], "合成 Mission ub")]
    assert "《合成 Mission ub》" in mission["context_pack"]["markdown"]
    # 承接人凭 R4a 读 Mission A：上一层（单元甲的周期目标）他看不见，连同以上各层只计层数；投影项（单元甲的 Task）只计条数。
    held = runs.enforce["assignee"][("context", "ua.mission")][0].body
    assert [layer["object"]["object_id"] for layer in held["context_pack"]["layers"]] == [made["ua.mission"]]
    assert {"kind": "layers", "level": 1, "count": 5, "reason": "not_visible"} in held["plan"]["withheld"]
    assert {"kind": "projection", "level": 0, "count": 1, "reason": "not_visible"} in held["plan"]["withheld"]
    assert held["plan"]["walked"] == [] and "因权限未取到" in held["coverage"]["why"]["gap"]


def test_the_context_pack_index_lists_only_what_the_caller_was_shown(world, runs):
    from memory_service_runtime.governed import world_context_pack_index
    expect = _expect(world, world.facts, "a_ic")
    # 看得见的对象、R4c 的对端，与可见事件的主体（事件跟着主体走，整条可见，主体只给 id 与版本）
    shown_objects = {*expect.full_ids, *(world.made[key] for key in expect.formal), world.made["ub.mission"],
                     *(oid for event_id in expect.events for oid in world.facts.subjects[event_id])}
    with control._connect() as conn:
        control._begin(conn, world.scope)
        for key in ("ua.pg", "ua.mission", "ua.task", "ua.unit"):
            body = runs.enforce["a_ic"][("context", key)][0].body
            refs, = conn.execute("SELECT refs FROM gov_world_context_pack_index WHERE scope_id=%s AND context_pack_id=%s",
                                 (world.scope, body["context_pack_id"])).fetchone().values()
            assert refs == world_context_pack_index.citations(body["context_pack"]), key
            objects = {ref.split("@", 1)[0] for ref in refs if not ref.startswith("event:")}
            events = {ref.removeprefix("event:") for ref in refs if ref.startswith("event:")}
            # 公司域 formal 的上层带着让它成为正式内容的那条门事件（表头的生命周期），只有事件 id
            formal_events = {part["object"]["lifecycle"]["event_id"] for layer in body["context_pack"]["layers"]
                             for part in (layer, layer["hop"]) if part and part["object"]["lifecycle"]
                             and part["object"]["object_id"] not in expect.full_ids}
            assert objects <= shown_objects and events <= expect.events | formal_events, (
                key, objects - shown_objects, events - expect.events - formal_events)


def test_enforce_company_context_reads_only_visible_objects_and_counts_what_formal_withholds(world, runs):
    for principal in PRINCIPALS:
        expect = _expect(world, world.facts, principal)
        body = runs.enforce[principal][("company",)][0].body
        materials = {item["object_id"]: item for item in body["context_pack"]["materials"]}
        assert set(materials) == {oid for oid in expect.listed(world.made)
                                  if oid not in {world.made[key] for key in SNAPSHOTS}}, principal
        assert body["retrieval"]["inventory_range"] == "visible" and body["retrieval"]["inventory_complete"]
        withheld = {gap["ref"].split("@", 1)[0]: gap for gap in body["gaps"] if gap["reason"] == "access_withheld"}
        for oid, item in materials.items():
            formal = item["access"] == "formal"
            assert formal == (oid not in expect.full_ids), (principal, oid)
            if formal:
                assert item["events"] == [] and item["latest_state"] is None and withheld[oid]["withheld_count"] >= 0
        assert set(withheld) == {oid for oid, item in materials.items() if item["access"] == "formal"}, principal
    assert "inventory_range" not in runs.none["a_ic"][("company",)][0].body["retrieval"]


def test_enforce_company_context_ranks_only_by_text_the_caller_can_read(world, runs):
    """排序只按调用者读得到的文字打分，不然排序本身就漏出文字：问题是草稿公司长期目标块里的金丝雀，ceo 把它排第一；a_ic
    对公司域只到 formal，草稿还没有正式内容，他只看得到标题，不因这段文字把它排上来。已确认的那个他看得到正式块，排第一。"""
    def ranked(principal: str, key: str) -> list[str]:
        canary = next(record["canary"] for record in world.canaries
                      if record["object"] == key and record["kind"] == "formal_block")
        response = world.w.clients[principal].post("/v1/world/company-context", json={
            "question": canary, "object_limit": 100, "max_chars": 200000})
        assert response.status_code == 200, response.text
        return [item["object_id"] for item in response.json()["context_pack"]["materials"]]

    draft = world.made["company.ltg_draft"]
    assert ranked("ceo", "company.ltg_draft")[0] == draft
    seen = ranked("a_ic", "company.ltg_draft")
    assert draft in seen and seen[0] != draft
    assert ranked("a_ic", "company.ltg")[0] == world.made["company.ltg"]


def test_a_read_by_a_caller_holding_a_grant_logs_one_governed_read_line_with_ids_and_counts(world, runs):
    for label, pages in runs.enforce["svc"].items():
        if pages[0].status == 403:  # 应用入口要本人：Agent 在开读之前就被拒
            continue
        lines = [entry for page in pages for entry in page.logs if entry["event"] == "governed_read"]
        assert len(lines) == len(pages), label
        for line in lines:
            assert (line["principal_id"], line["reader"], line["grant_ids"], line["mode"]) == (
                world.pid["svc"], None, [world.svc_grant], "enforce"), label
            assert isinstance(line["objects"], int) and isinstance(line["events"], int)
            assert not _canaries(world, json.dumps(line, ensure_ascii=False))
    for principal in ("a_ic", "ceo"):  # 不持读授权的：不记
        assert not [entry for pages in runs.enforce[principal].values() for page in pages for entry in page.logs
                    if entry["event"] == "governed_read"], principal
    assert not [entry for pages in runs.none["svc"].values() for page in pages for entry in page.logs]


# ------------------------------------------------------------------ shadow 记下的等于 enforce 拦下的
def test_what_shadow_logs_as_denied_hidden_or_downgraded_is_what_enforce_does(world, runs):
    for principal in PRINCIPALS:
        for label, pages in runs.none[principal].items():
            shadowed, enforced = runs.shadow[principal][label], runs.enforce[principal][label]
            logged = [entry for page in shadowed for entry in _policy_logs(page)]
            assert all(entry["mode"] == "shadow" and entry["principal_id"] == world.pid[principal] for entry in logged)
            denied = {item for entry in logged for item in entry["denied"]}
            would_404 = pages[0].status == 200 and enforced[0].status == 404
            assert bool(denied) == would_404, (principal, label, denied, enforced[0].status)
            if would_404:
                continue
            hidden = defaultdict(set)
            for entry in logged:
                for kind, ids in entry["hidden"].items():
                    hidden[kind].update(ids)
            if label[0] in ("list", "list.unit"):
                assert hidden["objects"] == set(_ids(pages)) - set(_ids(enforced)), (principal, label)
            elif label[0].startswith("search"):
                assert hidden["events"] == set(_ids(pages, field_name="event_id")) - set(
                    _ids(enforced, field_name="event_id")), (principal, label)
            elif label[0] == "children":
                assert hidden["children"] == set(_ids(pages, "children")) - set(_ids(enforced, "children"))
            elif label[0] == "gates":
                def gate_ids(answer):
                    return {item["object"]["object_id"] for item in [*answer.body["gates"], *answer.body["optional"]]}
                assert hidden["gates"] == gate_ids(pages[0]) - gate_ids(enforced[0]), (principal, label)
            elif label[0] == "company":
                def material_ids(answer):
                    return {item["object_id"] for item in answer.body["context_pack"]["materials"]}
                # shadow 的列表里记下的（快照在材料里本来就不列）
                assert hidden["objects"] - {world.made[key] for key in SNAPSHOTS} == material_ids(
                    pages[0]) - material_ids(enforced[0]), (principal, label)
            downgraded = {item for entry in logged for item in entry["downgraded"]}
            if label[0] in ("context", "company"):  # 取上下文、公司取材：shadow 照算的降级与扣下，正是 enforce 做的
                enforced_logs = [entry for page in enforced for entry in _policy_logs(page)]
                assert downgraded == {item for entry in enforced_logs for item in entry["downgraded"]}, (principal, label)
                assert [entry["withheld"] for entry in logged] == [entry["withheld"] for entry in enforced_logs], (
                    principal, label)
                continue
            formal = {page.body["object_id"] for page in enforced
                      if label[0] == "object" and page.body.get("business", {}).get("access") == "formal"}
            assert downgraded == formal, (principal, label)
            # enforce 记的同一行：mode 换成 enforce，拒绝与降级照记（列表、检索在 SQL 里筛掉的不在其中）。
            for entry in [entry for page in enforced for entry in _policy_logs(page)]:
                assert entry["mode"] == "enforce" and set(entry["downgraded"]) == formal


# ------------------------------------------------------------------ MCP 读工具：经同一个 HTTP 面，不另判
def test_every_mcp_read_tool_on_a_covered_route_forwards_the_enforced_answer(world, runs, tmp_path):
    pytest.importorskip("mcp")
    import anyio
    import httpx
    from memory_service_app.main import app
    from tests.test_read_isolation_routes import mcp_reads
    from world_mcp.server import Face, RunLog, WorldTools

    tools = {name: entry for name, entry in mcp_reads().items() if (entry[0], entry[1]) in COVERED}
    assert set(tools) >= {"world_get_object", "world_get_state", "world_get_events", "world_list_objects",
                          "world_find_events", "world_pending_gates", "world_get_action_receipt", "world_app_get_task",
                          "world_get_context", "world_get_company_context", "world_app_prepare_task_change",
                          "world_app_verify_task_change", "world_app_verify_personal_action"}
    posts = {"/v1/world/objects/{object_id}/context": "context", "/v1/world/company-context": "company",
             **{path: post for post, path in TASK_PATHS.items()}}

    def arguments(principal: str, template: str) -> list[tuple[dict, tuple]]:
        if template in posts:  # 读式 POST：路径参数加请求体，同 HTTP 那一批
            return [({**({"object_id": world.made[label[1]]} if label[0] == "context" else {}), **body}, label)
                    for label, _, _, body in _requests(world, principal) if label[0] == posts[template]]
        if "{object_id}" in template:
            route = next(route for route, suffix in OBJECT_ROUTES.items() if template.endswith(f"{{object_id}}{suffix}")
                         and (suffix or template.endswith("{object_id}")))
            return [({"object_id": oid}, (route, key)) for key, oid in world.made.items()]
        if "{receipt_id}" in template:
            return [({"receipt_id": receipt}, ("receipt", key)) for key, receipt in world.receipts.items()]
        if "{task_id}" in template:
            return [({"task_id": world.made[key]}, ("task", key)) for key in ("ua.task", "ub.task")]
        if template.endswith("/gates/pending"):
            return [({"principal": world.pid["ceo"]}, ("gates", "ceo"))]
        if template == "/v1/world/objects":
            return [({"limit": 7}, ("list",))]
        return [({"limit": 25}, ("search",))]

    async def call_all():
        leaks, mismatched = [], []
        for principal in PRINCIPALS:
            expect = _expect(world, world.facts, principal)
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://world.test",
                                         headers={"Authorization": f"Bearer {world.tokens[principal]}"}) as http:
                face = Face("world/0.3", {}, tools, None, None, "")
                worker = WorldTools(http, RunLog(tmp_path, face), face)
                for name, (_, template, _) in tools.items():
                    for args, label in arguments(principal, template):
                        response = await worker.read(name, args)
                        leaks.extend((principal, name, canary) for canary in _canaries(world, response.text)
                                     - expect.canaries)
                        first = runs.enforce[principal][label][0]
                        if label[0] in {"context", "company", *TASK_POSTS}:  # 每次新生成的包 id 与时刻之外逐项相同
                            same = (response.status_code, _stable(response.json())) == (first.status, _stable(first.body))
                        else:
                            same = (response.status_code, response.text) == (first.status, first.text) or label[0] == "task"
                        if not same:
                            mismatched.append((principal, name, label))
        return leaks, mismatched

    leaks, mismatched = anyio.run(call_all)
    assert leaks == [] and mismatched == []


# ------------------------------------------------------------------ 撤权栅栏与回退
def test_revoking_a_grant_or_an_assignment_makes_the_next_read_a_not_found(world, runs, tmp_path_factory):
    mission = world.made["ua.mission"]

    def status(principal: str) -> int:
        return world.w.clients[principal].get(f"/v1/world/objects/{mission}/events").status_code

    assert status("b_ic") == 404
    grant = _grant(world, "b_ic", "full", object=mission)
    assert status("b_ic") == 200
    _cmd(control.revoke_read, scope_id=world.scope, grant_id=grant)
    assert status("b_ic") == 404

    assert status("mover") == 200
    scope, person = world.scope, world.pid["mover"]
    with control._connect() as conn:  # 撤指派：只撤单元甲那一条，mover 仍在单元乙，所以是 404 而不是 403
        control._begin(conn, scope)
        control._require_scope(conn, scope, lock=True)
        rows = conn.execute("SELECT assignment_id, valid_to FROM gov_role_assignments WHERE scope_id=%s"
                            " AND principal_id=%s AND domain_id=%s AND active",
                            (scope, person, world.domain["ua"])).fetchall()
        conn.execute("UPDATE gov_role_assignments SET valid_to=clock_timestamp()-interval '1 second'"
                     " WHERE scope_id=%s AND assignment_id = ANY(%s)", (scope, [row["assignment_id"] for row in rows]))
        control._advance_epoch(conn, scope)
    try:
        assert status("mover") == 404
        assert world.w.clients["mover"].get(f"/v1/world/objects/{world.made['ub.mission']}/events").status_code == 200
    finally:
        with control._connect() as conn:
            control._begin(conn, scope)
            control._require_scope(conn, scope, lock=True)
            for row in rows:
                conn.execute("UPDATE gov_role_assignments SET valid_to=%s WHERE scope_id=%s AND assignment_id=%s",
                             (row["valid_to"], scope, row["assignment_id"]))
            control._advance_epoch(conn, scope)
    assert status("mover") == 200


def test_cross_unit_reference_none_counts_the_counterpart_instead_of_listing_it(world, runs, tmp_path_factory):
    _install(world, tmp_path_factory, "enforce", cross_unit_reference={"level": "none", "show_title": True})
    try:
        mission = world.w.clients["a_ic"].get(f"/v1/world/objects/{world.made['ua.mission']}").json()["business"]
        assert next(item for item in mission["relations"] if item["field"] == "depends_on")["value"] == []
        assert mission["withheld"] == [{"kind": "relations", "count": 1, "reason": "not_visible"}]
        target = world.w.clients["b_ic"].get(f"/v1/world/objects/{world.made['ub.mission']}").json()["business"]
        assert target["referenced_by"] == []
        assert target["withheld"] == [{"kind": "referenced_by", "count": 1, "reason": "not_visible"}]
    finally:
        _install(world, tmp_path_factory, "enforce")


def test_rolling_back_to_shadow_restores_every_answer(world, runs, tmp_path_factory):
    _install(world, tmp_path_factory, "shadow")
    try:
        for principal in ("a_ic", "assignee", "designee"):
            client = world.w.clients[principal]
            for key, oid in world.made.items():
                for route, suffix in OBJECT_ROUTES.items():
                    response = client.get(f"/v1/world/objects/{oid}{suffix}")
                    first = runs.none[principal][(route, key)][0]
                    assert (response.status_code, response.text) == (first.status, first.text), (principal, route, key)
    finally:
        _install(world, tmp_path_factory, "enforce")


# ------------------------------------------------------------------ 代读（R6，X-World-Reader）
def _read_as_grant(world) -> str:
    return str(_cmd(control.grant_read, scope_id=world.scope, principal_id=world.pid["svc"], level="full", read_as=True,
                    valid_until=_moment(days=1), scope_wide=True, domain_id=None, object_id=None)["grant_id"])


def test_reading_as_a_person_answers_what_that_person_sees_and_logs_both_principals(world, runs):
    grant = _read_as_grant(world)
    logs: list[dict] = []
    original = observability.log

    def capture(event: str, **fields) -> None:
        if event in ("governed_read_policy", "governed_read"):
            logs.append({"event": event, **fields})
        original(event, **fields)
    patch = pytest.MonkeyPatch()
    patch.setattr(observability, "log", capture)
    try:
        answers = _run(world, logs, principals=("svc",), headers={"svc": {"X-World-Reader": world.pid["a_ic"]}})["svc"]
    finally:
        patch.undo()
        _cmd(control.revoke_read, scope_id=world.scope, grant_id=grant)
    expect, own = _expect(world, world.facts, "a_ic"), runs.enforce["a_ic"]
    for label, pages in answers.items():
        assert not {canary for page in pages for canary in _canaries(world, page.text)} - expect.canaries, label
        if label[0] in ("app.prepare", "app.verify", "personal.verify"):  # 应用入口要本人：Agent 照旧 403
            assert pages[0].status == 403, label
            continue
        if label == ("gates", "self"):  # Agent 要写明替谁看
            continue
        mine = own[label]
        if label[0] == "context" and pages[0].status == 200:
            ours = pages[0].body
            assert ours["plan"].pop("read_as") == world.pid["a_ic"]  # 包按调用者落表，被代的人记在检索计划里
            assert _stable(ours) == _stable(mine[0].body), label
        elif label[0] in ("tw.prepare", "tw.verify"):  # 卡片另按调用者自己的写权判（Agent 没有写权），只比答没答
            assert pages[0].status == mine[0].status, label
        else:  # 翻页的游标绑定调用者，不比
            def unbound(page):
                status, body = _comparable(label, page)
                return status, {key: value for key, value in body.items() if key != "next_cursor"}
            assert [unbound(page) for page in pages] == [unbound(page) for page in mine], label
        lines = [entry for page in pages for entry in page.logs if entry["event"] == "governed_read"]
        assert lines and all((line["principal_id"], line["reader"]) == (world.pid["svc"], world.pid["a_ic"])
                             and grant in line["grant_ids"] for line in lines), label


def test_the_reader_header_needs_a_read_as_grant_a_person_and_a_read_route(world, runs):
    a_ic = world.pid["a_ic"]
    mission = f"/v1/world/objects/{world.made['ua.mission']}"
    # 没有 read_as 授权（svc 的 scope 级 full 授权不带 read_as）：403
    assert world.w.clients["svc"].get(mission, headers={"X-World-Reader": a_ic}).status_code == 403
    assert world.w.clients["a_dri"].get(mission, headers={"X-World-Reader": a_ic}).status_code == 403
    grant = _read_as_grant(world)
    try:
        client = world.w.clients["svc"]
        assert client.get(mission, headers={"X-World-Reader": a_ic}).status_code == 200
        assert client.get(f"/v1/world/objects/{world.made['ub.mission']}",
                          headers={"X-World-Reader": a_ic}).status_code == 404
        # 被代的要是本 scope 有生效指派的人：Agent 自己、不存在的人都是 403
        for reader in (world.pid["svc"], str(uuid4())):
            assert client.get(mission, headers={"X-World-Reader": reader}).status_code == 403, reader
        # 写入口与不经读策略的读：422；值不是 UUID：422
        body = world.w.body("world_record_event", params={
            "category": "meeting", "subject_refs": [world.w.ref(world.made["ua.task"])], "occurred_at": _moment(),
            "content": {"text": "代读头不是写入的通道"}})
        for response in (client.post("/v1/actions/prepare", json=body, headers={"X-World-Reader": a_ic}),
                         client.post("/v1/actions", json=body, headers={"X-World-Reader": a_ic}),
                         client.get("/v1/world/roster", headers={"X-World-Reader": a_ic}),
                         client.get(mission, headers={"X-World-Reader": "not-a-uuid"})):
            assert (response.status_code, response.json()["error"]["code"]) == (422, "INVALID_REQUEST"), response.text
    finally:
        _cmd(control.revoke_read, scope_id=world.scope, grant_id=grant)
    assert world.w.clients["svc"].get(mission, headers={"X-World-Reader": a_ic}).status_code == 403


# ------------------------------------------------------------------ 写入口：看不见的对象答不存在
def test_a_refused_write_on_an_object_the_caller_cannot_see_answers_like_a_missing_object(world, runs):
    def revise(who: str, oid: str, revision_id: str | None = None, version: int | None = None):
        if revision_id is None:
            business = world.w.read(oid)["business"]
            revision_id, version = business["revision_id"], business["object_version"]
        return world.w.send(who, world.w.body("world_revise_object", target={
            "object_id": oid, "revision_id": revision_id, "expected_version": version},
            params={"payload": {"title": "改名（合成）"}}))

    missing = revise("b_ic", str(uuid4()), str(uuid4()), 1)
    assert missing.status_code == 404
    invisible = revise("b_ic", world.made["ua.mission"])  # 单元乙的人改单元甲的 Mission：看不见，同不存在
    assert (invisible.status_code, invisible.text) == (404, missing.text)
    seen = revise("a_ic", world.made["company.ltg"])  # 公司域的 formal 对象看得见，没有写权仍是 403
    assert seen.status_code == 403, seen.text


# ------------------------------------------------------------------ 以下改动世界，放在最后
def test_formal_reads_only_what_has_become_formal_even_with_an_explicit_version(world, runs):
    draft = world.made["company.ltg_draft"]
    world.w.act("ceo", "world_revise_object", draft, {"payload": {"title": "合成公司长期目标（草稿二）"}})
    client = world.w.clients["a_ic"]
    assert client.get(f"/v1/world/objects/{draft}?version=1").status_code == 404  # 草稿的旧修订：formal 看不到
    latest = client.get(f"/v1/world/objects/{draft}").json()["business"]
    assert (latest["version"], latest["access"], latest["blocks"]) == (2, "formal", [])
    assert latest["attributes"]["horizon"] is None and latest["attributes"]["scope"] is None  # 还没正式：只给表头
    assert client.get(f"/v1/world/objects/{draft}?version=2").json() == client.get(f"/v1/world/objects/{draft}").json()
    assert world.w.clients["ceo"].get(f"/v1/world/objects/{draft}?version=1").status_code == 200
    confirmed = client.get(f"/v1/world/objects/{world.made['company.ltg']}").json()["business"]
    assert confirmed["attributes"]["horizon"] == "2030"  # 已正式的正式属性照给


def test_the_late_flag_of_a_searched_event_counts_only_events_the_caller_can_see(world, runs):
    made, w = world.made, world.w
    probe = f"LATE-PROBE-{uuid4().hex[:8]}"
    for subjects, seconds, text in (([made["ub.activity"]], 5, f"{probe} 只在单元乙"),
                                    ([made["ua.activity"], made["ub.activity"]], 20, f"{probe} 两个单元")):
        w.act("ceo", "world_record_event", params={
            "category": "meeting", "subject_refs": [w.ref(oid) for oid in subjects],
            "occurred_at": _moment(seconds=-seconds), "content": {"text": text}})

    def late(principal: str) -> dict[str, bool]:
        items = w.clients[principal].get(f"/v1/world/events?q={probe}").json()["items"]
        return {item["content"]["text"].removeprefix(probe + " "): item["late"] for item in items}
    assert late("ceo") == {"只在单元乙": False, "两个单元": True}  # 晚记：单元乙那条先记、发生在后
    assert late("a_ic") == {"两个单元": False}  # 让它晚记的那条他看不见


def test_a_write_that_references_an_object_or_event_the_caller_cannot_see_is_refused_like_a_missing_one(world, runs):
    w, made = world.w, world.made

    def record(refs: list[str], cites: list[str] = ()):
        return w.attempt("b_ic", "world_record_event", params={
            "category": "meeting", "subject_refs": refs, "occurred_at": _moment(),
            "content": {"text": "引用看不见的对象（合成数据）", "refs": list(cites)}})
    own = w.ref(made["ub.task"])
    missing = record([own, f"{uuid4()}@1"])
    assert missing.status_code == 422, missing.text
    hidden = record([own, w.ref(made["ua.task"])])  # 单元甲的 Task：b_ic 看不见，答复同不存在
    assert (hidden.status_code, hidden.text) == (422, missing.text)
    no_event = record([own], [f"event:{uuid4()}"])
    assert no_event.status_code == 422, no_event.text
    hidden_event = record([own], [f"event:{world.events['ua.task.meeting']}"])
    assert (hidden_event.status_code, hidden_event.text) == (422, no_event.text)
    relate = w.attempt("b_dri", "world_relate", made["ub.mission"], {"field": "depends_on",
                                                                     "refs": [w.ref(made["ua.mission"])]})
    assert (relate.status_code, relate.text) == (422, missing.text)
    # 正文里写着看不见的对象 id 不算引用：照常记得上。
    assert record([own], []).status_code in (200, 201)
    seen = w.attempt("b_ic", "world_record_event", params={
        "category": "meeting", "subject_refs": [own], "occurred_at": _moment(),
        "content": {"text": f"提到 {made['ua.task']}（合成数据）"}})
    assert seen.status_code in (200, 201), seen.text


def test_below_full_every_read_surface_shows_the_formal_revision_not_a_later_activity_revision(world, runs):
    w, made, client = world.w, world.made, world.w.clients["a_ic"]
    canary = f"CANARY-company.ltg-external-{uuid4().hex[:8]}"
    w.act("ceo", "world_revise_object", made["company.ltg"], {"payload": {"external_refs": [
        {"system": "canary-system", "id": canary}]}})
    formal = client.get(f"/v1/world/objects/{made['company.ltg']}").json()["business"]  # formal 视图：读正式内容指针那一修订
    assert formal["access"] == "formal" and formal["attributes"]["external_refs"] is None
    listed = client.get("/v1/world/objects?limit=100")
    item = next(item for item in listed.json()["items"] if item["object_id"] == made["company.ltg"])
    assert (item["version"], item["revision_id"], item["external_refs"]) == (
        formal["version"], formal["revision_id"], []) and canary not in listed.text
    by_ref = client.get("/v1/world/objects?limit=100&external_system=canary-system").json()["items"]
    assert by_ref == []  # 活动属性 formal 级看不到，也不能拿来筛
    assert [entry["object_id"] for entry in world.w.clients["ceo"].get(
        "/v1/world/objects?limit=100&external_system=canary-system").json()["items"]] == [made["company.ltg"]]
    company = client.post("/v1/world/company-context", json={"question": "合成 进展", "object_limit": 100,
                                                            "max_chars": 200000})
    material = next(item for item in company.json()["context_pack"]["materials"]
                    if item["object_id"] == made["company.ltg"])
    assert material["version"] == formal["version"] and canary not in company.text
    context = client.post(f"/v1/world/objects/{made['ua.ltg']}/context", json={"question": "为什么做"})
    hop = next(layer["hop"] for layer in context.json()["context_pack"]["layers"] if layer["hop"])
    assert hop["object"]["version"] == formal["version"] and canary not in context.text
    assert canary not in client.get(f"/v1/world/objects/{made['company.ltg']}").text


def test_a_cross_unit_counterpart_carries_only_the_title_of_its_formal_revision(world, runs):
    w, made = world.w, world.made
    draft = w.act("b_dri", "world_create_object", params={
        "domain_id": world.domain["ub"], "object_type": "Mission", "payload": {
            "blocks": {}, "title": "单元乙的草稿 Mission（合成）", "goal_ref": w.ref(made["ub.pg"])}})["object_id"]
    w.act("ceo", "world_relate", made["ua.mission"], {"field": "depends_on", "refs": [
        w.ref(made["ub.mission"]), w.ref(draft)]})
    mission = w.clients["a_ic"].get(f"/v1/world/objects/{made['ua.mission']}").json()["business"]
    depends = next(item for item in mission["relations"] if item["field"] == "depends_on")["value"]
    assert [(pin["object_id"], pin.get("title")) for pin in depends] == [
        (made["ub.mission"], "合成 Mission ub"), (draft, None)]  # 没有正式内容的对端不给标题
    context = w.clients["a_ic"].post(f"/v1/world/objects/{made['ua.mission']}/context", json={"question": "依赖谁"})
    assert "单元乙的草稿 Mission" not in context.text


def test_expected_versions_naming_an_object_the_caller_cannot_see_answer_like_a_missing_object(world, runs):
    w, made = world.w, world.made
    hidden = made["ua.task"]
    version = w.read(hidden)["business"]["object_version"]

    def commit(object_id: str, expected: int):
        body = w.body("world_record_event", params={
            "category": "meeting", "subject_refs": [w.ref(made["ub.task"])], "occurred_at": _moment(),
            "content": {"text": "期望版本里放别的单元的对象（合成数据）"}})
        return w.clients["b_ic"].post("/v1/actions", json={
            **body, "expected_versions": [{"object_id": object_id, "expected_version": expected}]})
    missing = commit(str(uuid4()), 1)
    assert missing.status_code == 404, missing.text
    for expected in (version, version + 1):  # 版本对与不对，答复都同不存在：试不出版本号
        answer = commit(hidden, expected)
        assert (answer.status_code, answer.text) == (404, missing.text), expected


def test_an_external_reference_conflict_does_not_name_an_object_the_caller_cannot_see(world, runs):
    w, made = world.w, world.made
    system, code = "conflict-system", f"X-{uuid4().hex[:8]}"
    w.act("ceo", "world_revise_object", made["ua.task"], {"payload": {"external_refs": [{"system": system, "id": code}]}})
    clash = w.attempt("b_ic", "world_revise_object", made["ub.task"], {"payload": {"external_refs": [
        {"system": system, "id": code}]}})
    assert clash.status_code == 409 and clash.json()["error"]["code"] == "INVALID_STATE", clash.text
    assert made["ua.task"] not in clash.text
    seen = w.attempt("ceo", "world_revise_object", made["ub.task"], {"payload": {"external_refs": [
        {"system": system, "id": code}]}})
    assert made["ua.task"] in seen.text  # 看得见的照旧写出是哪个对象


def test_only_the_latest_snapshot_or_the_one_holding_an_open_issue_counts_as_seen_through_its_subject(world, runs):
    w, made = world.w, world.made
    older = w.act("a_ic", "world_refresh_state", params={"payload": {
        "subject_ref": w.ref(made["ua.mission"]), "title": "合成 Mission ua 旧周检", "as_of": _moment(minutes=-20),
        "payload_type": "execution_state", "source_event_refs": [f"event:{world.events['ua.task.meeting']}"],
        "blocks": {"current_state": {"text": "合成的旧状态"}}}})
    latest = w.act("a_ic", "world_refresh_state", params={"payload": {
        "subject_ref": w.ref(made["ua.mission"]), "title": "合成 Mission ua 新周检", "as_of": _moment(minutes=-10),
        "payload_type": "execution_state", "source_event_refs": [f"event:{world.events['ua.task.meeting']}"],
        "blocks": {"current_state": {"text": "合成的新状态"}}}})

    def cite(ref: str):  # 承接人凭 R4a 读 Mission A：在以它为主体的外部事件里引用一条快照
        return w.attempt("assignee", "world_record_event", params={
            "category": "meeting", "subject_refs": [w.ref(made["ua.mission"])], "occurred_at": _moment(),
            "content": {"text": "引用快照（合成数据）", "refs": [ref]}})
    missing = cite(f"{uuid4()}@1")
    assert missing.status_code == 422
    assert (cite(older["ref"]).status_code, cite(older["ref"]).text) == (422, missing.text)  # 历史快照：同不存在
    assert cite(latest["ref"]).status_code in (200, 201)  # 主体的最新快照
    assert cite(world.refs["ua.snapshot"]).status_code in (200, 201)  # 他承接的问题所在的那条快照


def test_an_external_reference_held_by_an_object_seen_only_in_formal_is_not_named_either(world, runs):
    w, made = world.w, world.made
    system, code = "formal-conflict-system", f"F-{uuid4().hex[:8]}"
    w.act("ceo", "world_revise_object", made["company.ltg"], {"payload": {"external_refs": [
        {"system": system, "id": code}]}})
    clash = w.attempt("a_ic", "world_revise_object", made["ua.task"], {"payload": {"external_refs": [
        {"system": system, "id": code}]}})  # 公司长期目标对 a_ic 只到 formal：外部引用是活动属性，他看不到
    assert clash.status_code == 409 and made["company.ltg"] not in clash.text, clash.text
    seen = w.attempt("ceo", "world_revise_object", made["ua.task"], {"payload": {"external_refs": [
        {"system": system, "id": code}]}})
    assert seen.status_code == 409 and made["company.ltg"] in seen.text  # 能 full 读的照旧写出是哪个对象


def test_an_issue_is_owned_and_disposed_through_an_earlier_snapshot_that_still_carries_it(world, runs):
    w, made = world.w, world.made
    mission, issue_id = made["ua.mission"], f"iss-later-{uuid4().hex[:6]}"

    def snapshot(minutes: int, blocks: dict) -> dict:
        return w.act("a_ic", "world_refresh_state", params={"payload": {
            "subject_ref": w.ref(mission), "title": "合成 Mission ua 周检", "as_of": _moment(minutes=-minutes),
            "payload_type": "execution_state", "source_event_refs": [f"event:{world.events['ua.task.meeting']}"],
            "blocks": {"current_state": {"text": "合成的状态"}, **blocks}}})

    def issue(text: str) -> dict:
        return {"issues": {"text": "合成的问题块", "components": [{
            "id": issue_id, "type": "issue", "text": text, "attributes": {"core_question": "合成的核心判断问题"}}]}}
    plain = snapshot(8, {})  # 不带任何问题的历史快照
    earlier = snapshot(6, issue("合成的问题，第一版"))
    old_ref = f"{earlier['ref']}#issues/{issue_id}"
    w.act("a_ic", "world_raise_issue", params={"issue_ref": old_ref})
    w.act("a_ic", "world_route_issue", params={"issue_ref": old_ref, "to_principal_id": world.pid["assignee"]})
    snapshot(4, issue("合成的问题，第二版"))  # 问题组件被更新的快照带下去：open_issues 给的是这一条
    snapshot(2, {})  # 最新快照不带这个问题
    # 承接人凭 R4a 读 Mission A，用路由时钉的那条较早的快照承接、处置。
    owned = w.attempt("assignee", "world_own_issue", params={"issue_ref": old_ref})
    assert owned.status_code in (200, 201), owned.text
    disposed = w.attempt("assignee", "world_dispose_issue", params={
        "issue_ref": old_ref, "disposition": "no_action_close", "content": {"text": "合成的处置理由"}})
    assert disposed.status_code in (200, 201), disposed.text

    def cite(ref: str):
        return w.attempt("assignee", "world_record_event", params={
            "category": "meeting", "subject_refs": [w.ref(mission)], "occurred_at": _moment(),
            "content": {"text": "引用快照（合成数据）", "refs": [ref]}})
    missing = cite(f"{uuid4()}@1")
    assert missing.status_code == 422
    for stale in (plain["ref"], earlier["ref"]):  # 不带还没处置的问题的历史快照（处置之后 earlier 也是）：同不存在
        answer = cite(stale)
        assert (answer.status_code, answer.text) == (422, missing.text), stale


def test_a_snapshot_let_through_for_an_open_issue_only_takes_whole_or_that_issue_references(world, runs):
    w, made = world.w, world.made
    mission, tag = made["ua.mission"], uuid4().hex[:6]
    open_issue, closed_issue, progress = f"issue-1-{tag}", f"issue-2-{tag}", f"p-{tag}"

    def snapshot(seconds: int, blocks: dict) -> dict:
        return w.act("a_ic", "world_refresh_state", params={"payload": {
            "subject_ref": w.ref(mission), "title": "合成 Mission ua 周检", "as_of": _moment(seconds=-seconds),
            "payload_type": "execution_state", "source_event_refs": [f"event:{world.events['ua.task.meeting']}"],
            "blocks": {"current_state": {"text": "合成的状态"}, **blocks}}})

    def issue(component: str) -> dict:
        return {"id": component, "type": "issue", "text": f"合成的问题 {component}",
                "attributes": {"core_question": "合成的核心判断问题"}}
    old = snapshot(90, {"progress": {"text": "合成的进展", "components": [
        {"id": progress, "type": "progress_item", "text": "合成的旧进展"}]},
        "issues": {"text": "合成的问题块", "components": [issue(open_issue), issue(closed_issue)]}})
    latest = snapshot(30, {"progress": {"text": "合成的新进展", "components": [
        {"id": progress, "type": "progress_item", "text": "合成的新进展"}]}})  # 主体的最新快照，不带问题
    for component in (open_issue, closed_issue):
        ref = f"{old['ref']}#issues/{component}"
        w.act("a_ic", "world_raise_issue", params={"issue_ref": ref})
        w.act("a_ic", "world_route_issue", params={"issue_ref": ref, "to_principal_id": world.pid["assignee"]})
    closed = f"{old['ref']}#issues/{closed_issue}"
    w.act("assignee", "world_own_issue", params={"issue_ref": closed})
    w.act("assignee", "world_dispose_issue", params={
        "issue_ref": closed, "disposition": "no_action_close", "content": {"text": "合成的处置理由"}})

    def cite(ref: str):  # 承接人凭 R4a 读 Mission A，对快照所在的域是 none
        return w.attempt("assignee", "world_record_event", params={
            "category": "meeting", "subject_refs": [w.ref(mission)], "occurred_at": _moment(),
            "content": {"text": "引用快照（合成数据）", "refs": [ref]}})
    missing = cite(f"{uuid4()}@1")
    assert missing.status_code == 422
    assert cite(old["ref"]).status_code in (200, 201)  # 整条快照
    assert cite(f"{old['ref']}#issues/{open_issue}").status_code in (200, 201)  # 它带着的还没处置的那个问题
    for probe in (f"{old['ref']}#progress/{progress}",  # 存在的别的组件
                  closed,  # 存在、但已处置的问题组件
                  f"{old['ref']}#progress/p-absent-{tag}"):  # 不存在的组件
        answer = cite(probe)
        assert (answer.status_code, answer.text) == (422, missing.text), probe
    assert cite(f"{latest['ref']}#progress/{progress}").status_code in (200, 201)  # 最新快照照常
