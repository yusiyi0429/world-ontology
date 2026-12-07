"""ADR-0032（#50）：用 Google、Microsoft 账号登录里不碰数据库的部分。提供方一律是假服务（httpx.MockTransport，本地
RSA 钥匙签 id_token、自己出公钥集），库的入口换成桩。

按钮默认关；授权地址带 state、nonce 与 PKCE（S256）；id_token 的签名、aud、exp、nonce、iss、Microsoft 的 iss 与 tid
对不上都拒；公钥轮换时重取一次；提供方的答复怎么归类，令牌与出错正文不往外带；start 种的 cookie；callback 的查询串
不留在请求上；cookie 对不上的 callback 不碰库；库说 state 用过或过期时不去问提供方；没连过的身份种 hold、页面改成
「登录后连上」；hold=drop 清掉。用库的流程在 test_external_login_db.py。
"""
from __future__ import annotations

import hashlib
import re
import time
from urllib.parse import parse_qs, urlsplit

from fastapi.testclient import TestClient
import httpx
import pytest

pytest.importorskip("mcp")
from cryptography.hazmat.primitives.asymmetric import rsa  # noqa: E402
import jwt  # noqa: E402
from starlette.applications import Starlette  # noqa: E402

from memory_service_runtime.governed import external_login, login_accounts, oauth_routes  # noqa: E402

PUBLIC = "https://world.example.invalid"
CLIENT = "synthetic-client-id.apps.example.invalid"
SECRET = "synthetic-client-secret-not-real"
NONCE, VERIFIER = "synthetic-nonce-" + "n" * 20, "synthetic-verifier-" + "v" * 40
TID = "9188040d-6c67-4c5b-b112-36a304b66dad"  # Microsoft 个人账号的固定租户（ADR-0032 引的文档）
OTHER_TID = "72f988bf-86f1-41af-91ab-2d7cd011db47"
TOKEN_MARK = "synthetic-provider-access-token-do-not-echo"


class Provider:
    """一家假的 OpenID 提供方：发现文档、授权码换令牌、公钥集。token 是这次要答的 (状态, 正文)。"""

    def __init__(self, name: str):
        self.name = name
        self.key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        self.kid = f"synthetic-{name}-kid"
        self.keys = [self.jwk(self.key, self.kid)]
        self.meta = {"issuer": "unused", "authorization_endpoint": f"https://idp.example.invalid/{name}/authorize",
                     "token_endpoint": f"https://idp.example.invalid/{name}/token",
                     "jwks_uri": f"https://idp.example.invalid/{name}/keys"}
        self.token: tuple[int, dict] = (500, {})
        self.posted: list[httpx.Request] = []
        self.jwks_hits = 0

    @staticmethod
    def jwk(key, kid: str) -> dict:
        return {**jwt.algorithms.RSAAlgorithm.to_jwk(key.public_key(), as_dict=True), "kid": kid, "use": "sig",
                "alg": "RS256"}

    def claims(self, **changes) -> dict:
        now = int(time.time())
        base = {"aud": CLIENT, "iat": now, "exp": now + 600, "nonce": NONCE, "sub": f"synthetic-{self.name}-sub"}
        if self.name == "google":
            base.update(iss="https://accounts.google.com", azp=CLIENT, email="Synthetic.Person@Example.com")
        else:
            base.update(iss=f"https://login.microsoftonline.com/{TID}/v2.0", tid=TID,
                        oid="00000000-0000-0000-66f3-3332eca7ea81", preferred_username="synthetic@example.invalid")
        base.update(changes)
        return {key: value for key, value in base.items() if value is not None}

    def answer(self, key=None, kid=None, alg="RS256", **changes) -> None:
        token = jwt.encode(self.claims(**changes), key or self.key, algorithm=alg, headers={"kid": kid or self.kid})
        self.token = (200, {"access_token": TOKEN_MARK, "id_token": token, "token_type": "Bearer"})

    def handle(self, request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if url == external_login.PROVIDERS[self.name].discovery:
            return httpx.Response(200, json=self.meta)
        if url == self.meta["token_endpoint"]:
            self.posted.append(request)
            return httpx.Response(self.token[0], json=self.token[1])
        if url == self.meta["jwks_uri"]:
            self.jwks_hits += 1
            return httpx.Response(200, json={"keys": self.keys})
        raise AssertionError(f"only the provider's three endpoints are allowed, not {url}")


@pytest.fixture
def idp(monkeypatch):
    """两家都开、都是假服务；发现文档与公钥的缓存每个用例清空。"""
    providers = {name: Provider(name) for name in external_login.PROVIDERS}

    def handle(request):
        for provider in providers.values():
            if str(request.url) in (external_login.PROVIDERS[provider.name].discovery, *provider.meta.values()):
                return provider.handle(request)
        raise AssertionError(f"unexpected request to {request.url}")
    monkeypatch.setattr(external_login, "HTTP", lambda **kwargs: httpx.Client(transport=httpx.MockTransport(handle),
                                                                             **kwargs))
    monkeypatch.setattr(external_login, "_CACHE", {})
    for env in ("GOOGLE", "MICROSOFT"):
        monkeypatch.setenv(f"WORLD_{env}_CLIENT_ID", CLIENT)
        monkeypatch.setenv(f"WORLD_{env}_CLIENT_SECRET", SECRET)
        monkeypatch.delenv(f"WORLD_{env}_CLIENT_SECRET_FILE", raising=False)
    monkeypatch.setenv("WORLD_PUBLIC_URL", PUBLIC)
    for name in ("WORLD_FEISHU_APP_ID", "WORLD_FEISHU_APP_SECRET", "WORLD_FEISHU_TENANT_KEY"):
        monkeypatch.delenv(name, raising=False)
    return providers


def _identity(provider: str):
    return external_login.identity(external_login.settings(provider), "synthetic-code", VERIFIER, NONCE)


def _refused(provider: str, code: str = "EXTERNAL_REFUSED"):
    with pytest.raises(external_login.ExternalLoginFailure) as failed:
        _identity(provider)
    assert failed.value.code == code
    assert failed.value.__cause__ is None
    for mark in (TOKEN_MARK, SECRET, "do not echo"):
        assert mark not in repr(failed.value) and mark not in str(failed.value)
    return failed.value


# ------------------------------------------------------------------ 配置
def test_a_provider_is_on_only_with_its_client_id_secret_and_the_public_url(monkeypatch, idp):
    assert external_login.settings("google").redirect_uri == f"{PUBLIC}/oauth/google/callback"
    assert external_login.settings("microsoft").redirect_uri == f"{PUBLIC}/oauth/microsoft/callback"
    for name in ("WORLD_GOOGLE_CLIENT_ID", "WORLD_GOOGLE_CLIENT_SECRET", "WORLD_PUBLIC_URL"):
        with monkeypatch.context() as patch:
            patch.delenv(name)
            assert external_login.settings("google") is None, name
    monkeypatch.delenv("WORLD_MICROSOFT_CLIENT_ID")
    assert external_login.settings("microsoft") is None and external_login.settings("google") is not None
    monkeypatch.setenv("WORLD_PUBLIC_URL", "not a url")
    assert external_login.settings("google") is None


def test_the_secret_can_come_from_a_file_and_never_shows_in_the_settings_repr(monkeypatch, idp, tmp_path):
    monkeypatch.delenv("WORLD_GOOGLE_CLIENT_SECRET")
    (tmp_path / "secret").write_text(SECRET + "\n", encoding="utf-8")
    monkeypatch.setenv("WORLD_GOOGLE_CLIENT_SECRET_FILE", str(tmp_path / "secret"))
    config = external_login.settings("google")
    assert config.secret == SECRET and SECRET not in repr(config)
    monkeypatch.setenv("WORLD_GOOGLE_CLIENT_SECRET_FILE", str(tmp_path / "missing"))
    assert external_login.settings("google") is None


# ------------------------------------------------------------------ 授权地址与换令牌
def test_pkce_is_s256_as_in_rfc_7636_appendix_b():
    assert external_login.challenge("dBjftJeZ4CVP-mB92K27uhbUJU1p1r_wW1gFWFOEjXk") == \
        "E9Melhoa2OwvFrEMTJguCHaoeK1t8URWbuGJSstw-cM"


@pytest.mark.parametrize("provider", ["google", "microsoft"])
def test_the_authorize_link_carries_state_nonce_and_the_pkce_challenge(idp, provider):
    target = urlsplit(external_login.authorization_url(external_login.settings(provider), "synthetic-state", NONCE,
                                                       VERIFIER))
    assert f"{target.scheme}://{target.netloc}{target.path}" == idp[provider].meta["authorization_endpoint"]
    assert parse_qs(target.query) == {
        "client_id": [CLIENT], "response_type": ["code"], "redirect_uri": [f"{PUBLIC}/oauth/{provider}/callback"],
        "scope": ["openid email profile"], "state": ["synthetic-state"], "nonce": [NONCE],
        "code_challenge": [external_login.challenge(VERIFIER)], "code_challenge_method": ["S256"]}


def test_google_identity_is_issuer_and_sub_and_the_code_exchange_carries_secret_and_verifier(idp):
    idp["google"].answer()
    assert _identity("google") == external_login.Identity("google", "https://accounts.google.com", "synthetic-google-sub",
                                                          "Synthetic.Person@Example.com")
    [posted] = idp["google"].posted
    assert parse_qs(posted.content.decode()) == {
        "grant_type": ["authorization_code"], "code": ["synthetic-code"],
        "redirect_uri": [f"{PUBLIC}/oauth/google/callback"], "client_id": [CLIENT], "client_secret": [SECRET],
        "code_verifier": [VERIFIER]}
    idp["google"].answer(iss="accounts.google.com", email=None)  # Google 的两种 iss 写法，存库时规范成一种
    assert _identity("google") == external_login.Identity("google", "https://accounts.google.com", "synthetic-google-sub",
                                                          None)


def test_microsoft_identity_is_the_tenant_issuer_and_oid_not_sub(idp):
    idp["microsoft"].answer()
    assert _identity("microsoft") == external_login.Identity(
        "microsoft", f"https://login.microsoftonline.com/{TID}/v2.0", "00000000-0000-0000-66f3-3332eca7ea81",
        "synthetic@example.invalid")


@pytest.mark.parametrize(("provider", "token"), [
    ("google", {"key": "other"}),                       # 签名不是这把钥匙签的（kid 对得上）
    ("google", {"aud": "someone-else"}),
    ("google", {"exp": int(time.time()) - 3600}),
    ("google", {"iat": None}),
    ("google", {"nonce": "synthetic-other-nonce"}),
    ("google", {"nonce": None}),
    ("google", {"iss": "https://accounts.example.invalid"}),
    ("google", {"azp": "someone-else"}),
    ("google", {"sub": None}),
    ("google", {"alg": "HS256"}),
    ("microsoft", {"iss": f"https://login.microsoftonline.com/{OTHER_TID}/v2.0"}),  # iss 与 tid 不是同一个租户
    ("microsoft", {"iss": "https://login.microsoftonline.com/common/v2.0", "tid": "common"}),
    ("microsoft", {"tid": None}),
    ("microsoft", {"oid": None}),
    ("microsoft", {"iss": "https://sts.windows.net/" + TID + "/"}),  # v1 的 iss 不收
])
def test_an_id_token_that_does_not_check_out_is_refused(idp, provider, token):
    if token.get("key") == "other":
        idp[provider].answer(key=rsa.generate_private_key(public_exponent=65537, key_size=2048))
    elif token.get("alg") == "HS256":
        idp[provider].answer(key="synthetic-shared-secret-" + "s" * 20, alg="HS256")
    else:
        idp[provider].answer(**token)
    _refused(provider)


def test_a_rotated_key_is_fetched_once_more_and_an_unknown_one_is_refused(idp):
    google = idp["google"]
    google.answer()
    _identity("google")
    assert google.jwks_hits == 1
    _identity("google")
    assert google.jwks_hits == 1  # 缓存
    rotated = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    google.keys = [Provider.jwk(rotated, "synthetic-rotated-kid")]
    google.answer(key=rotated, kid="synthetic-rotated-kid")
    assert _identity("google").subject == "synthetic-google-sub"
    assert google.jwks_hits == 2
    google.answer(key=rotated, kid="synthetic-unknown-kid")
    _refused("google")
    assert google.jwks_hits == 3  # 不认识的 kid 只重取一次


@pytest.mark.parametrize(("status", "body", "code"), [
    (400, {"error": "invalid_grant", "error_description": "do not echo provider text"}, "EXTERNAL_REFUSED"),
    (200, {"access_token": TOKEN_MARK}, "EXTERNAL_REFUSED"),  # 没有 id_token
    (200, {"access_token": TOKEN_MARK, "id_token": "not-a-jwt"}, "EXTERNAL_REFUSED"),
    (503, {"error": "temporarily_unavailable", "error_description": "do not echo"}, "EXTERNAL_UNAVAILABLE"),
])
def test_token_endpoint_answers_map_to_two_codes_without_their_text(idp, status, body, code):
    idp["google"].token = (status, body)
    _refused("google", code)


def test_a_timeout_or_a_discovery_document_with_plain_http_endpoints_is_unavailable(monkeypatch, idp):
    idp["google"].meta["token_endpoint"] = "http://idp.example.invalid/google/token"
    _refused("google", "EXTERNAL_UNAVAILABLE")
    with pytest.raises(external_login.ExternalLoginFailure) as failed:
        external_login.authorization_url(external_login.settings("google"), "s", NONCE, VERIFIER)
    assert failed.value.code == "EXTERNAL_UNAVAILABLE"

    def timeout(request):
        raise httpx.ConnectTimeout("synthetic timeout", request=request)
    monkeypatch.setattr(external_login, "HTTP", lambda **kwargs: httpx.Client(transport=httpx.MockTransport(timeout),
                                                                             **kwargs))
    monkeypatch.setattr(external_login, "_CACHE", {})
    _refused("microsoft", "EXTERNAL_UNAVAILABLE")


# ------------------------------------------------------------------ 页面与路由（库是桩）
def _client():
    return TestClient(Starlette(routes=oauth_routes.routes(PUBLIC)), base_url=PUBLIC, follow_redirects=False)


def _cookie(provider: str, state: str) -> str:
    # PUBLIC 是 https：hold 与 state 的 cookie 带 __Host- 前缀、路径 /（ADR-0032「接受的风险」第三条）
    return f"__Host-world_{provider}_" + hashlib.sha256(state.encode()).hexdigest()[:16]


HOLD = f"__Host-{oauth_routes.HOLD}"


def _dropped(answer, name: str) -> str:
    """清 cookie 的那一条 Set-Cookie：__Host- 的删除头也得带 Secure、Path=/、不带 Domain，不然浏览器不收、清不掉。"""
    [header] = [value for key, value in answer.headers.multi_items()
                if key == "set-cookie" and value.startswith(f"{name}=")]
    assert "Max-Age=0" in header and "Secure" in header and "Path=/;" in header + ";" and "Domain" not in header, header
    return header


def test_the_login_and_enroll_pages_show_a_branded_button_only_for_configured_providers(monkeypatch, idp):
    page = _client().get("/oauth/login", params={"client_id": "c", "state": "agent-state"})
    assert "使用 Google 账号登录" in page.text and "使用 Microsoft 账号登录" in page.text
    assert "/oauth/google/start?client_id=c&amp;state=agent-state" in page.text
    assert 'fill="#4285F4"' in page.text and 'fill="#F25022"' in page.text  # 品牌标志是内联 SVG，CSP 不用改
    assert page.headers["content-security-policy"] == oauth_routes._HEADERS["Content-Security-Policy"]
    enroll = _client().get("/oauth/enroll", params={"client_id": "c"})
    assert "使用 Google 账号继续" in enroll.text and "/oauth/google/start?client_id=c&amp;purpose=enroll" in enroll.text
    monkeypatch.delenv("WORLD_MICROSOFT_CLIENT_ID")
    page = _client().get("/oauth/login")
    assert "使用 Google 账号登录" in page.text and "Microsoft 账号" not in page.text and "/oauth/microsoft" not in page.text
    missing = _client().get("/oauth/microsoft/start", params={"client_id": "c"})
    assert missing.status_code == 404 and "Microsoft 登录没有开" in missing.text and 'name="password"' in missing.text
    monkeypatch.delenv("WORLD_GOOGLE_CLIENT_ID")
    page = _client().get("/oauth/login")
    assert "/oauth/google" not in page.text and 'class="button primary"' not in page.text
    assert '<button class="primary" type="submit">登录</button>' in page.text


@pytest.mark.parametrize(("provider", "purpose"), [("google", "login"), ("microsoft", "enroll")])
def test_start_keeps_the_request_in_the_database_and_binds_state_nonce_and_verifier_to_a_cookie(
        monkeypatch, idp, provider, purpose):
    stored = {}

    def start(name, why, pending, host):
        stored.update(name=name, purpose=why, pending=pending)
        return {"state": "synthetic-external-state", "expires_at": 0}
    monkeypatch.setattr(login_accounts, "external_start", start)
    params = {"client_id": "c", "state": "agent-state", "code_challenge": "x" * 43, "unknown": "dropped",
              **({"purpose": "enroll"} if purpose == "enroll" else {})}
    answer = _client().get(f"/oauth/{provider}/start", params=params)
    assert answer.status_code == 302
    assert stored == {"name": provider, "purpose": purpose,
                      "pending": {"client_id": "c", "state": "agent-state", "code_challenge": "x" * 43}}
    target = urlsplit(answer.headers["location"])
    assert f"{target.scheme}://{target.netloc}{target.path}" == idp[provider].meta["authorization_endpoint"]
    query = parse_qs(target.query)
    cookie = answer.headers["set-cookie"]
    value = re.match(rf"{_cookie(provider, 'synthetic-external-state')}=([^;]+);", cookie).group(1)
    state, nonce, verifier = value.split(".")
    assert query["state"] == [state] == ["synthetic-external-state"] and query["nonce"] == [nonce]
    assert query["code_challenge"] == [external_login.challenge(verifier)]
    for part in ("HttpOnly", "Max-Age=600", "Path=/;", "SameSite=lax", "Secure"):
        assert part in cookie, part
    assert answer.headers["referrer-policy"] == "no-referrer"


def test_over_plain_http_the_cookies_keep_their_names_and_paths(monkeypatch, idp):
    """本机演示（对外地址是 http）不能用 __Host-（要 Secure）：名字不加前缀，路径照旧收在 /oauth 下。"""
    local = "http://127.0.0.1:8050"
    monkeypatch.setattr(login_accounts, "external_start",
                        lambda *args: {"state": "synthetic-external-state", "expires_at": 0})
    client = TestClient(Starlette(routes=oauth_routes.routes(local)), base_url=local, follow_redirects=False)
    try:
        cookie = client.get("/oauth/google/start").headers["set-cookie"]
        plain = "world_google_" + hashlib.sha256(b"synthetic-external-state").hexdigest()[:16]
        assert cookie.startswith(plain + "=") and "Path=/oauth/google;" in cookie + ";" and "Secure" not in cookie
        dropped = [value for key, value in client.get("/oauth/login", params={"hold": "drop"}).headers.multi_items()
                   if key == "set-cookie" and value.startswith(oauth_routes.HOLD + "=")]
        assert len(dropped) == 1 and "Path=/oauth;" in dropped[0] + ";" and "__Host-" not in dropped[0]
    finally:
        oauth_routes.routes(PUBLIC)  # 别的用例按 https 走


def test_start_says_so_when_the_provider_cannot_be_reached(monkeypatch, idp):
    idp["google"].meta["authorization_endpoint"] = "http://idp.example.invalid/google/authorize"
    monkeypatch.setattr(login_accounts, "external_start", lambda *args: {"state": "s", "expires_at": 0})
    answer = _client().get("/oauth/google/start")
    assert answer.status_code == 503 and "Google 登录暂时不可用" in answer.text and "set-cookie" not in {
        key for key, value in answer.headers.items() if _cookie("google", "s") in value}


def test_a_callback_whose_cookie_does_not_match_never_reaches_the_database_or_the_provider(monkeypatch, idp):
    def unexpected(*args):
        raise AssertionError("neither the database nor the provider may be asked")
    monkeypatch.setattr(login_accounts, "external_open", unexpected)
    monkeypatch.setattr(login_accounts, "external_login", unexpected)
    monkeypatch.setattr(external_login, "identity", unexpected)
    client = _client()
    assert client.get("/oauth/google/callback", params={"code": "c", "state": "s"}).status_code == 400
    for value in ("other.n.v", "s.n", "s", f"other.{NONCE}.{VERIFIER}"):
        client.cookies.set(_cookie("google", "s"), value, path="/")
        answer = client.get("/oauth/google/callback", params={"code": "c", "state": "s"})
        assert answer.status_code == 400 and "页面过期了" in answer.text, value
    # 另一家的 cookie 不算：state 绑在发起的那一家上
    client.cookies.clear()
    client.cookies.set(_cookie("google", "s"), f"s.{NONCE}.{VERIFIER}", path="/")
    assert client.get("/oauth/microsoft/callback", params={"code": "c", "state": "s"}).status_code == 400


@pytest.mark.parametrize("refusal", ["LOGIN_EXPIRED", "LOGIN_RATE_LIMITED"])
def test_a_spent_expired_or_rate_limited_state_never_reaches_the_provider(monkeypatch, idp, refusal):
    def unexpected(*args):
        raise AssertionError("the provider must not be asked for a state the database does not hold")
    monkeypatch.setattr(external_login, "identity", unexpected)
    monkeypatch.setattr(login_accounts, "external_open", lambda state, provider, host: {"error": refusal})
    client = _client()
    client.cookies.set(_cookie("google", "s"), f"s.{NONCE}.{VERIFIER}", path="/")
    answer = client.get("/oauth/google/callback", params={"code": "c", "state": "s"})
    assert answer.status_code == 400 and oauth_routes._FAILED[refusal] in answer.text


def test_the_callback_query_is_taken_off_the_request_and_the_nonce_and_verifier_come_from_the_cookie(monkeypatch, idp):
    seen = {}

    def callback(state, provider, failure, issuer, subject):
        seen.update(state=state, provider=provider, failure=failure, issuer=issuer, subject=subject)
        return {"error": "LOGIN_EXPIRED"}
    monkeypatch.setattr(login_accounts, "external_open", lambda state, provider, host: {"open": True})
    monkeypatch.setattr(login_accounts, "external_login", callback)
    idp["microsoft"].answer()
    inner = Starlette(routes=oauth_routes.routes(PUBLIC))

    async def outer(scope, receive, send):  # 访问日志在外层，读的是同一个 scope
        await inner(scope, receive, send)
        if scope["type"] == "http":
            seen["logged_query"] = scope["query_string"]
    client = TestClient(outer, base_url=PUBLIC, follow_redirects=False)
    client.cookies.set(_cookie("microsoft", "s"), f"s.{NONCE}.{VERIFIER}", path="/")
    answer = client.get("/oauth/microsoft/callback", params={"code": "synthetic-code", "state": "s"})
    assert answer.status_code == 400
    assert seen == {"state": "s", "provider": "microsoft", "failure": None,
                    "issuer": f"https://login.microsoftonline.com/{TID}/v2.0",
                    "subject": "00000000-0000-0000-66f3-3332eca7ea81", "logged_query": b""}
    assert parse_qs(idp["microsoft"].posted[0].content.decode())["code_verifier"] == [VERIFIER]
    _dropped(answer, _cookie("microsoft", "s"))
    # 提供方拒了（error=access_denied）：不去换令牌，交给库记成 EXTERNAL_REFUSED、用掉 state
    client.cookies.set(_cookie("microsoft", "s"), f"s.{NONCE}.{VERIFIER}", path="/")
    client.get("/oauth/microsoft/callback", params={"error": "access_denied", "state": "s"})
    assert seen["failure"] == "EXTERNAL_REFUSED" and seen["issuer"] is None and len(idp["microsoft"].posted) == 1


def test_a_token_that_fails_its_checks_is_handed_to_the_database_as_refused(monkeypatch, idp):
    seen = {}

    def callback(state, provider, failure, issuer, subject):
        seen.update(failure=failure, issuer=issuer, subject=subject)
        return {"error": failure, "pending": {"client_id": "c"}, "purpose": "login"}
    monkeypatch.setattr(login_accounts, "external_open", lambda state, provider, host: {"open": True})
    monkeypatch.setattr(login_accounts, "external_login", callback)
    idp["google"].answer(nonce="synthetic-replayed-nonce")
    client = _client()
    client.cookies.set(_cookie("google", "s"), f"s.{NONCE}.{VERIFIER}", path="/")
    answer = client.get("/oauth/google/callback", params={"code": "synthetic-code", "state": "s"})
    assert seen == {"failure": "EXTERNAL_REFUSED", "issuer": None, "subject": None}
    assert answer.status_code == 400 and "Google 没有确认这次登录" in answer.text
    assert 'name="client_id" value="c"' in answer.text  # 待办从库里回来，留在表单里


def _not_linked(monkeypatch, idp, purpose: str):
    monkeypatch.setattr(login_accounts, "external_open", lambda state, provider, host: {"open": True})
    monkeypatch.setattr(login_accounts, "external_login", lambda *args: {
        "error": "EXTERNAL_NOT_LINKED", "pending": {"client_id": "c", "state": "agent-state"}, "purpose": purpose,
        "hold": "synthetic-hold-value"})
    idp["google"].answer()
    client = _client()
    client.cookies.set(_cookie("google", "s"), f"s.{NONCE}.{VERIFIER}", path="/")
    return client, client.get("/oauth/google/callback", params={"code": "synthetic-code", "state": "s"})


def test_an_unlinked_identity_gets_a_hold_and_the_login_page_says_logging_in_links_it(monkeypatch, idp):
    client, answer = _not_linked(monkeypatch, idp, "login")
    assert answer.status_code == 403 and "这个 Google 账号还没连到 world 账号" in answer.text
    assert "https://accounts.google.com · synthetic-google-sub" in answer.text  # 管理员 link-external 要的两串
    assert "会把刚才的 Google 账号连到这个 world 账号" in answer.text
    assert "使用 Google 账号登录" not in answer.text and "使用 Microsoft 账号登录" not in answer.text
    hidden = dict(re.findall(r'<input type="hidden" name="([^"]+)" value="([^"]*)">', answer.text))
    assert hidden["client_id"] == "c" and hidden["state"] == "agent-state"
    [hold] = [value for key, value in answer.headers.multi_items()
              if key == "set-cookie" and value.startswith(HOLD + "=")]
    assert hold.startswith(f"{HOLD}=google.synthetic-hold-value;")
    for part in ("HttpOnly", "Max-Age=600", "Path=/;", "SameSite=lax", "Secure"):
        assert part in hold + ";", part
    # 带着 hold 再开登录页：同样的提示；「不连了」清掉 hold，按钮回来
    again = client.get("/oauth/login", params={"client_id": "c"})
    assert "会把刚才的 Google 账号连到这个 world 账号" in again.text and "使用 Google 账号登录" not in again.text
    dropped = client.get("/oauth/login", params={"client_id": "c", "hold": "drop"})
    assert _dropped(dropped, HOLD).startswith(f'{HOLD}="";')
    assert "使用 Google 账号登录" in dropped.text
    assert "使用 Google 账号登录" in client.get("/oauth/login").text


def test_an_unlinked_identity_from_the_enroll_page_gets_the_email_only_form(monkeypatch, idp):
    client, answer = _not_linked(monkeypatch, idp, "enroll")
    assert answer.status_code == 200 and 'action="/oauth/enroll/external"' in answer.text
    assert 'value="Synthetic.Person@Example.com"' in answer.text and 'name="password"' not in answer.text
    assert any(value.startswith(f"{HOLD}=google.") for key, value in answer.headers.multi_items()
               if key == "set-cookie")
    shown = client.get("/oauth/enroll")  # 带着 hold 再开「第一次使用」：还是只填邮箱那一版
    assert 'action="/oauth/enroll/external"' in shown.text
    seen = {}

    def enroll(hold, provider, email, host):
        seen.update(hold=hold, provider=provider, email=email)
        return {"expires_at": 0, "pairing_code": "ABCD-EFGH-JKLM"}
    monkeypatch.setattr(login_accounts, "enroll_external", enroll)
    form = dict(re.findall(r'<input type="hidden" name="([^"]+)" value="([^"]*)">', shown.text))
    done = client.post("/oauth/enroll/external", data={**form, "email": "person@example.test"})
    assert done.status_code == 200 and "ABCD-EFGH-JKLM" in done.text and "用 Google 账号登录" in done.text
    assert seen == {"hold": "synthetic-hold-value", "provider": "google", "email": "person@example.test"}
    assert f'{HOLD}=""' in done.headers["set-cookie"]


def test_enrolling_with_an_identity_needs_the_hold(monkeypatch, idp):
    def unexpected(*args):
        raise AssertionError("the database must not be asked without a hold")
    monkeypatch.setattr(login_accounts, "enroll_external", unexpected)
    client = _client()
    form = dict(re.findall(r'<input type="hidden" name="([^"]+)" value="([^"]*)">', client.get("/oauth/enroll").text))
    answer = client.post("/oauth/enroll/external", data={**form, "email": "person@example.test"})
    assert answer.status_code == 400 and "页面过期了" in answer.text
    client.cookies.set(HOLD, "unknown-provider.synthetic-hold", path="/")
    assert client.post("/oauth/enroll/external", data={**form, "email": "person@example.test"}).status_code == 400


def test_a_callback_with_too_many_query_fields_is_a_plain_expired_page(idp):
    answer = _client().get("/oauth/google/callback?" + "&".join(f"f{n}=x" for n in range(30)))
    assert answer.status_code == 400 and "页面过期了" in answer.text
