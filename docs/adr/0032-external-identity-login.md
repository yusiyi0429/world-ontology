---
status: accepted
date: 2026-12-05
---

# 远程 MCP 的登录页与「第一次使用」接 Google、Microsoft 账号

ADR-0017 定了远程 MCP 用邮箱加密码登录，ADR-0023 加了飞书，ADR-0022 决定六加了「第一次使用」（`/oauth/enroll`）和配对码。本人 2026-12-05 在 #48 定了下一步（#50）：登录页和「第一次使用」也收 Google、Microsoft 账号。注册只给公司里的新同事，仍走配对码；不按邮箱自动连已有账号；先做这两家，Apple 另票（#51，上公网后再做）；先在本机演示，回调用本机地址。

## 决定

**决定一：外部身份是和密码平级的另一种凭据，只换「核密码」这一步。**
- 登录页多「使用 Google 账号登录」「使用 Microsoft 账号登录」两个按钮，「第一次使用」页多「使用 Google 账号继续」「使用 Microsoft 账号继续」。
- 已连上的身份回来后，发和密码登录一样的一次性票据，列一样的公司。之后的选公司、确认页、授权码、凭证一行不改，同 ADR-0023 决定一。Agent 一侧和插件不用改。
- 按钮照两家的品牌规范：白底灰边（深色模式深底）、左边是官方标志、文字是「使用 X 账号…」。标志是内联 SVG，页面的 CSP 不用改。
- 哪家没配就不出那家的按钮，`/oauth/<家>/start` 答 404 并回到登录表单，默认关，同飞书。

**决定二：只认提供方给的不变 id，存成 `(provider, issuer, subject)`。**
- Google 用 `iss` + `sub`。`iss` 只认 `https://accounts.google.com` 和 `accounts.google.com`，存库时统一成带 https 的写法。Google 的文档要求用 `sub` 当用户的唯一标识，不要用 email：<https://developers.google.com/identity/openid-connect/openid-connect>。
- Microsoft 用 `oid` + `tid`，不用 `sub`。`issuer` 存这枚令牌的 `iss`，它必须正好是 `https://login.microsoftonline.com/{tid}/v2.0`，`tid` 取同一枚令牌的；`subject` 存 `oid`。授权地址用 `/common`，个人账号和公司、学校账号都收。个人账号的 `tid` 固定是 `9188040d-6c67-4c5b-b112-36a304b66dad`。
  - 不选 `sub` 的理由：`sub` 按应用注册成对生成。本人哪天重建 Entra 应用，所有绑定就都失效。
  - `oid` 在同一租户内跨应用不变、不复用，要 `profile` scope。文档：<https://learn.microsoft.com/en-us/entra/identity-platform/id-token-claims-reference>；做授权判断时用 `tid` 加 `oid` 当组合键：<https://learn.microsoft.com/en-us/entra/identity-platform/claims-validation>。
  - `/common` 签出的令牌，`iss` 随登录的租户变，所以不能拿发现文档里的 `issuer` 直接比，只能核「`iss` 与本令牌的 `tid` 对得上」。
- `email`、`preferred_username` 只拿来给「第一次使用」预填邮箱，不进键，不做授权。Microsoft 的文档明说这两项会变、不能用于授权。

**决定三：没连过的身份一律不进，不按邮箱连已有账号。**
- 认人只看决定二的键。外部身份给的邮箱就算等于某个账号的邮箱，也不会登进那个账号，不自动绑。
- 理由：
  - Microsoft 的 `/common` 收任何租户。谁都能建一个租户，租户管理员能给本租户的账号填任意邮箱；Microsoft 也提醒 email 不能用于授权。
  - Google 的文档同样要求不按 email 认人（决定二）。
  - 飞书能按企业邮箱自动绑，是因为企业邮箱只能由本公司的飞书管理员改（ADR-0023 决定二）。这两家没有这个前提。
- 没连过的身份，页面说明它还没连到 world 账号，并给两条路：
  - 已有 world 账号的，在登录页用邮箱和密码（或飞书）登录一次，就连上（决定四）；
  - 还没有的，点「第一次使用」（决定五）；
  - 都不方便的，管理员拿页面上显示的 `issuer · subject` 两串，用控制面 `link-external` 手工连（决定六）。

**决定四：用 hold 跨过「先核外部身份、再登录」这一跳。**
- 回调核过、还没连上的身份，库里记一个 hold（表 `gov_login_external_holds`）。hold 10 分钟有效、只能用一次，库里只存口令的摘要。
- 浏览器拿到 hold cookie：名字 `world_external_hold`，路径 `/oauth`，`SameSite=Lax`、`HttpOnly`，对外地址是 https 时带 `Secure`，值是 `<家>.<口令>`。
- 带着 hold 再开登录页时，页面写明「在这页登录以后，会把刚才的 X 账号连到这个 world 账号」，另给一个「不连了」（清掉 cookie）。这时不出外部账号的按钮，免得两个身份叠在一起。
- 密码或飞书登录对了以后，先用 hold 连到这个账号，再照常往下走：
  - 连时要一张刚发的、没用过的登录票据，确认页的票据不算。票据不用掉，hold 用掉。
  - 只连到连着人的账号，每个连着的 scope 记一条审计 `login_external_linked`（`linked_via` 是 `login`）。
  - 连不上就停在登录页说清楚，不往下走：这个身份已连在别的账号上、这个账号已连着同一家的另一个身份、hold 过期或用过。hold 随之清掉，再登录一次就是普通登录。
- 有了 hold 才不用让人在两个页面之间来回填，也不用把外部身份塞进页面表单。表单里的东西浏览器能改，hold 是库发的一次性口令。

**决定五：「第一次使用」可以用外部身份提申请，不设密码。**
- 从「第一次使用」页点外部账号，回来后（来意 `purpose=enroll` 存在 start 的 state 里，不经查询串）是一张只填邮箱的表单，邮箱预填提供方给的那个，只为方便，不当真。
- 交上去由 `gov_login_enroll_external` 建申请：
  - 申请存外部身份，不存密码。申请表里密码和外部身份正好有一个，表上有约束。
  - 限流、清理、全站 500 条上限、配对码规则都同 0072。
  - 配对码摘要撞了不用掉 hold，API 换个码再试一次。
- 有权的人凭配对码开通登录（ADR-0022 决定六的 `open_login`，签名不变），同一个事务里做三件事：
  - 建没有密码的账号，`email_self_reported` 为真；
  - 写外部身份绑定（`linked_via` 是 `enrollment`）；
  - 记审计。
- 邮箱已有账号照旧拒绝。这个外部身份已经连在别的账号上，答 `EXTERNAL_IDENTITY_LINKED`，整个结构变更回滚。

**决定六：一个账号每家最多连一个身份，一个身份只连一个账号。**
- 表 `gov_login_external_links` 的主键是 `(provider, issuer, subject)`，另有 `(account_id, provider)` 唯一，两条都由表自己守。飞书的 `gov_login_feishu_links` 不动，也不并进来。
- 控制面 `link-external --scope-id --email --provider --issuer --subject --reason` 手工连。`issuer` 必须是那一家的写法，已有就拒，不覆盖。`unlink-external --scope-id --email --provider --reason` 解开。审计事件是 `login_external_linked`（`linked_via` 是 `control_plane`）、`login_external_unlinked`。

**决定七：start 与 callback 的写法，照飞书（ADR-0023 决定五）。**
- start 把 Agent 的待办授权请求和来意存进库：表 `gov_login_external_states`，10 分钟、一次性，只存 state 的摘要，记着是哪一家。然后种一个 cookie：
  - 名字带 state 摘要，路径 `/oauth/<家>`，`SameSite=Lax`、`HttpOnly`，https 时带 `Secure`；
  - 值是 `state.nonce.code_verifier`。
- 跳到提供方时带 `response_type=code`、`scope=openid email profile`、state、nonce，以及 PKCE 的 `code_challenge`（S256）。
- callback 按这个顺序走：
  1. 核 cookie 与查询串里的 state 一致，不一致不碰库；
  2. 经 `gov_login_external_open` 限流，核 state 还活着、是同一家的；
  3. 用 client secret 与 `code_verifier` 换 id_token，按发现文档里 `jwks_uri` 的公钥验签：只认 RS256；
  4. 核 `iss`、`aud`、`exp`、`iat`（留 60 秒钟差）和 `nonce`。Google 的令牌有 `azp` 时，它必须是本应用。
- 发现文档与公钥缓存在进程里，一小时。遇到不认识的 `kid` 重取一次公钥（提供方会轮换钥匙），还不认识就拒。
- 令牌只在这一次调用里用，不落库、不进日志、不进 trace；提供方的出错正文不往外带。
  - 超时 5 秒，不重试，不降级。响应体限 64 KiB，不跟跳转，不走环境里的代理。
  - 失败只分两类：提供方不可用或答得不对（`EXTERNAL_UNAVAILABLE`）；提供方拒了或令牌没核过（`EXTERNAL_REFUSED`）。两类都会用掉 state。
- callback 的查询串带着授权码，进处理器之前就从请求上拿掉（同飞书），uvicorn 的访问日志只看到空查询串。
- 配置：
  - 每家两项：`WORLD_GOOGLE_CLIENT_ID`、`WORLD_GOOGLE_CLIENT_SECRET`（或 `_FILE`）；`WORLD_MICROSOFT_CLIENT_ID`、`WORLD_MICROSOFT_CLIENT_SECRET`（或 `_FILE`）。
  - 加上已有的 `WORLD_PUBLIC_URL`，回调是 `<对外地址>/oauth/<家>/callback`。
  - 哪家缺一项，就当那家没开。

## 本机演示的回调地址

在两家后台建应用、登记回调要用本人的账号，由本人自己做。

- state 与 hold 的 cookie 按主机发：浏览器打开 world 的主机和回调的主机必须一样。本机演示时 `WORLD_PUBLIC_URL` 填 `http://127.0.0.1:<端口>`，浏览器也用 `127.0.0.1` 打开，不用 `localhost`。
- Google：
  - Web 应用类型的客户端，登记 `http://127.0.0.1:<端口>/oauth/google/callback`。本机地址可以用 http。
  - 应用留在「测试」状态，只要 `openid email profile`。
- Microsoft：
  - 登记 `http://127.0.0.1:<端口>/oauth/microsoft/callback`，端口要逐字一样；`localhost` 才忽略端口，`[::1]` 不支持。
  - http 的本机地址在门户界面里加不了，要改应用清单的 `replyUrlsWithType`。见 <https://learn.microsoft.com/en-us/entra/identity-platform/reply-url>。
  - 账号类型选「任何组织目录中的帐户和个人 Microsoft 帐户」，和授权地址 `/common` 对应。
- 上公网时回调换成 `https://<对外地址>/oauth/<家>/callback`，两家后台各改一次。

## 部署

- 自带库的 `deploy/offline-release/compose.yaml` 与它的 `.env.example`：多 `GOOGLE_CLIENT_ID`、`GOOGLE_CLIENT_SECRET_FILE`、`MICROSOFT_CLIENT_ID`、`MICROSOFT_CLIENT_SECRET_FILE` 四个空键，和 `google-client-secret`、`microsoft-client-secret` 两个可选 secret（空着挂 `/dev/null`）。只有 runtime-api 拿到。
- 外接版 `compose.external.yaml`：2026-12-08 补上，和自带库那份一样的四个变量、两个可选 secret，只给 runtime-api。它的 `external.env.example` 与 `deploy/world-02/world-ontology-prod.env.example`（用例要求外接版用到的变量都在这份里）各加四个空键。#50 当时没加，是因为 world-02 那份样例不在那一票的范围。
- 本机演示直接给 runtime-api 进程设上面的环境变量即可。
- nginx 不动。上公网前，要和飞书一样让两条新回调路径的访问日志不记查询串。

## 改掉的既有决定

| 原来 | 现在 |
| --- | --- |
| ADR-0017 决定二：登录页填邮箱和密码 | 多 Google、Microsoft 两条，和密码、飞书并存（决定一） |
| ADR-0022 决定六：申请存邮箱和密码 | 申请也可以存外部身份、不设密码（决定五）；见 ADR-0022 的 2026-12-05 补记 |
| 迁移 0072：申请的密码三列不能为空 | 0073 放开，加「密码与外部身份正好一个」的约束 |

## 接受的风险

- **库核不了外部身份。** 同 ADR-0023 第一条。Client secret 在 API 进程里，库只能相信 API 交来的 `(issuer, subject)`，唯一的约束是它出自一次 start 存下、没用过、没过期、同一家的 state。拿到应用角色连接的人，能给任何已连外部身份的账号造出票据。缓解：应用角色连接和 client secret 本来就是主机上同级的秘密；每次连接都记审计。
- **`/common` 谁都能核过。** 任何 Microsoft 账号、任何 Google 账号都能走完回调、拿到 hold，再用 hold 提「第一次使用」的申请。他们进不了任何账号：没连上就只到 hold，申请要有权的人凭配对码开通。申请占用的是 0072 那个全站 500 条的上限，那里接受的风险（一个来源约 50 分钟能填满）在这里同样成立。
- **把攻击者的身份连到受害人的账号上。**
  - 授权码注入走不通：回调要 start 在同一个浏览器种下的 state cookie，nonce 也在那个 cookie 里，攻击者不知道受害人那次的 state 和 nonce，换不进自己的授权码。
  - 挡不住的是写 cookie：攻击者走完自己的回调，拿到自己 hold 的明文，再设法把 `world_external_hold` 写进受害人的浏览器（兄弟子域名能写 cookie，或 http 下被中间人改写），等受害人 10 分钟内用密码或飞书登录，攻击者的身份就连上了受害人的账号。
  - 缓解：hold 10 分钟就失效；带 hold 的登录页显眼地写「会把刚才的 X 账号连到这个 world 账号」，给「不连了」，这时不出外部账号的按钮。本机演示只有本人一个浏览器。
  - 对外地址是 https 时，hold 与 state 的 cookie 用 `__Host-` 前缀、路径 `/`（`__Host-world_external_hold`、
    `__Host-world_<家>_<state 摘要>`），浏览器只收本主机发的、带 `Secure`、不带 `Domain` 的，兄弟子域名写不进来。
    http（本机演示）用不了这个前缀（要 `Secure`），名字和路径照决定四、决定七。2026-12-08 做，上 GCP VM 演示之前。
- **密码锁定挡不住外部账号登录。** 同飞书。停用账号哪条路都挡。
- **Microsoft 的 client secret 会过期。** Entra 的 client secret 最长 24 个月，到期后 Microsoft 登录答「暂时不可用」，密码登录不受影响。到期前要换文件、重启。ADR-0028 说的是 world 自己签的凭证，管不到这里。
- **限流桶是全局一个。** 同 ADR-0023：在反向代理后面，所有来源共用 start、callback 各自每分钟 10 次。本机演示不受影响，上公网前随飞书一起修。
- **不走代理。** 访问提供方时不读环境里的 `HTTP(S)_PROXY`，主机必须能直连 Google 与 Microsoft。直连不了就答「暂时不可用」。
- **公网多两个回调地址。** 上公网前要和 ADR-0017 的登录页一样，过独立验收和安全检查。

## 没核实的

- Google 对 Web 应用（机密客户端，带 client secret）是否接受并校验 PKCE 的 `code_challenge`。实现照常带上；不校验也不影响正确性，state 与 nonce 已经把回调绑在发起的浏览器上。
- Microsoft：只要基本 scope 的多租户应用，没做发布者验证会不会被拦。Google：测试状态的 100 人上限对只要基本 scope 的应用是否适用。本机演示用本人自己的账号，人数远低于上限。
- 两家都没在真实应用上走过。测试里的提供方一律是假服务（本地 RSA 钥匙签 id_token、自己出公钥集）。

## 不做的

- Apple，另票 #51。加的时候在 `external_login.PROVIDERS` 加一行，迁移改 `provider` 的约束。Apple 的 `client_secret` 是自己签的 JWT，私钥的放法要单独定。
- 不按邮箱连账号，不信 `email_verified`，world 不发信。
- 不自动建人、不改角色。
- 不存提供方的令牌或刷新令牌，不做单点登出。
- 不停密码登录，不改飞书登录的语义。
- 不做公网部署、nginx 的改动和公网安全检查。

## 实现

迁移 `0073_external_login.sql`；`governed/external_login.py`（提供方表、通用的 OpenID Connect 授权码流程）、`governed/login_accounts.py`、`governed/oauth_routes.py`；控制面 `link-external`、`unlink-external`；`world_structure.py` 的拒绝文案加 `EXTERNAL_IDENTITY_LINKED`；自带库 compose 与 `.env` 样例；外接版 compose 与它的两份 `.env` 样例（2026-12-08 补）。测试 `tests/test_external_login.py`（无库，假提供方）、`tests/test_external_login_db.py`（有库，经治理路径播种、随机 scope）。

带迁移，回退要整库恢复。合并不等于部署。
