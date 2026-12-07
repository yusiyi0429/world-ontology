"""world 自己的 OAuth 授权服务与登录页（ADR-0017 决定二，#262）。只在设了 WORLD_PUBLIC_URL 时挂进 API。

授权、发令牌、客户端注册与授权服务元数据用 mcp 库的处理器（PKCE、跳转地址、客户端核对都在那里）；本模块是它要的
provider，加上四张页：登录（/oauth/login）、凭邀请码设密码（/oauth/setup）、改密码（/oauth/password）、第一次使用
（/oauth/enroll，ADR-0022 决定六：填邮箱、设密码，拿一个配对码交给管理员，管理员加人时带上它开通登录）。
- /authorize 核过客户端与跳转地址后转到登录页，待办的授权参数放在查询串与表单的隐藏字段里；落授权码时库再核一次
  客户端与跳转地址，所以改隐藏字段只会让自己的登录失败。
- 发出的令牌就是一枚 world 凭证，不过期（ADR-0028），没有刷新令牌。同一人经同一 client 再登录，库在同一事务里吊销这个 client
  先前签给他的凭证（迁移 0056），别的 client 与控制面签的不动；所以每台设备登记一个长期 client，不累积有效的旧凭证。
- 登记的跳转地址是回环 IP 字面量（http://127.0.0.1、http://[::1]）时，授权请求可以换任意端口（RFC 8252 §7.3；
  1–65535、无前导零），其余部分逐字一致；localhost 与别的地址照旧逐字比（CIMD 客户端的 localhost 例外，见末条）；
  没登记跳转地址的客户端哪儿都跳不了。令牌交换仍按授权时实际用的地址逐字核对（库做）。
- /revoke（RFC 7009）只吊销呈交的这一枚，且须是这个 client 领的；未知、已吊销或别人的令牌也答 200。public client
  不带 client_secret（元数据的吊销认证方式含 none），CORS 同 /token。控制面 revoke-credential 照旧可用。
- 登录、设密码、第一次使用、选公司页只有表单（本人 2026-11-09 定，ADR-0017 补记）。跳转地址不是本机的（回环 IP 字面量与 localhost 之外），
  密码对了、选好 scope 以后先出确认页，写明发起请求的客户端（客户端自报的名字）和授权码要送到的 scheme://host[:port]，
  本人点“允许”才落授权码（#311）：库把待办请求绑在一张一次性的确认票据上，落码时逐项核对（迁移 0057）；点“拒绝”
  不跳往那个地址（RFC 9700 §4.11.2：不可信的跳转地址不自动跳转），只在本页说已拒绝。
  允许后网页地址照旧 303；应用自己的 scheme（如桌面端 Claude 的 claude://）浏览器交给系统去开、自己停在原页，
  所以改答一张“授权成功”页，由页面跳转把授权码交给应用。
- 表单带防伪造的令牌（同值的 cookie 与隐藏字段），页面禁止被嵌入，不缓存。
- 用飞书登录（ADR-0023，配了飞书应用才出按钮）：/oauth/feishu/start 把待办存进库、302 到飞书；/oauth/feishu/callback
  核过 state 与同名 cookie、向飞书取身份，库里用掉 state、交回存的待办与票据，之后和密码登录走同一段。飞书的 state 与
  Agent 的 state 同名：callback 的查询串只取飞书的 code 与 state，待办只从库里取。查询串不进访问日志。
- 用 Google、Microsoft 账号登录（ADR-0032，哪家配了才出哪家的按钮）：/oauth/<家>/start 与 /oauth/<家>/callback 照飞书的
  写法，state 的 cookie 里另带 OIDC 的 nonce 与 PKCE 的 code_verifier。登录页与「第一次使用」都有按钮（来意 purpose=enroll）。
  已连上的身份和密码一样往下走；没连过的不按邮箱找账号，库记一个一次性的 hold（cookie world_external_hold）：带着它用密码或
  飞书登录成功就连上，或在「第一次使用」只填邮箱留申请。对外地址是 https 时 hold 与 state 的 cookie 带 __Host- 前缀、路径 /
  （见 _host_only）。
- 资源只认整个 world、/mcp 与独立本人应用 /app/mcp：令牌的受众是整个 world（ADR-0017 决定五、ADR-0018）。
- Client ID Metadata Documents（#42，ADR-0017 2026-12-04 补记）：client_id 是白名单主机（cimd.hosts()）上的 https 地址的，
  /authorize 先过 _authorization 那一层：库里的缓存过期了才抓文档（cimd.fetch，同一 URL 10 秒内只抓一次），抓到就写库；
  不合格、抓不到又没有可用的旧行，直接答 400 invalid_client、不跳转（草案 §6.1）。get_client 只读库，/token、/revoke 不外连。
  CIMD 客户端登记的 http://localhost 可以换端口；本机跳转也出确认页，页上多一行 client_id 的主机，本机地址的警示换成本机提醒。
"""
from __future__ import annotations

import functools
import hashlib
import html
import re
import secrets
import time
from typing import Any, ClassVar
import unicodedata
from urllib.parse import parse_qs, urlencode, urlsplit, urlunsplit

import anyio
from mcp.server.auth.middleware.client_auth import AuthenticationError, ClientAuthenticator
from mcp.server.auth.handlers.authorize import AuthorizationHandler
from mcp.server.auth.provider import (AccessToken, AuthorizationCode, AuthorizationParams, AuthorizeError,
                                      RegistrationError, TokenError, construct_redirect_uri)
from mcp.server.auth.handlers.metadata import MetadataHandler
from mcp.server.auth.routes import (AUTHORIZATION_PATH, REVOCATION_PATH, build_metadata, cors_middleware,
                                    create_auth_routes)
from mcp.server.auth.settings import AuthSettings, ClientRegistrationOptions, RevocationOptions
from mcp.server.transport_security import DEFAULT_MAX_REQUEST_BODY_SIZE, RequestBodyLimitMiddleware
from mcp.shared.auth import OAuthClientInformationFull, OAuthToken
from mcp.shared.inbound import MCP_PROTOCOL_VERSION_HEADER
from pydantic import AnyUrl, TypeAdapter, ValidationError
from starlette.middleware.cors import CORSMiddleware
from starlette.requests import Request
from starlette.responses import HTMLResponse, JSONResponse, RedirectResponse, Response
from starlette.routing import Route, request_response

from . import cimd, external_login, feishu_login, login_accounts
from .errors import GovernedError
from .world_structure_models import Email

CSRF = "world_login_csrf"
METADATA_PATH = "/.well-known/oauth-authorization-server"
PENDING = ("client_id", "redirect_uri", "redirect_uri_provided_explicitly", "code_challenge", "state", "resource")
_HEADERS = {"Cache-Control": "no-store", "X-Frame-Options": "DENY", "Referrer-Policy": "no-referrer",
            "Content-Security-Policy": "default-src 'none'; style-src 'unsafe-inline'; frame-ancestors 'none'"}
_FAILED = {"LOGIN_FAILED": "邮箱或密码不对。连续输错 10 次会锁 15 分钟。",
           "LOGIN_RATE_LIMITED": "尝试太频繁，过一分钟再试。",
           "INVITE_UNAVAILABLE": "邀请码用过、过期了，或者不是设密码用的码。找管理员重签一个。",
           "LOGIN_EXPIRED": "登录超时了，重新登录。",
           "CLIENT_UNAVAILABLE": "发起登录的客户端没登记，回到 Codex 或 Claude Code 重新连接。",
           "SCOPE_UNAVAILABLE": "这家公司现在进不去（身份停用或角色到期）。找管理员。",
           "CONSENT_REQUIRED": "这个地址要你在确认页点“允许”才发授权码，重新登录一次。",
           "FEISHU_UNAVAILABLE": "飞书登录暂时不可用。过一会儿再试，或者用邮箱和密码登录。",
           "FEISHU_REFUSED": "飞书没有确认这次登录。重新用飞书登录，或者用邮箱和密码登录。",
           "FEISHU_OTHER_TENANT": "这个飞书账号不是本公司的。换公司的飞书账号登录。",
           "FEISHU_NOT_LINKED": "你的飞书账号还没连上 world。找管理员连上，把下面这串交给他。",
           "ACCOUNT_DISABLED": "这个 world 账号已停用。找管理员。"}
# 外部账号的提示：{label} 换成 Google 或 Microsoft。
_EXTERNAL_FAILED = {"EXTERNAL_UNAVAILABLE": "{label} 登录暂时不可用。过一会儿再试，或者用邮箱和密码登录。",
                    "EXTERNAL_REFUSED": "{label} 没有确认这次登录。重新试一次，或者用邮箱和密码登录。",
                    "EXTERNAL_NOT_LINKED": "这个 {label} 账号还没连到 world 账号。已有 world 账号的，在下面登录一次就连上；"
                                           "还没有的，点下面的「第一次使用」。",
                    "EXTERNAL_EXPIRED": "刚才的 {label} 账号等得太久，失效了。重新点一次「使用 {label} 账号」。",
                    "EXTERNAL_LINKED_ELSEWHERE": "刚才的 {label} 账号已经连在另一个 world 账号上，没有连到这个账号。",
                    "EXTERNAL_PROVIDER_TAKEN": "这个 world 账号已经连着另一个 {label} 账号，一个账号每家只连一个。要换，"
                                               "找管理员先解开。"}


def _external_text(code: str, provider: str) -> str:
    label = external_login.PROVIDERS[provider].label
    return _EXTERNAL_FAILED[code].format(label=label) if code in _EXTERNAL_FAILED else _FAILED.get(
        code, "登录没成功，重新试一次。")


async def _off_loop(function, *args):
    """库与 scrypt 都是同步的：放到线程里，不卡住别的请求。"""
    return await anyio.to_thread.run_sync(lambda: function(*args))


# 回环 IP 字面量的 http 跳转地址：主机、端口（1–65535、无前导零，或没有）与其后必须以 / ? # 开头的余下部分。
# 迁移 0056 的 gov_oauth_redirect_ok 用同一个端口式子；tests/test_oauth_loopback_revocation.py 的 RAW_CASES 按原始字符串同时核两边。
_PORT = r"(?::(?:6553[0-5]|655[0-2][0-9]|65[0-4][0-9]{2}|6[0-4][0-9]{3}|[1-5][0-9]{4}|[1-9][0-9]{0,3}))?"
_LOOPBACK = re.compile(rf"^http://(127\.0\.0\.1|\[::1\]){_PORT}([/?#].*)$", re.DOTALL)
# CIMD 客户端（#42）另外放宽原样小写的 localhost；迁移 0071 的三参 gov_oauth_redirect_ok 同一个式子，
# tests/test_oauth_loopback_revocation.py 的 CIMD_RAW_CASES 同时核两边。
_LOOPBACK_OR_LOCALHOST = re.compile(rf"^http://(127\.0\.0\.1|\[::1\]|localhost){_PORT}([/?#].*)$", re.DOTALL)


def loopback_redirect_matches(registered: str, requested: str, *, localhost: bool = False) -> bool:
    """RFC 8252 §7.3：登记的是回环 IP 的 http 地址时，请求可以用任意端口，主机与端口之后的部分逐字相同。
    localhost=True（CIMD 客户端）时 http://localhost 也一样。"""
    pattern = _LOOPBACK_OR_LOCALHOST if localhost else _LOOPBACK
    left, right = pattern.match(registered), pattern.match(requested)
    return bool(left and right and left.groups() == right.groups())


# 免确认的本机跳转（#311）：上面的回环 IP 字面量，加上 localhost（主机名不分大小写，只认 ASCII 字母）；端口同上，
# 主机与端口之后以 / ? # 开头。只管要不要确认页：跳转地址怎么比照旧是上面的规则，localhost 逐字比、不放宽端口。
# 迁移 0057 的 gov_oauth_redirect_loopback 同一个式子；tests/test_oauth_consent_page.py 的 LOOPBACK_CASES 按原始字符串同时核两边。
_LOCAL = re.compile(rf"http://(?:127\.0\.0\.1|\[::1\]|[Ll][Oo][Cc][Aa][Ll][Hh][Oo][Ss][Tt]){_PORT}[/?#]")


_LOOPBACK_HOSTS = {"127.0.0.1", "[::1]", "localhost"}


def loopback_redirect(uri: str) -> bool:
    """本机的跳转地址（回环 IP 字面量或 localhost）：照旧直接落码，不出确认页。"""
    return bool(_LOCAL.match(uri))


# 自报的文字里不显示的：格式符（方向控制、零宽字符）、代理、私用与未分配；控制符与换行当空白。
_INVISIBLE, _BLANK = {"Cf", "Cs", "Co", "Cn"}, {"Cc", "Zl", "Zp", "Zs"}


# 名字里去掉的引号与引号类括号：免得把名字括起来、冒充页面自己的文字。
_QUOTES = set("「」『』〈〉《》【】〔〕〖〗〘〙〚〛｢｣﹁﹂﹃﹄\"'`＂＇〝〞〟")
# 显示为空白却算作字母的填充字符：名字可以借它们显得是空的。
_FILLERS = set("\u115f\u1160\u2800\u3164\uffa0")


def _plain(value: str, limit: int | None = None) -> str:
    """去掉看不见的字符、空白并成一个空格；给了 limit 才限长。转义留给页面。"""
    kept = "".join(" " if unicodedata.category(ch) in _BLANK else ch for ch in value
                   if unicodedata.category(ch) not in _INVISIBLE)
    text = " ".join(kept.split())
    return text if limit is None or len(text) <= limit else text[:limit - 1] + "…"


def client_label(info: dict | None, client_id: str) -> str:
    """页面上的客户端名：登记时自报的 client_name（NFKC 折掉数学粗体、全角等形近字母，去掉引号类与填充字符），
    没有就是 client_id。"""
    name = "".join(ch for ch in unicodedata.normalize("NFKC", str((info or {}).get("client_name") or ""))
                   if ch not in _QUOTES and ch not in _FILLERS and unicodedata.category(ch) not in ("Pi", "Pf"))
    return _plain(name, 60) or _plain(client_id, 60)


def destination(uri: str) -> str:
    """授权码要送去的 scheme://host[:port]：不含 userinfo 与路径，主机转小写与 punycode；本机的写“本机”。
    不截断：截掉右侧就看不到注册域（world.example.com.<长子域>.evil.example），长地址由页面换行显示。"""
    try:
        parts = urlsplit(uri)
    except ValueError:  # 例如方括号不成对；登录页的查询串可以是手工拼的
        return _plain(uri)
    if not parts.netloc:
        return _plain(uri)
    host, port = re.fullmatch(r"(\[[^\]]*\]|[^:]*)(?::(.*))?", parts.netloc.rpartition("@")[2], re.DOTALL).groups()
    host = host.lower()
    try:
        host = host.encode("idna").decode("ascii")
    except UnicodeError:
        pass
    shown = _plain(f"{parts.scheme}://{host}" + (f":{port}" if port else ""))
    return f"本机 {shown}" if loopback_redirect(uri) else shown


class WorldClient(OAuthClientInformationFull):
    """库在 /authorize 按登记值逐字核对 redirect_uri；这里只多放过回环 IP 的端口差别。"""
    localhost: ClassVar[bool] = False

    def validate_redirect_uri(self, redirect_uri: AnyUrl | None) -> AnyUrl:
        if redirect_uri is not None and redirect_uri not in (self.redirect_uris or []) and any(
                loopback_redirect_matches(str(registered), str(redirect_uri), localhost=self.localhost)
                for registered in self.redirect_uris or []):
            return redirect_uri
        return super().validate_redirect_uri(redirect_uri)


class CimdClient(WorldClient):
    """CIMD 客户端（#42）：登记的 http://localhost 也可以换端口（Claude Code 的文档登记的是不带端口的那个）。"""
    localhost: ClassVar[bool] = True


class WorldProvider:
    """mcp 库的 OAuthAuthorizationServerProvider：客户端、授权码与令牌都经 login_accounts 落在库里。"""

    def __init__(self, public: str) -> None:
        self.public = public
        self.resources = {public, f"{public}/mcp", f"{public}/app/mcp"}
        self.throttle = cimd.Throttle()

    async def get_client(self, client_id: str) -> OAuthClientInformationFull | None:
        """只读库，从不抓取：/token、/revoke 经这里取客户端也不外连。https 的 client_id 不在白名单里就当没有。"""
        cimd_client = client_id.startswith("https://")
        if cimd_client and cimd.client_id_url(client_id, self.public) is None:
            return None
        info = await _off_loop(login_accounts.client, client_id)
        if not info:
            return None
        return CimdClient.model_validate(info) if cimd_client else WorldClient.model_validate(info)

    async def cimd_ready(self, client_id: str) -> bool:
        """/authorize 之前，给白名单里的 CIMD 客户端备好库里的那一行：缓存没过期就用；过期了抓一次，抓到就写库；
        偶发失败照用旧行。同一 URL 的请求在锁里排队，10 秒内只抓一次：这期间有旧行就用旧行，上次是确定失败的除外。
        库不可用抛 GovernedError。"""
        async with self.throttle.hold(client_id):
            row = await _off_loop(login_accounts.cimd_client, client_id)
            if row and row["fresh"]:
                return True
            if not self.throttle.take(client_id):
                return row is not None and not self.throttle.refused(client_id)
            fetched = await cimd.fetch(client_id, self.public)
            if isinstance(fetched, cimd.Document):
                saved = await _off_loop(login_accounts.cimd_upsert, client_id, fetched.client_info, fetched.cache_seconds)
                if "error" not in saved:
                    return True
                self.throttle.refuse(client_id)  # 库按形状拒收，和文档不合格一样算确定失败
                return False
            if not fetched.transient:
                self.throttle.refuse(client_id)
            return fetched.transient and row is not None

    async def register_client(self, client_info: OAuthClientInformationFull) -> None:
        # MCP 规范 2026-07-28 安全 §Communication Security 2：跳转地址只能是本机或 https。只看主机（AnyUrl 已转小写、
        # 压缩 IPv6）；要不要确认页另由 loopback_redirect 按整串判。应用自己的 scheme（claude://）是有意保留的偏离，见 ADR-0017。
        if any(uri.scheme == "http" and uri.host not in _LOOPBACK_HOSTS for uri in client_info.redirect_uris or []):
            raise RegistrationError("invalid_redirect_uri", "http:// redirect URIs must be loopback; use https.")
        result = await _off_loop(login_accounts.register, client_info.client_id,
                                 client_info.model_dump(mode="json", exclude_none=True))
        if "error" in result:
            raise RegistrationError("invalid_client_metadata", "Registration is refused or rate limited; retry later.")

    async def authorize(self, client: OAuthClientInformationFull, params: AuthorizationParams) -> str:
        if params.resource is not None and params.resource.rstrip("/") not in self.resources:
            raise AuthorizeError("invalid_target", "This server only issues tokens for world.")
        pending = {"client_id": client.client_id, "redirect_uri": str(params.redirect_uri),
                   "redirect_uri_provided_explicitly": "1" if params.redirect_uri_provided_explicitly else "0",
                   "code_challenge": params.code_challenge, "state": params.state or "",
                   "resource": params.resource or ""}
        return f"{self.public}/oauth/login?{urlencode(pending)}"

    async def load_authorization_code(self, client: OAuthClientInformationFull, authorization_code: str):
        row = await _off_loop(login_accounts.authorization_code, authorization_code)
        if not row:
            return None
        return AuthorizationCode(code=authorization_code, scopes=[], expires_at=float(row["expires_at"]),
                                 client_id=row["client_id"], code_challenge=row["code_challenge"],
                                 redirect_uri=AnyUrl(row["redirect_uri"]),
                                 redirect_uri_provided_explicitly=row["redirect_uri_explicit"],
                                 resource=row["resource"], subject=row["subject"])

    async def exchange_authorization_code(self, client: OAuthClientInformationFull,
                                          authorization_code: AuthorizationCode) -> OAuthToken:
        result = await _off_loop(login_accounts.exchange, authorization_code.code, client.client_id,
                                 client.client_name or client.client_id)
        if "error" in result:
            raise TokenError("invalid_grant", "The authorization code is used, expired or no longer valid.")
        expires_at = result["expires_at"]
        return OAuthToken(access_token=result["token"], token_type="Bearer",
                          expires_in=None if expires_at is None else max(int(float(expires_at) - time.time()), 1))

    async def load_refresh_token(self, client, refresh_token):  # 第一版不发刷新令牌
        return None

    async def exchange_refresh_token(self, client, refresh_token, scopes):
        raise TokenError("invalid_grant", "Refresh tokens are not issued; log in again.")

    async def load_access_token(self, token):  # 令牌由 world 的 HTTP 面按库校验；吊销不经这里查令牌
        return None

    async def revoke_token(self, token: AccessToken) -> None:
        """吊销呈交的令牌；client_id 是请求里核过身份的客户端，数据库只在令牌是它领的时才吊销。"""
        await _off_loop(login_accounts.revoke, token.token, token.client_id)


def _revocation(provider: WorldProvider):
    """RFC 7009 端点。mcp 库的 RevocationHandler 要求表单带 client_secret 字段，public client 不带就答 400；
    这里用库的 ClientAuthenticator 核客户端，client_secret 可省，令牌是否存在、是谁的都答 200。"""
    authenticator = ClientAuthenticator(provider)
    headers = {"Cache-Control": "no-store", "Pragma": "no-cache"}

    async def revoke(request: Request) -> Response:
        try:
            client = await authenticator.authenticate_request(request)
        except AuthenticationError as error:
            return JSONResponse({"error": "invalid_client", "error_description": error.message}, 401, headers)
        token = (await request.form()).get("token")
        if not isinstance(token, str) or not token:
            return JSONResponse({"error": "invalid_request", "error_description": "token is required"}, 400, headers)
        try:
            await provider.revoke_token(AccessToken(token=token, client_id=client.client_id, scopes=[]))
        except GovernedError:
            return JSONResponse({"error": "temporarily_unavailable"}, 503, headers)
        return Response(status_code=200, headers=headers)

    # 同库的 /token：CORS 在最外层（含 OPTIONS 预检），里面限请求体大小。
    return CORSMiddleware(RequestBodyLimitMiddleware(request_response(revoke), DEFAULT_MAX_REQUEST_BODY_SIZE),
                          allow_origins="*", allow_methods=["POST", "OPTIONS"], allow_headers=[MCP_PROTOCOL_VERSION_HEADER])


def _authorization(provider: WorldProvider, issuer: str):
    """/authorize 用库的 AuthorizationHandler；它把错误跳回客户端时（RFC 6749 §4.1.2.1，查询串带 error）补上 iss（RFC 9207）。
    跳到本服务登录页的那一跳和直接答 400 的错误不动。
    client_id 是 https 地址的（CIMD，#42）先备好库里的那一行；不在白名单、文档不合格或抓不到，直接答 400 invalid_client，
    不跳往客户端（草案 §6.1）。库的处理器之后经 get_client 读到的就是这一行。表单由 Starlette 缓存，处理器再读一次没事。"""
    handler = AuthorizationHandler(provider)
    headers = {"Cache-Control": "no-store"}

    def invalid_client(description: str) -> Response:
        return JSONResponse({"error": "invalid_client", "error_description": description}, 400, headers)

    async def authorize(request: Request) -> Response:
        params = request.query_params if request.method == "GET" else await request.form()
        client_id = params.get("client_id")
        if isinstance(client_id, str) and client_id.startswith("https://"):
            if cimd.client_id_url(client_id, issuer) is None:
                return invalid_client("This client_id URL is not accepted by this server.")
            try:
                ready = await provider.cimd_ready(client_id)
            except GovernedError:
                return JSONResponse({"error": "temporarily_unavailable"}, 503, headers)
            if not ready:
                return invalid_client("The client metadata document could not be fetched or is not valid.")
        response = await handler.handle(request)
        location = urlsplit(response.headers.get("location", ""))
        if "error" in parse_qs(location.query):
            query = "&".join(filter(None, (location.query, urlencode({"iss": issuer}))))
            response.headers["location"] = urlunsplit(location._replace(query=query))
        return response

    # 同库的 /authorize：不开 CORS，限请求体大小。
    return RequestBodyLimitMiddleware(request_response(authorize), DEFAULT_MAX_REQUEST_BODY_SIZE)


# 页面样式：配色取自 World Capture 桌面组件（packages/world-capture-host/app/style.css），系统是深色时换深色一套。
# CSP 只放行内联样式，所以不加载字体、图片与脚本，标识与图标是内联 SVG。
# 确认页上地址加粗、客户端名放进不加粗的灰框（等宽字、方向隔离），见 _consent_form。
_STYLE = """:root{color-scheme:light;--ground:#eef4f7;--surface:#fff;--raised:#f4f8fa;--field:#fff;--border:#dbe6ec;
--control:#c3d3dc;--control-hover:#9fb6c3;--text:#123348;--muted:#5c7483;--primary:#18546b;--primary-down:#113f51;
--on-primary:#fff;--link-line:#9fb6c3;--warn:#87500f;--bad:#8c1d18;--bad-bg:#fdf0ee;--chip:#e8eff3;--chip-line:#c3d3dc}
@media (prefers-color-scheme:dark){:root{color-scheme:dark;--ground:#0d1012;--surface:#161a1d;--raised:#1d2226;--field:#111417;
--border:#262c31;--control:#38414a;--control-hover:#4f5b66;--text:#e6eef2;--muted:#9aabb6;--primary:#7cc0d6;
--primary-down:#9dd2e3;--on-primary:#06222c;--link-line:#4f6f7c;--warn:#f0b866;--bad:#ffb4a9;--bad-bg:#3a1f1c;
--chip:#22292e;--chip-line:#3a444c}}
*{box-sizing:border-box}
html{-webkit-text-size-adjust:100%}
body{margin:0;min-height:100vh;display:flex;background:var(--ground);color:var(--text);
font:15px/1.6 -apple-system,BlinkMacSystemFont,"Segoe UI","PingFang SC","Hiragino Sans GB","Microsoft YaHei",system-ui,sans-serif}
.frame{width:100%;max-width:432px;margin:auto;padding:24px 16px 72px}
.bar{display:flex;align-items:center;justify-content:center;gap:10px;height:56px;margin-bottom:12px}
.mark{flex:none}.mark circle{fill:var(--primary)}.mark path{stroke:var(--on-primary)}
.word{font-size:20px;font-weight:700;letter-spacing:-.02em}
.sheet{background:var(--surface);border:1px solid var(--border);border-radius:16px;padding:36px 32px 32px}
h1{margin:0 0 24px;font-size:24px;line-height:1.3;font-weight:600}
p{margin:0}
.context{margin-bottom:24px;padding:14px 16px;background:var(--raised);border-radius:12px;font-size:13px;line-height:1.5}
.label{display:block;color:var(--muted)}
.address{font-weight:600;overflow-wrap:anywhere}
.destination .address{display:block;margin-top:2px;font-size:16px;line-height:1.45}
.destination+.destination{margin-top:8px}
.client{font-family:ui-monospace,SFMono-Regular,Menlo,Consolas,monospace;font-size:12.5px;font-weight:normal;color:var(--text);
background:var(--chip);border:1px solid var(--chip-line);border-radius:6px;padding:1px 6px;
overflow-wrap:anywhere;unicode-bidi:isolate;-webkit-box-decoration-break:clone;box-decoration-break:clone}
.warn{display:flex;gap:6px;align-items:flex-start;margin-top:8px;color:var(--warn)}
.warn svg,.alert svg{flex:none;margin-top:2px}
.lead{margin-bottom:12px}
.field+.field{margin-top:16px}
label{display:block;margin:0 0 6px;font-size:13px;font-weight:500}
input[type=email],input[type=password]{display:block;width:100%;height:46px;padding:0 14px;font:inherit;font-size:16px;
color:var(--text);background:var(--field);border:1px solid var(--control);border-radius:10px;transition:border-color .15s}
input[type=email]:hover,input[type=password]:hover{border-color:var(--control-hover)}
.hint{margin-top:6px;color:var(--muted);font-size:12.5px}
input:focus-visible,button:focus-visible,a:focus-visible,.choice:focus-within{outline:2px solid var(--primary);outline-offset:2px}
input[type=email]:focus-visible,input[type=password]:focus-visible{outline-offset:0;border-color:var(--primary)}
fieldset{margin:0;padding:0;border:0;min-width:0}
.sr{position:absolute;width:1px;height:1px;overflow:hidden;clip:rect(0 0 0 0);white-space:nowrap}
.choice{display:flex;gap:12px;align-items:flex-start;padding:14px 16px;border:1px solid var(--border);border-radius:10px;cursor:pointer}
.choice+.choice{margin-top:8px}
.choice:hover{background:var(--raised)}
.choice:has(input:checked){border-color:var(--primary);background:var(--raised)}
.choice input{flex:none;width:18px;height:18px;margin:3px 0 0;accent-color:var(--primary)}
.choice input:focus-visible{outline:none}
.name{display:block;font-weight:600;overflow-wrap:anywhere}
.meta{display:block;color:var(--muted);font-size:13px}
.actions{display:flex;gap:10px;margin-top:24px}
button{display:inline-flex;flex:1;align-items:center;justify-content:center;min-height:46px;padding:0 20px;font:inherit;
font-weight:600;border-radius:10px;border:1px solid transparent;cursor:pointer;
transition:background-color .15s,border-color .15s,transform .1s}
button:active{transform:translateY(1px)}
a.button{display:inline-flex;flex:1;align-items:center;justify-content:center;min-height:46px;padding:0 20px;font-weight:600;
border-radius:10px;border:1px solid transparent;text-decoration:none}
.or{margin:20px 0 4px;text-align:center;color:var(--muted);font-size:13px}
.union{display:block;margin-top:4px;font-family:ui-monospace,SFMono-Regular,Menlo,Consolas,monospace;overflow-wrap:anywhere}
.primary{background:var(--primary);color:var(--on-primary)}
.primary:hover{background:var(--primary-down)}
.secondary{background:var(--surface);color:var(--primary);border-color:var(--control)}
.secondary:hover{background:var(--raised);border-color:var(--control-hover)}
.stack{flex-direction:column}
a.idp{gap:10px;background:#fff;color:#1f1f1f;border-color:#747775}
a.idp:hover{background:#f2f2f2}
@media (prefers-color-scheme:dark){a.idp{background:#131314;color:#e3e3e3;border-color:#8e918f}a.idp:hover{background:#1f1f20}}
a{color:var(--primary);text-underline-offset:3px;text-decoration-color:var(--link-line)}
a:hover{text-decoration-color:currentColor}
.links{display:flex;flex-wrap:wrap;justify-content:center;gap:4px 10px;margin-top:20px;font-size:13.5px;color:var(--muted)}
.links a{text-decoration:none}.links a:hover{text-decoration:underline}
.alert{display:flex;gap:10px;align-items:flex-start;margin-bottom:20px;padding:12px 14px;font-size:13.5px;line-height:1.55;
color:var(--bad);background:var(--bad-bg);border-radius:10px}
.alert-title{display:block;font-weight:600}
.sheet>p+p{margin-top:8px}
.pairing{margin-bottom:16px;padding:16px;text-align:center;font-family:ui-monospace,SFMono-Regular,Menlo,Consolas,monospace;
font-size:28px;font-weight:700;letter-spacing:.08em;background:var(--raised);border-radius:12px;user-select:all}
@media (max-width:519px){body{display:block;background:var(--surface)}.frame{max-width:none;padding:0 20px 48px}
.bar{justify-content:flex-start;margin:0}.sheet{border:0;border-radius:0;padding:16px 0 0}h1{font-size:22px}}
@media (prefers-reduced-motion:reduce){*{transition:none!important}}"""
# 标识：world 的 w 写在一枚实心圆（地球）里。
_MARK = ('<svg class="mark" width="28" height="28" viewBox="0 0 28 28" aria-hidden="true"><circle cx="14" cy="14" r="14"/>'
         '<path d="M7.4 10.2 10.3 18l3.7-6.9 3.7 6.9 2.9-7.8" fill="none" stroke-width="2.3" stroke-linecap="round" '
         'stroke-linejoin="round"/></svg>')
_ICON = '<svg width="16" height="16" viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.6" aria-hidden="true">'
_WARN = f'{_ICON}<path d="M8 1.8 15 14H1z" stroke-linejoin="round"/><path d="M8 6.2v3.6M8 11.6v.1"/></svg>'
_ALERT = f'{_ICON}<circle cx="8" cy="8" r="6.5"/><path d="M8 4.6v4.2M8 11v.1"/></svg>'
# Google 的四色 G 与 Microsoft 的四色方块，照两家的品牌规范；按钮白底灰边（深色时深底），见 .idp。
_LOGOS = {
    "google": ('<svg width="18" height="18" viewBox="0 0 48 48" aria-hidden="true">'
               '<path fill="#EA4335" d="M24 9.5c3.54 0 6.71 1.22 9.21 3.6l6.85-6.85C35.9 2.38 30.47 0 24 0 14.62 0 6.51 '
               '5.38 2.56 13.22l7.98 6.19C12.43 13.72 17.74 9.5 24 9.5z"/>'
               '<path fill="#4285F4" d="M46.98 24.55c0-1.57-.15-3.09-.38-4.55H24v9.02h12.94c-.58 2.96-2.26 5.48-4.78 '
               '7.18l7.73 6c4.51-4.18 7.09-10.36 7.09-17.65z"/>'
               '<path fill="#FBBC05" d="M10.53 28.59c-.48-1.45-.76-2.99-.76-4.59s.27-3.14.76-4.59l-7.98-6.19C.92 16.46 0 '
               '20.12 0 24c0 3.88.92 7.54 2.56 10.78l7.97-6.19z"/>'
               '<path fill="#34A853" d="M24 48c6.48 0 11.93-2.13 15.89-5.81l-7.73-6c-2.15 1.45-4.92 2.3-8.16 2.3-6.26 '
               '0-11.57-4.22-13.47-9.91l-7.98 6.19C6.51 42.62 14.62 48 24 48z"/></svg>'),
    "microsoft": ('<svg width="18" height="18" viewBox="0 0 21 21" aria-hidden="true">'
                  '<path fill="#F25022" d="M1 1h9v9H1z"/><path fill="#7FBA00" d="M11 1h9v9h-9z"/>'
                  '<path fill="#00A4EF" d="M1 11h9v9H1z"/><path fill="#FFB900" d="M11 11h9v9h-9z"/></svg>'),
}


def _page(title: str, body: str, csrf: str, status: int = 200, head: str = "") -> HTMLResponse:
    document = f"""<!doctype html><html lang="zh-CN"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><title>{html.escape(title)} · world</title>{head}
<style>{_STYLE}</style>
</head><body><div class="frame"><header class="bar">{_MARK}<span class="word">world</span></header>
<main class="sheet"><h1>{html.escape(title)}</h1>{body}</main></div></body></html>"""
    response = HTMLResponse(document, status_code=status, headers=_HEADERS)
    response.set_cookie(CSRF, csrf, httponly=True, samesite="strict", path="/oauth",
                        secure=_SETTINGS.get("https", False))
    return response


_SETTINGS: dict[str, Any] = {}  # routes() 设一次：对外地址是 https 时 cookie 带 Secure；issuer 给成功跳转带 iss


def _hidden(values: dict[str, str]) -> str:
    return "".join(f'<input type="hidden" name="{html.escape(key)}" value="{html.escape(value)}">'
                   for key, value in values.items())


def _pending(source: Any) -> dict[str, str]:
    """待办的授权参数（查询串或表单里），只取认识的字段、限长。"""
    return {key: str(source.get(key, ""))[:2000] for key in PENDING if source.get(key)}


def _error(message: str | None, detail: str = "") -> str:
    """出错提示：第一句是出了什么事，其后（如“连续输错 10 次会锁 15 分钟”）是接下来怎么办；detail 另起一行等宽显示。"""
    if not message:
        return ""
    head, stop, rest = message.partition("。")
    text = f'<span class="alert-title">{html.escape(head + stop)}</span>{html.escape(rest)}' if rest else html.escape(message)
    if detail:
        text += f'<span class="union">{html.escape(detail)}</span>'
    return f'<div class="alert" role="alert">{_ALERT}<p>{text}</p></div>'


def _link(path: str, query: dict[str, str]) -> str:
    return f"{path}?{urlencode(query)}" if query else path


def _external_buttons(pending: dict[str, str], purpose: str) -> list[str]:
    """配了的外部账号各一个按钮，带着待办；「第一次使用」页上的那组带 purpose=enroll。"""
    query, verb = ({**pending, "purpose": "enroll"}, "继续") if purpose == "enroll" else (pending, "登录")
    return [f'<a class="button idp" href="{html.escape(_link(f"/oauth/{name}/start", query))}">{_LOGOS[name]}'
            f'<span>使用 {provider.label} 账号{verb}</span></a>'
            for name, provider in external_login.PROVIDERS.items() if external_login.settings(name) is not None]


def _choices(buttons: list[str]) -> str:
    return f'<div class="actions stack">{"".join(buttons)}</div><p class="or">或用邮箱和密码</p>' if buttons else ""


async def _login_form(pending: dict[str, str], csrf: str, message: str | None = None, status: int = 200,
                      detail: str = "", held: str | None = None) -> HTMLResponse:
    """登录页。held 是带着 hold cookie 来的那家：页面说登录后会连上它，不出外部账号的按钮（只有密码与飞书登录会连）。"""
    setup = _link("/oauth/setup", pending)
    enroll = _link("/oauth/enroll", pending)
    buttons, notice = [], ""
    if feishu_login.settings() is not None:
        buttons.append(f'<a class="button primary" href="{html.escape(_link("/oauth/feishu/start", pending))}">用飞书登录</a>')
    if held is None:
        buttons += _external_buttons(pending, "login")
    else:
        label = external_login.PROVIDERS[held].label
        notice = (f'<div class="context"><p>在这页登录以后，会把刚才的 {label} 账号连到这个 world 账号。</p>'
                  f'<p><a href="{html.escape(_link("/oauth/login", {**pending, "hold": "drop"}))}">不连了</a></p></div>')
    body = f"""{_error(message, detail)}{notice}{_choices(buttons)}<form method="post" action="/oauth/login">{_hidden({**pending, "csrf": csrf})}
<div class="field"><label for="email">邮箱</label><input id="email" name="email" type="email" autocomplete="username" required></div>
<div class="field"><label for="password">密码</label><input id="password" name="password" type="password" autocomplete="current-password" required></div>
<div class="actions"><button class="{"secondary" if buttons else "primary"}" type="submit">登录</button></div></form>
<p class="links"><a href="{html.escape(enroll)}">第一次使用</a><span aria-hidden="true">·</span><a href="{html.escape(setup)}">用管理员给的邀请码设密码</a><span aria-hidden="true">·</span><a href="/oauth/password">改密码</a></p>"""
    return _page("登录", body, csrf, status)


async def _csrf_ok(request: Request) -> tuple[Any, str] | None:
    form = await request.form()
    cookie, field = request.cookies.get(CSRF, ""), str(form.get("csrf", ""))
    if not cookie or not secrets.compare_digest(cookie, field):
        return None
    return form, secrets.token_urlsafe(24)


def _request(pending: dict[str, str], scope_id: str) -> tuple:
    """落码或确认时交给库核对的待办请求：scope、client、跳转地址、是否显式、PKCE challenge、resource。"""
    return (scope_id, pending.get("client_id", ""), pending.get("redirect_uri", ""),
            pending.get("redirect_uri_provided_explicitly") == "1", pending.get("code_challenge", ""),
            pending.get("resource") or None)


def _redirect(pending: dict[str, str], code: str, csrf: str) -> Response:
    target = construct_redirect_uri(pending["redirect_uri"], code=code, state=pending.get("state") or None,
                                    iss=_SETTINGS["issuer"])
    if urlsplit(target).scheme in ("http", "https"):
        return RedirectResponse(target, status_code=303, headers=_HEADERS)
    refresh = f'<meta http-equiv="refresh" content="0;url={html.escape(target)}">'
    return _page("授权成功", "<p>可以关掉这个页面，回到发起请求的应用。</p>", csrf, head=refresh)


async def _failed(pending: dict[str, str], csrf: str, result: dict) -> HTMLResponse:
    return await _login_form(pending, csrf, _FAILED.get(result["error"], "登录没成功，重新试一次。"), 400)


async def _finish(request: Request, pending: dict[str, str], ticket: str, scope_id: str, csrf: str) -> Response:
    """票据换授权码，跳回客户端；跳转地址不是本机的、或客户端是 CIMD 的（#42），先换一张确认票据、出确认页。库不可用答 503。"""
    if not pending.get("client_id") or not pending.get("code_challenge"):
        return _page("已登录", "<p>这次登录不是从 Codex 或 Claude Code 发起的，没有要跳回的地方。</p>", csrf)
    try:
        if pending["client_id"].startswith("https://") or not loopback_redirect(pending.get("redirect_uri", "")):
            result = await _off_loop(login_accounts.consent_prepare, ticket, *_request(pending, scope_id),
                                     pending.get("state", ""))
            return await _failed(pending, csrf, result) if "error" in result else _consent_form(pending, scope_id, result, csrf)
        result = await _off_loop(login_accounts.authorize, ticket, *_request(pending, scope_id))
    except GovernedError:
        return await _login_form(pending, csrf, "world 暂时不可用，过一会儿再试。", 503)
    return await _failed(pending, csrf, result) if "error" in result else _redirect(pending, result["code"], csrf)


_LEVELS = {"full": "full，可读可写", "read": "read，只读"}
# 只有本机跳转地址的客户端，本机上的任何程序都能冒用它的名义（MCP 安全规范 §Localhost Redirect URI Risks 的 SHOULD）。
# 确认页上的本机地址只来自 CIMD 客户端：DCR 客户端的本机跳转不出确认页。
_LOCAL_WARNING = "本机地址：这台电脑上的任何程序都能借这个客户端的名义发起登录"


def _consent_form(pending: dict[str, str], scope_id: str, prepared: dict, csrf: str) -> HTMLResponse:
    """确认页。CIMD 客户端（#42）在地址前多一行 client_id 的主机：world 抓过、核过，比自报的名字可信（草案 §10.6）。"""
    name = html.escape(client_label({"client_name": prepared.get("client_name")}, pending["client_id"]))
    level = html.escape(_LEVELS.get(str(prepared.get("access_level")), str(prepared.get("access_level"))))
    shown = html.escape(destination(pending["redirect_uri"]))
    requester = ""
    if pending["client_id"].startswith("https://"):
        host = html.escape(urlsplit(pending["client_id"]).hostname or pending["client_id"])
        requester = (f'<p class="destination"><span class="label">发起请求的客户端</span>'
                     f'<strong class="address">{host}</strong></p>')
    warning = _LOCAL_WARNING if loopback_redirect(pending["redirect_uri"]) else "不是本机地址"
    body = f"""<div class="context">{requester}<p class="destination"><span class="label">授权码将送到</span><strong class="address">{shown}</strong></p>
<p class="warn">{_WARN}<span>{warning}</span></p></div>
<p class="lead"><span class="client">{name}</span> 请求以你的身份访问 world（权限：{level}）。不认识上面的地址就拒绝。</p>
<form method="post" action="/oauth/login/consent">{_hidden({**pending, "csrf": csrf, "consent": prepared["consent"],
                                                            "scope_id": scope_id})}
<div class="actions"><button class="secondary" type="submit" name="decision" value="deny" autofocus>拒绝</button>
<button class="primary" type="submit" name="decision" value="allow">允许</button></div></form>"""
    return _page("确认授权", body, csrf)


async def consent(request: Request) -> Response:
    """确认页的答复：只有明确点了“允许”才落授权码；别的一律当拒绝，用掉确认票据，不跳转。"""
    checked = await _csrf_ok(request)
    if checked is None:
        return await _login_form({}, secrets.token_urlsafe(24), "页面过期了，重新登录。", 400)
    form, csrf = checked
    pending, ticket = _pending(form), str(form.get("consent", ""))
    try:
        if form.get("decision") != "allow":
            await _off_loop(login_accounts.consent_deny, ticket)
            return _page("已拒绝", "<p>没有发出授权码，也没有跳回发起请求的一方。可以关掉这个页面。</p>", csrf)
        result = await _off_loop(login_accounts.consent_allow, ticket, *_request(pending, str(form.get("scope_id", ""))),
                                 pending.get("state", ""))
    except GovernedError:
        return await _login_form(pending, csrf, "world 暂时不可用，过一会儿再试。", 503)
    return await _failed(pending, csrf, result) if "error" in result else _redirect(pending, result["code"], csrf)


async def _signed_in(request: Request, pending: dict[str, str], result: dict, csrf: str) -> Response:
    if "error" in result:
        return await _failed(pending, csrf, result)
    scopes = result["scopes"]
    if not scopes:
        return await _login_form(pending, csrf, "这个账号现在没有能进的公司（身份停用或角色到期）。找管理员。", 403)
    if len(scopes) == 1:
        return await _finish(request, pending, result["ticket"], scopes[0]["scope_id"], csrf)
    # 每家公司一行单选（字段仍是 scope_id，默认选第一家，和原来的下拉框一样）：公司在上，下面是你在那里的身份与权限。
    # 公司显示控制面设的公司名（A27）；还没设的照旧显示 tenant_id。
    options = "".join(f'<label class="choice"><input type="radio" name="scope_id" value="{html.escape(item["scope_id"])}"'
                      f'{" checked" if index == 0 else ""} required><span><span class="name">'
                      f'{html.escape(str(item.get("company_name") or item["tenant_id"]))}'
                      f'</span><span class="meta">{html.escape(str(item["display_name"]))} · '
                      f'{"只读" if item["access_level"] == "read" else "可读可写"}</span></span></label>'
                      for index, item in enumerate(scopes))
    body = f"""<form method="post" action="/oauth/login/scope">{_hidden({**pending, "csrf": csrf, "ticket": result["ticket"]})}
<fieldset><legend class="sr">选公司</legend>{options}</fieldset>
<div class="actions"><button class="primary" type="submit">继续</button></div></form>"""
    return _page("选公司", body, csrf)


HOLD = "world_external_hold"


def _host_only(name: str, path: str) -> tuple[str, str]:
    """外部账号登录的 hold 与 state cookie 的名字和路径（ADR-0032「接受的风险」第三条）：对外地址是 https 时加 __Host-
    前缀、路径 /，浏览器只收本主机发的、带 Secure、不带 Domain 的，兄弟子域名写不进来；http（本机演示）照旧。"""
    return (f"__Host-{name}", "/") if _SETTINGS.get("https", False) else (name, path)


def _held(request: Request) -> tuple[str, str] | None:
    """刚核过、还没连上账号的外部身份：hold cookie 的值是 <家>.<口令>，交回 (家, 口令)。"""
    provider, _, hold = request.cookies.get(_host_only(HOLD, "/oauth")[0], "").partition(".")
    return (provider, hold) if provider in external_login.PROVIDERS and hold else None


def _forget_hold(response: Response) -> Response:
    name, path = _host_only(HOLD, "/oauth")
    response.delete_cookie(name, path=path, secure=_SETTINGS.get("https", False), httponly=True, samesite="lax")
    return response


async def _signed_in_linking(request: Request, pending: dict[str, str], result: dict, csrf: str,
                             held: tuple[str, str] | None) -> Response:
    """密码或飞书登录对了以后：带着 hold 就先把那个外部身份连到这个账号（账号得有能进的公司），连不上就停在登录页说明白、
    不往下走。hold 连上或连不上都清掉；库不可用时留着。没带 hold 照常往下走。"""
    if held is None:
        return await _signed_in(request, pending, result, csrf)
    if result["scopes"]:
        try:
            linked = await _off_loop(login_accounts.external_link, held[1], held[0], result["ticket"])
        except GovernedError:
            return await _login_form(pending, csrf, "world 暂时不可用，过一会儿再试。", 503, held=held[0])
        if "error" in linked:
            return _forget_hold(await _login_form(pending, csrf, _external_text(linked["error"], held[0]), 409))
    return _forget_hold(await _signed_in(request, pending, result, csrf))


async def login(request: Request) -> Response:
    held = _held(request)
    shown = held and held[0]
    if request.method == "GET":
        pending = _pending(request.query_params)
        if request.query_params.get("hold") == "drop":
            return _forget_hold(await _login_form(pending, secrets.token_urlsafe(24)))
        return await _login_form(pending, secrets.token_urlsafe(24), held=shown)
    checked = await _csrf_ok(request)
    if checked is None:
        return await _login_form(_pending(request.query_params), secrets.token_urlsafe(24), "页面过期了，重新填一次。", 400,
                                 held=shown)
    form, csrf = checked
    pending = _pending(form)
    try:
        result = await _off_loop(login_accounts.check, str(form.get("email", "")), str(form.get("password", "")),
                                 request.client.host if request.client else "unknown")
    except GovernedError:
        return await _login_form(pending, csrf, "world 暂时不可用，过一会儿再试。", 503, held=shown)
    if "error" in result:
        return await _login_form(pending, csrf, _FAILED.get(result["error"], "登录没成功，重新试一次。"), 400, held=shown)
    return await _signed_in_linking(request, pending, result, csrf, held)


async def choose_scope(request: Request) -> Response:
    checked = await _csrf_ok(request)
    if checked is None:
        return await _login_form({}, secrets.token_urlsafe(24), "页面过期了，重新登录。", 400)
    form, csrf = checked
    try:
        return await _finish(request, _pending(form), str(form.get("ticket", "")), str(form.get("scope_id", "")), csrf)
    except GovernedError:
        return await _login_form(_pending(form), csrf, "world 暂时不可用，过一会儿再试。", 503)


async def _setup_form(pending: dict[str, str], csrf: str, message: str | None = None, status: int = 200) -> HTMLResponse:
    login = f"/oauth/login?{urlencode(pending)}" if pending else "/oauth/login"
    body = f"""{_error(message)}<form method="post" action="/oauth/setup">{_hidden({**pending, "csrf": csrf})}
<div class="field"><label for="invite">邀请码</label><input id="invite" name="invite" type="password" autocomplete="off" required></div>
<div class="field"><label for="password">新密码</label>
<input id="password" name="password" type="password" autocomplete="new-password" required aria-describedby="password-hint">
<p class="hint" id="password-hint">至少 8 个字符</p></div>
<div class="field"><label for="again">再输一遍</label><input id="again" name="again" type="password" autocomplete="new-password" required></div>
<div class="actions"><button class="primary" type="submit">设密码</button></div></form>
<p class="links"><a href="{html.escape(login)}">已有密码，去登录</a></p>"""
    return _page("用邀请码设密码", body, csrf, status)


async def setup(request: Request) -> Response:
    if request.method == "GET":
        return await _setup_form(_pending(request.query_params), secrets.token_urlsafe(24))
    checked = await _csrf_ok(request)
    if checked is None:
        return await _setup_form(_pending(request.query_params), secrets.token_urlsafe(24), "页面过期了，重新填一次。", 400)
    form, csrf = checked
    pending, password = _pending(form), str(form.get("password", ""))
    if password != str(form.get("again", "")):
        return await _setup_form(pending, csrf, "两次输的密码不一样。", 400)
    problem = login_accounts.password_problem(password)
    if problem:
        return await _setup_form(pending, csrf, problem, 400)
    host = request.client.host if request.client else "unknown"
    try:
        result = await _off_loop(login_accounts.setup, str(form.get("invite", "")), password, host)
        if "error" in result:
            return await _setup_form(pending, csrf, _FAILED.get(result["error"], "没设成，重新试一次。"), 400)
        if not pending:
            return _page("密码设好了", f"<p>{html.escape(result['email'])} 的密码设好了。回到 Codex 或 Claude Code 登录即可。</p>", csrf)
        checked_in = await _off_loop(login_accounts.check, result["email"], password, host)
    except GovernedError:
        return await _setup_form(pending, csrf, "world 暂时不可用，过一会儿再试。", 503)
    return await _signed_in(request, pending, checked_in, csrf)


_EMAIL = TypeAdapter(Email)
_ENROLL_FAILED = {"LOGIN_RATE_LIMITED": "试得太频繁了，过一分钟再来。",
                  "ENROLL_UNAVAILABLE": "现在办不了，过一会儿再试，或者找管理员。"}


async def _enroll_form(pending: dict[str, str], csrf: str, message: str | None = None, status: int = 200) -> HTMLResponse:
    login = _link("/oauth/login", pending)
    body = f"""{_error(message)}{_choices(_external_buttons(pending, "enroll"))}<form method="post" action="/oauth/enroll">{_hidden({**pending, "csrf": csrf})}
<div class="field"><label for="email">邮箱</label><input id="email" name="email" type="email" autocomplete="username" required></div>
<div class="field"><label for="password">密码</label>
<input id="password" name="password" type="password" autocomplete="new-password" required aria-describedby="password-hint">
<p class="hint" id="password-hint">至少 8 个字符</p></div>
<div class="field"><label for="again">再输一遍</label><input id="again" name="again" type="password" autocomplete="new-password" required></div>
<div class="actions"><button class="primary" type="submit">拿配对码</button></div></form>
<p class="links"><a href="{html.escape(login)}">已有账号，去登录</a></p>"""
    return _page("第一次使用", body, csrf, status)


def _external_enroll_form(pending: dict[str, str], csrf: str, provider: str, email: str = "", message: str | None = None,
                          status: int = 200) -> HTMLResponse:
    """第一次使用，用刚核过、还没连上账号的外部身份（hold）：只填邮箱，邮箱预填提供方给的（只是方便，不当真）。"""
    label = external_login.PROVIDERS[provider].label
    body = f"""{_error(message)}<div class="context"><p>用刚才的 {label} 账号申请，不设密码。</p></div>
<form method="post" action="/oauth/enroll/external">{_hidden({**pending, "csrf": csrf})}
<div class="field"><label for="email">邮箱</label>
<input id="email" name="email" type="email" autocomplete="email" value="{html.escape(email)}" required aria-describedby="email-hint">
<p class="hint" id="email-hint">管理员开通时要填这个邮箱</p></div>
<div class="actions"><button class="primary" type="submit">拿配对码</button></div></form>
<p class="links"><a href="{html.escape(_link("/oauth/enroll", {**pending, "hold": "drop"}))}">不用 {label} 账号，设密码</a><span aria-hidden="true">·</span><a href="{html.escape(_link("/oauth/login", pending))}">已有账号，去登录</a></p>"""
    return _page("第一次使用", body, csrf, status)


def _pairing_page(pending: dict[str, str], csrf: str, code: str, how: str) -> HTMLResponse:
    body = f"""<p class="pairing">{html.escape(code)}</p>
<p>7 天内有效。管理员把你加进公司后，回登录页{html.escape(how)}登录。</p>
<p class="links"><a href="{html.escape(_link("/oauth/login", pending))}">回登录页</a></p>"""
    return _page("把配对码交给管理员", body, csrf)


async def enroll(request: Request) -> Response:
    """第一次使用：填邮箱、设密码，拿一个 7 天有效的配对码交给管理员。不看这个邮箱有没有账号，页面不当探测器。
    带着 hold 来的出外部身份那一版（只填邮箱）；hold=drop 清掉 hold、回到设密码这一版。"""
    if request.method == "GET":
        pending, held = _pending(request.query_params), _held(request)
        if request.query_params.get("hold") == "drop":
            return _forget_hold(await _enroll_form(pending, secrets.token_urlsafe(24)))
        if held is not None:
            return _external_enroll_form(pending, secrets.token_urlsafe(24), held[0])
        return await _enroll_form(pending, secrets.token_urlsafe(24))
    checked = await _csrf_ok(request)
    if checked is None:
        return await _enroll_form(_pending(request.query_params), secrets.token_urlsafe(24), "页面过期了，重新填一次。", 400)
    form, csrf = checked
    pending, password = _pending(form), str(form.get("password", ""))
    try:
        email = _EMAIL.validate_python(str(form.get("email", "")))
    except ValidationError:
        return await _enroll_form(pending, csrf, "邮箱格式不对。", 400)
    if password != str(form.get("again", "")):
        return await _enroll_form(pending, csrf, "两次输的密码不一样。", 400)
    problem = login_accounts.password_problem(password, email)
    if problem:
        return await _enroll_form(pending, csrf, problem, 400)
    try:
        result = await _off_loop(login_accounts.enroll, email, password,
                                 request.client.host if request.client else "unknown")
    except GovernedError:
        return await _enroll_form(pending, csrf, "world 暂时不可用，过一会儿再试。", 503)
    if "error" in result:
        return await _enroll_form(pending, csrf, _ENROLL_FAILED.get(result["error"], _ENROLL_FAILED["ENROLL_UNAVAILABLE"]),
                                  400)
    return _pairing_page(pending, csrf, result["pairing_code"], "用这个邮箱和密码")


async def enroll_external(request: Request) -> Response:
    """第一次使用，用外部身份：只填邮箱，拿配对码；hold 用掉以后清 cookie。hold 过期了清掉、回到设密码那一版。"""
    held = _held(request)
    checked = await _csrf_ok(request)
    if checked is None:
        return await _enroll_form(_pending(request.query_params), secrets.token_urlsafe(24), "页面过期了，重新填一次。", 400)
    form, csrf = checked
    pending = _pending(form)
    if held is None:
        return await _enroll_form(pending, csrf, "页面过期了，重新填一次。", 400)
    provider, hold = held
    try:
        email = _EMAIL.validate_python(str(form.get("email", "")))
    except ValidationError:
        return _external_enroll_form(pending, csrf, provider, str(form.get("email", ""))[:254], "邮箱格式不对。", 400)
    try:
        result = await _off_loop(login_accounts.enroll_external, hold, provider, email,
                                 request.client.host if request.client else "unknown")
    except GovernedError:
        return _external_enroll_form(pending, csrf, provider, email, "world 暂时不可用，过一会儿再试。", 503)
    if result.get("error") == "EXTERNAL_EXPIRED":
        return _forget_hold(await _enroll_form(pending, csrf, _external_text("EXTERNAL_EXPIRED", provider), 400))
    if "error" in result:
        return _external_enroll_form(pending, csrf, provider, email,
                                     _ENROLL_FAILED.get(result["error"], _ENROLL_FAILED["ENROLL_UNAVAILABLE"]), 400)
    label = external_login.PROVIDERS[provider].label
    return _forget_hold(_pairing_page(pending, csrf, result["pairing_code"], f"用 {label} 账号"))


def _password_form(csrf: str, message: str | None = None, status: int = 200) -> HTMLResponse:
    body = f"""{_error(message)}<form method="post" action="/oauth/password">{_hidden({"csrf": csrf})}
<div class="field"><label for="email">邮箱</label><input id="email" name="email" type="email" autocomplete="username" required></div>
<div class="field"><label for="current">现在的密码</label><input id="current" name="current" type="password" autocomplete="current-password" required></div>
<div class="field"><label for="password">新密码</label><input id="password" name="password" type="password" autocomplete="new-password" required aria-describedby="password-hint">
<p class="hint" id="password-hint">至少 8 个字符</p></div>
<div class="field"><label for="again">再输一遍</label><input id="again" name="again" type="password" autocomplete="new-password" required></div>
<div class="actions"><button class="primary" type="submit">改密码</button></div></form>
<p class="links">忘了密码，找管理员要邀请码重设。</p>"""
    return _page("改密码", body, csrf, status)


async def change_password(request: Request) -> Response:
    if request.method == "GET":
        return _password_form(secrets.token_urlsafe(24))
    checked = await _csrf_ok(request)
    if checked is None:
        return _password_form(secrets.token_urlsafe(24), "页面过期了，重新填一次。", 400)
    form, csrf = checked
    email, password = str(form.get("email", "")), str(form.get("password", ""))
    if password != str(form.get("again", "")):
        return _password_form(csrf, "两次输的新密码不一样。", 400)
    problem = login_accounts.password_problem(password, email)
    if problem:
        return _password_form(csrf, problem, 400)
    try:
        result = await _off_loop(login_accounts.change_password, email, str(form.get("current", "")), password,
                                 request.client.host if request.client else "unknown")
    except GovernedError:
        return _password_form(csrf, "world 暂时不可用，过一会儿再试。", 503)
    if "error" in result:
        return _password_form(csrf, _FAILED.get(result["error"], "没改成，重新试一次。"), 400)
    return _page("密码改好了", "<p>密码改好了。已经登录的客户端照常可用。</p>", csrf)


FEISHU_COOKIE_PATH = "/oauth/feishu"


def _feishu_cookie(state: str) -> str:
    """每次飞书登录一个 cookie，名字带 state 摘要：两个 Agent 同时登录互不覆盖。"""
    return "world_feishu_" + hashlib.sha256(state.encode("utf-8")).hexdigest()[:16]


async def feishu_start(request: Request) -> Response:
    """存下待办、种 state cookie、302 到飞书。cookie 是 Lax：从飞书跳回来是跨站的顶层 GET，Strict 的不会带上。"""
    pending, csrf = _pending(request.query_params), secrets.token_urlsafe(24)
    config = feishu_login.settings()
    if config is None:
        return await _login_form(pending, csrf, "飞书登录没有开。用邮箱和密码登录。", 404)
    try:
        result = await _off_loop(login_accounts.feishu_start, pending,
                                 request.client.host if request.client else "unknown")
    except GovernedError:
        return await _login_form(pending, csrf, "world 暂时不可用，过一会儿再试。", 503)
    if "error" in result:
        return await _failed(pending, csrf, result)
    response = RedirectResponse(feishu_login.authorization_url(config, result["state"]), status_code=302,
                                headers=_HEADERS)
    response.set_cookie(_feishu_cookie(result["state"]), result["state"], max_age=600, path=FEISHU_COOKIE_PATH,
                        secure=_SETTINGS.get("https", False), httponly=True, samesite="lax")
    return response


async def feishu_callback(request: Request, query: dict[str, list[str]]) -> Response:
    """query 是飞书带回的查询串（访问日志里已抹掉）：只取 state、code、error。Agent 的待办只从库里取。"""
    csrf = secrets.token_urlsafe(24)
    state, code = (query.get("state") or [""])[0], (query.get("code") or [""])[0]
    cookie = request.cookies.get(_feishu_cookie(state), "") if state else ""
    if not state or not cookie or not secrets.compare_digest(cookie, state):
        return await _login_form({}, csrf, "页面过期了，重新登录。", 400)
    host = request.client.host if request.client else "unknown"
    try:
        opened = await _off_loop(login_accounts.feishu_open, state, host)
    except GovernedError:
        return await _login_form({}, csrf, "world 暂时不可用，过一会儿再试。", 503)
    if "error" in opened:
        return await _failed({}, csrf, opened)
    config, failure, person = feishu_login.settings(), None, None
    if config is None:
        failure = "FEISHU_UNAVAILABLE"
    elif not code or query.get("error"):
        failure = "FEISHU_REFUSED"
    else:
        try:
            person = await _off_loop(feishu_login.identity, config, code)
        except feishu_login.FeishuLoginFailure as refused:
            failure = refused.code
    try:
        result = await _off_loop(login_accounts.feishu_login, state, failure, person and person.tenant_key,
                                 person and person.union_id, person and person.enterprise_email)
    except GovernedError:
        response = await _login_form({}, csrf, "world 暂时不可用，过一会儿再试。", 503)
    else:
        pending = _pending(result.get("pending") or {})
        if result.get("error") == "FEISHU_NOT_LINKED":
            response = await _login_form(pending, csrf, _FAILED["FEISHU_NOT_LINKED"], 403, f"union_id：{person.union_id}")
        elif "error" in result:
            response = await _failed(pending, csrf, result)
        else:
            response = await _signed_in_linking(request, pending, result, csrf, _held(request))
    response.delete_cookie(_feishu_cookie(state), path=FEISHU_COOKIE_PATH, secure=_SETTINGS.get("https", False),
                           httponly=True, samesite="lax")
    return response


def _external_cookie(provider: str, state: str) -> tuple[str, str]:
    """每次外部账号登录一个 cookie，名字带 state 摘要（同飞书）；值是 state.nonce.code_verifier。交回 (名字, 路径)。"""
    return _host_only(f"world_{provider}_" + hashlib.sha256(state.encode("utf-8")).hexdigest()[:16], f"/oauth/{provider}")


async def external_start(request: Request, provider: str) -> Response:
    """存下待办与来意（purpose=enroll 是「第一次使用」页来的）、种 state cookie、302 到提供方。没开答 404 回登录表单。"""
    pending, csrf = _pending(request.query_params), secrets.token_urlsafe(24)
    purpose = "enroll" if request.query_params.get("purpose") == "enroll" else "login"
    config = external_login.settings(provider)
    if config is None:
        label = external_login.PROVIDERS[provider].label
        return await _login_form(pending, csrf, f"{label} 登录没有开。用邮箱和密码登录。", 404)
    try:
        result = await _off_loop(login_accounts.external_start, provider, purpose, pending,
                                 request.client.host if request.client else "unknown")
    except GovernedError:
        return await _login_form(pending, csrf, "world 暂时不可用，过一会儿再试。", 503)
    if "error" in result:
        return await _failed(pending, csrf, result)
    nonce, verifier = secrets.token_urlsafe(32), secrets.token_urlsafe(48)
    try:
        target = await _off_loop(external_login.authorization_url, config, result["state"], nonce, verifier)
    except external_login.ExternalLoginFailure as failed:
        return await _login_form(pending, csrf, _external_text(failed.code, provider), 503)
    response = RedirectResponse(target, status_code=302, headers=_HEADERS)
    name, path = _external_cookie(provider, result["state"])
    response.set_cookie(name, f"{result['state']}.{nonce}.{verifier}", max_age=600,
                        path=path, secure=_SETTINGS.get("https", False), httponly=True, samesite="lax")
    return response


async def external_callback(request: Request, query: dict[str, list[str]], provider: str) -> Response:
    """query 是提供方带回的查询串（访问日志里已抹掉）：只取 state、code、error。待办与来意只从库里取。
    已连上的身份和密码登录一样往下走；没连过的种 hold cookie：来意是登录就回登录页说明两条路，是第一次使用就出只填邮箱的表单。"""
    csrf = secrets.token_urlsafe(24)
    state, code = (query.get("state") or [""])[0], (query.get("code") or [""])[0]
    kept = request.cookies.get(_external_cookie(provider, state)[0], "").split(".") if state else []
    if len(kept) != 3 or not secrets.compare_digest(kept[0], state):
        return await _login_form({}, csrf, "页面过期了，重新登录。", 400)
    _, nonce, verifier = kept
    try:
        opened = await _off_loop(login_accounts.external_open, state, provider,
                                 request.client.host if request.client else "unknown")
    except GovernedError:
        return await _login_form({}, csrf, "world 暂时不可用，过一会儿再试。", 503)
    if "error" in opened:
        return await _failed({}, csrf, opened)
    config, failure, person = external_login.settings(provider), None, None
    if config is None:
        failure = "EXTERNAL_UNAVAILABLE"
    elif not code or query.get("error"):
        failure = "EXTERNAL_REFUSED"
    else:
        try:
            person = await _off_loop(external_login.identity, config, code, verifier, nonce)
        except external_login.ExternalLoginFailure as refused:
            failure = refused.code
    try:
        result = await _off_loop(login_accounts.external_login, state, provider, failure, person and person.issuer,
                                 person and person.subject)
    except GovernedError:
        response = await _login_form({}, csrf, "world 暂时不可用，过一会儿再试。", 503)
    else:
        pending = _pending(result.get("pending") or {})
        if result.get("error") == "EXTERNAL_NOT_LINKED":
            if result.get("purpose") == "enroll":
                response = _external_enroll_form(pending, csrf, provider, person.email or "")
            else:
                response = await _login_form(pending, csrf, _external_text("EXTERNAL_NOT_LINKED", provider), 403,
                                             f"{person.issuer} · {person.subject}", held=provider)
            name, path = _host_only(HOLD, "/oauth")
            response.set_cookie(name, f"{provider}.{result['hold']}", max_age=600, path=path,
                                secure=_SETTINGS.get("https", False), httponly=True, samesite="lax")
        elif "error" in result:
            response = await _login_form(pending, csrf, _external_text(result["error"], provider), 400)
        else:
            response = await _signed_in(request, pending, result, csrf)
    name, path = _external_cookie(provider, state)
    response.delete_cookie(name, path=path,
                           secure=_SETTINGS.get("https", False), httponly=True, samesite="lax")
    return response


class _QueryOffTheLog:
    """回调（飞书、Google、Microsoft）的查询串带着一次性授权码：先拿走再交给处理器（handler(request, query=…)），
    uvicorn 的访问日志与请求日志只看到空查询串。"""

    def __init__(self, handler) -> None:
        self.handler = handler

    async def __call__(self, scope, receive, send) -> None:
        raw, scope["query_string"] = scope.get("query_string", b""), b""
        try:
            query = parse_qs(raw.decode("latin-1"), max_num_fields=20)
        except ValueError:
            query = {}
        await request_response(functools.partial(self.handler, query=query))(scope, receive, send)


def routes(public_url: str) -> list[Route]:
    """挂进 API 的路由：mcp 库的授权服务（元数据、/authorize、/token、/register）、本模块的 /revoke、四张页、确认页、
    飞书登录与 Google、Microsoft 登录（没配的那家 start 答 404）。"""
    public = public_url.rstrip("/")
    _SETTINGS["https"] = public.startswith("https://")
    # issuer 按 RFC 8414 逐字比对：AnyUrl 会给没有路径的地址补结尾斜杠，和受保护资源元数据里的地址对不上；
    # AuthSettings 保留原样（mcp 库的做法）。
    issuer = AuthSettings(issuer_url=public, resource_server_url=f"{public}/mcp", required_scopes=[],
                          validate_token_resource=False).issuer_url
    provider = WorldProvider(public)
    registration, revocation = ClientRegistrationOptions(enabled=True), RevocationOptions(enabled=True)
    auth = create_auth_routes(provider, issuer_url=issuer, client_registration_options=registration,
                              revocation_options=revocation)
    # 换掉库的三处：元数据的吊销认证方式补上 public client 用的 none，授权方式只留 authorization_code（不发刷新令牌，
    # ADR-0028），声明授权响应带 iss，宣告 CIMD；/authorize 换成 _authorization，/revoke 换成 _revocation。
    metadata = build_metadata(issuer, None, registration, revocation)
    metadata.revocation_endpoint_auth_methods_supported = ["client_secret_post", "client_secret_basic", "none"]
    metadata.grant_types_supported = ["authorization_code"]
    metadata.authorization_response_iss_parameter_supported = True
    # CIMD（#42）：白名单不空才宣告；客户端要同时看到认证方式里有 none 才走 CIMD。/register 不看这一项，DCR 照旧。
    if cimd.hosts():
        metadata.client_id_metadata_document_supported = True
        metadata.token_endpoint_auth_methods_supported = ["client_secret_post", "client_secret_basic", "none"]
    # 授权响应的 iss 与元数据的 issuer 逐字相同（RFC 9207 §2）：取同一个值。
    _SETTINGS["issuer"] = str(metadata.issuer)
    replaced = {AUTHORIZATION_PATH, REVOCATION_PATH, METADATA_PATH}
    return [*(route for route in auth if route.path not in replaced),
            Route(METADATA_PATH, cors_middleware(MetadataHandler(metadata).handle, ["GET", "OPTIONS"]),
                  methods=["GET", "OPTIONS"]),
            Route(AUTHORIZATION_PATH, _authorization(provider, _SETTINGS["issuer"]), methods=["GET", "POST"]),
            Route(REVOCATION_PATH, _revocation(provider), methods=["POST", "OPTIONS"]),
            Route("/oauth/login", login, methods=["GET", "POST"]),
            Route("/oauth/login/scope", choose_scope, methods=["POST"]),
            Route("/oauth/login/consent", consent, methods=["POST"]),
            Route("/oauth/setup", setup, methods=["GET", "POST"]),
            Route("/oauth/password", change_password, methods=["GET", "POST"]),
            Route("/oauth/enroll", enroll, methods=["GET", "POST"]),
            Route("/oauth/feishu/start", feishu_start, methods=["GET"]),
            Route(feishu_login.CALLBACK_PATH, _QueryOffTheLog(feishu_callback), methods=["GET"]),
            Route("/oauth/enroll/external", enroll_external, methods=["POST"]),
            *(route for name in external_login.PROVIDERS for route in (
                Route(f"/oauth/{name}/start", functools.partial(external_start, provider=name), methods=["GET"]),
                Route(f"/oauth/{name}/callback", _QueryOffTheLog(functools.partial(external_callback, provider=name)),
                      methods=["GET"])))]
