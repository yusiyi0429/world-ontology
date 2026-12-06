"""只读凭证（#161 R2）：判定在鉴权上下文里，每个写入口在判权与幂等重放之前拒绝，读与取上下文放行。

不连库：db.transaction 换成直接给出鉴权上下文的假件，写入口背后的函数换成记账的桩，只看请求停在了哪一步。
真实库上的拒绝、重放与业务表不变，见 test_read_only_credential_db.py。
"""
from __future__ import annotations

import base64
from contextlib import contextmanager
from dataclasses import replace
from uuid import uuid4

from fastapi.testclient import TestClient
import pytest

from memory_service_runtime.governed import db, evidence, readers, routes, service, world_read_policy
from memory_service_runtime.governed.errors import GovernedError
from memory_service_runtime.governed.models import ActionRequest

READ = db.AuthContext("scope", "tenant", "company", "principal", "agent", 1, [], "read", None)
FULL = replace(READ, access_level="full")
NOW = "2026-10-14T12:00:00+08:00"
ACTION = {"action_type": "create_object", "target": None, "expected_versions": [],
          "idempotency_key": "read-only-credential-test", "reason": "只读凭证不能写入",
          "params": {"object_type": "CompanyOutcome", "domain_id": str(uuid4()), "payload": {"title": "目标"}}}
EVIDENCE = {"domain_id": str(uuid4()), "title": "证据", "content_base64": base64.b64encode(b"bytes").decode(),
            "media_type": "text/plain", "idempotency_key": "read-only-evidence-key"}
CONTEXT = {"object_ids": [str(uuid4())], "valid_at": NOW, "known_at": NOW}
# readers.whoami 给只读凭证的答案（形状同真实实现，路由按 WhoAmI 校验）。
WHOAMI = {"principal": {"principal_id": str(uuid4()), "display_name": "只读助手", "principal_type": "agent"},
          "credential": {"access_level": "read", "expires_at": None, "last_used_at": NOW, "last_used_client": "world-mcp"},
          "scope": {"scope_id": str(uuid4()), "tenant_id": "tenant", "company_id": "company", "company_name": None},
          "assignments": [{"domain_id": str(uuid4()), "domain_name": "增长", "role": "AGENT", "valid_to": None}],
          "service": {"version": "0.12.6", "build": None}}

# 本应用全部非 GET 的操作，按 #161 分两类；新加一个写入口而不归类，下面的用例就失败。
REFUSED = {"/v1/actions", "/v1/actions/prepare", "/v1/evidence-assets",
           "/v1/task-writeback/actions", "/v1/world-app/task-changes/actions",
           "/v1/world-app/personal-actions/prepare", "/v1/world-app/personal-actions/actions",
           "/v1/world-app/work-items", "/v1/world-app/work-items/{item_id}/request",
           "/v1/world-app/work-items/{item_id}/confirm", "/v1/world-app/work-items/{item_id}/submit",
           "/v1/world-app/work-items/{item_id}/recover", "/v1/world-app/work-items/{item_id}/retry",
           "/v1/world-app/work-items/{item_id}/reject", "/v1/world-app/sources/prepare", "/v1/world-app/sources",
           "/v1/world-app/sources/{selection_id}/revoke", "/v1/world-app/sources/{selection_id}/imports",
           "/v1/world-app/sources/imports/{import_id}/reconcile",
           "/v1/world-app/sources/imports/{import_id}/clarify", "/v1/world-app/sources/imports/{import_id}/retry",
           "/v1/world-service/sources/imports", "/v1/world-service/sources/imports/{import_id}/retry",
           "/v1/world-service/sources/imports/{import_id}/clarify", "/v1/world-service/sources/imports/{import_id}/correct",
           "/v1/world-app/service-candidates/{event_id}/prepare",
           "/v1/world-app/sources/{selection_id}/runs",
           "/v1/world-app/source-notifications/bindings/prepare", "/v1/world-app/source-notifications/bindings",
           "/v1/world-app/source-notifications/bindings/revoke", "/v1/world-app/source-notifications/selections/{selection_id}/enable",
           "/v1/world-app/source-notifications/selections/{selection_id}/disable", "/v1/world-app/source-notifications/selections/{selection_id}/evaluate",
           "/v1/world-app/source-notifications/selections/{selection_id}/retry",
           "/v1/world-app/objects/{object_id}/aliases"}
ALLOWED = {"/v1/world/objects/{object_id}/context", "/v1/context-packs", "/v1/world/company-context",
           "/v1/context-graph/narrative", "/v1/task-writeback/prepare", "/v1/task-writeback/verify",
           "/v1/world-app/task-changes/prepare", "/v1/world-app/task-changes/verify", "/v1/world-app/personal-actions/verify"}
PUBLIC = {"/v1/credentials/claim"}  # 只凭一次性邀请码，不从 Bearer 取得权限


@pytest.fixture
def calls(monkeypatch):
    """以只读凭证进来的请求：记下写入口背后的函数有没有被调用。"""
    called: list[str] = []

    @contextmanager
    def transaction(token):
        yield None, READ

    def stub(name, result=None):
        def run(*args, **kwargs):
            called.append(name)
            if result is None:
                raise GovernedError("INVALID_STATE", f"reached {name}")
            return result
        return run

    monkeypatch.setattr(db, "transaction", transaction)
    for module, name in ((service, "_replay"), (service, "_execution_factory"), (routes, "_evidence_replay"),
                         (evidence, "store_bytes"), (world_read_policy, "reading"), (readers, "context_pack")):
        monkeypatch.setattr(module, name, stub(name))
    monkeypatch.setattr(readers, "whoami", stub("whoami", WHOAMI))
    return called


@pytest.fixture
def api(calls):
    from memory_service_app.main import app
    return TestClient(app, headers={"Authorization": "Bearer " + "x" * 40})


def test_every_write_operation_of_the_app_is_classified_as_refused_or_allowed():
    from memory_service_app.main import app
    writes = {path for path, operations in app.openapi()["paths"].items()
              for method in operations if method not in {"get", "head", "options"}}
    assert writes == REFUSED | ALLOWED | PUBLIC and not REFUSED & ALLOWED and not PUBLIC & (REFUSED | ALLOWED)


@pytest.mark.parametrize("path, body", [("/v1/actions", ACTION), ("/v1/actions/prepare", ACTION),
    (f"/v1/world-app/sources/imports/{uuid4()}/clarify", {"expected_version": 1, "field_key": "state/current_state"}),
    (f"/v1/world-app/sources/imports/{uuid4()}/retry", {"expected_version": 1}),
                                        ("/v1/evidence-assets", EVIDENCE)])
def test_a_read_only_credential_is_refused_at_every_write_entry_before_anything_runs(api, calls, path, body):
    response = api.post(path, json=body)
    assert response.status_code == 403
    assert response.json()["error"]["code"] == "READ_ONLY_CREDENTIAL" and "read-only" in response.json()["error"]["message"]
    assert calls == []  # 没重放、没判权、没碰对象存储


def test_a_read_only_credential_is_refused_before_the_alias_write_reads_the_object(api, calls):
    response = api.put(f"/v1/world-app/objects/{uuid4()}/aliases", json={"aliases": ["简称"], "expected_version": 0})
    assert (response.status_code, response.json()["error"]["code"]) == (403, "READ_ONLY_CREDENTIAL")
    assert calls == []  # 没走到读隔离判级


@pytest.mark.parametrize("path, body, handler", [
    (f"/v1/world/objects/{uuid4()}/context", {"question": "做什么"}, "reading"),
    ("/v1/context-packs", CONTEXT, "context_pack"),
])
def test_a_read_only_credential_may_take_context_through_the_read_like_posts(api, calls, path, body, handler):
    response = api.post(path, json=body)
    assert (response.status_code, response.json()["error"]["message"]) == (409, f"reached {handler}")
    assert calls == [handler]


def test_a_read_only_credential_may_ask_whoami(api, calls):
    response = api.get("/v1/whoami")
    assert response.status_code == 200 and response.json() == WHOAMI
    assert response.headers["Cache-Control"] == "no-store" and calls == ["whoami"]


def test_the_check_lives_in_the_auth_context_and_refuses_any_level_but_full():
    db.require_write(FULL)
    for level in ("read", "", "admin"):
        with pytest.raises(GovernedError) as refused:
            db.require_write(replace(READ, access_level=level))
        assert (refused.value.code, refused.value.status) == ("READ_ONLY_CREDENTIAL", 403)
    # 只给前七项的老写法（effects 重新判权时就这样建）是完整权限，行为与以前一样。
    assert db.AuthContext("s", "t", "c", "p", "agent", 1, []).access_level == "full"
    assert GovernedError("READ_ONLY_CREDENTIAL").message != GovernedError("FORBIDDEN").message


def test_execute_refuses_before_the_idempotent_replay_and_prepare_before_any_authorization(monkeypatch):
    request = ActionRequest.model_validate(ACTION)
    reached: list[str] = []
    monkeypatch.setattr(service, "_replay", lambda *args: reached.append("replay"))
    monkeypatch.setattr(service, "_execution_factory", lambda *args: reached.append("factory"))
    for run in (service.execute_action, service.prepare_action):
        with pytest.raises(GovernedError) as refused:
            run(None, READ, request)
        assert refused.value.code == "READ_ONLY_CREDENTIAL"
    assert reached == []
    with pytest.raises(AttributeError):  # 完整权限照旧走到重放（桩返回 None，再往下要真库）
        service.execute_action(None, FULL, request)
    assert reached == ["replay", "factory"]
