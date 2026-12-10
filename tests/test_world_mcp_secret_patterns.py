"""像凭据的文字的共用正则表（world_mcp.secret_patterns，#62）。

凭据样例都在运行时拼出来，源码里不出现一整串完整的形状，免得推送被 secret scanning 拦下。
"""
import hashlib
from uuid import uuid4

import pytest

from world_mcp.secret_patterns import LOOSE, REDACTED, SHAPES, credential_shape, redact


ALNUM = "A1b2C3d4E5f6G7h8"
GITHUB = "gh" + "p_" + ALNUM * 2 + "I9j0"
PEM = "-----BEGIN " + "RSA PRIVATE" + " KEY-----\n" + (ALNUM * 4 + "\n") * 3 + "-----END " + "RSA PRIVATE" + " KEY-----"
JWT = "ey" + "JhbGciOiJIUzI1NiJ9" + ".ey" + "JzdWIiOiIxMjM0NTY3ODkwIn0" + "." + ALNUM * 2 + "_x"

SAMPLES = [
    ("bearer", "curl 时带上 Authorization: Bearer " + ALNUM * 2),
    ("bearer", "header 写的是 bearer " + "abc.DEF_123-" * 2),
    ("url_password", "报表库 postgres" + "://report:" + "S3cret" + "pass@db.example.com:5432/sales"),
    ("url_password", "缓存 redis" + "://:" + "hunter2" + "@cache.example.com:6379/0"),
    ("private_key", "私钥贴在这：\n" + PEM),
    ("private_key", "-----BEGIN " + "OPENSSH PRIVATE" + " KEY-----"),
    ("jwt", "回调里带着 " + JWT + " 这个令牌"),
    ("aws_access_key", "AWS 访问密钥 AK" + "IA" + "Q3EGRIW5OZ6YNJ7X 已轮换"),
    ("aws_access_key", "临时凭证AS" + "IA" + "Q3EGRIW5OZ6YNJ7X，一小时后过期"),
    ("google_api_key", "地图用的 AI" + "za" + "Sy" + ALNUM * 2 + "e5F"),
    ("github_token", "部署令牌是" + GITHUB + "，别外传"),
    ("github_token", "gh" + "s_" + ALNUM * 3),
    ("github_pat", "github" + "_pat_" + "11ABCDEFG0" + ALNUM * 3),
    ("gitlab_token", "gl" + "pat-" + ALNUM + "xY9z"),
    ("sk_key", "Anthropic 的 key sk" + "-ant-api03-" + ALNUM * 3),
    ("sk_key", "OpenAI 项目 key：sk" + "-proj-" + ALNUM * 2),
    ("sk_key", f"Langfuse 私钥 sk{'-lf-'}{uuid4()}"),
    ("slack_token", "机器人令牌 xo" + "xb-" + "1234567890-" + ALNUM),
]


@pytest.mark.parametrize("name, text", SAMPLES)
def test_each_shape_is_recognised_by_its_name(name, text):
    assert credential_shape(text) == name


def test_every_shape_has_a_sample():
    assert {name for name, _ in SAMPLES} == set(SHAPES)


def _sha(text, kind="sha1"):
    return hashlib.new(kind, text.encode()).hexdigest()


# 真实样子的经营句子：订单号、提交号、UUID、对象引用、条目 id、链接、哈希、金额、日期，和只是提到凭据的话。
ORDINARY = [
    "订单号 SO-20261211-000873 已发货，金额 ¥128,450.00，预计 12 月 15 日送达。",
    f"修复合在提交 {_sha('fix')} 上，短 sha {_sha('fix')[:7]}，已部署到预发。",
    f"对象 {uuid4()} 的负责人改成了产品组。",
    f"引用 {uuid4()}@3 的验收条目 ac-2 通过（实测）。",
    f"见 event:{uuid4()}，客户当天确认了交付。",
    f"条目 entry-{_sha('item', 'sha256')} 的版本 {_sha('version', 'sha256')} 已收下。",
    "季度报告在 https://example.com/reports/q4?view=full&page=2 ，财务已过目。",
    "状态页 https://status.example.com:8443/health 一直是绿的。",
    "本人用 Bearer 凭证调用 world 接口，返回 401。",
    "Bearer token 过期了，需要重新登录。",
    "sk- 开头的是模型厂商的 key，不要贴进来。",
    "AKIA 开头的是 AWS 访问密钥 id，ghp_ 前缀的 GitHub 令牌要撤销。",
    f"安装包 sha256 {_sha('pkg', 'sha256')}，与发布页一致。",
    "2026-12-11 14:30 收到回款 3,200,000 元，发票号 INV-2026-0042。",
    f"镜像 world-ontology:v0.12.9@sha256:{_sha('image', 'sha256')} 已推到仓库。",
    "SK hynix 本季度 HBM 供货量上调 15%，见 https://news.example.com/sk-hynix-hbm-supply-deal 。",
    f"Langfuse 公钥 pk-lf-{uuid4()} 可以写进配置。",
    "证书公钥以 -----BEGIN CERTIFICATE----- 开头，可以公开。",
    "日志里看到 eyJhbGciOi 开头的片段被截断了。",
    "The customer confirmed delivery of PO 4500012345 on Dec 11; invoice INV-2026-0042 is due Jan 10.",
    "Deployed build 0.12.9 (commit 8c6677ad) to staging; smoke tests passed.",
    "Rotated the API key yesterday; the new one is stored in the vault, not here.",
    "Password reset emails now expire after 30 minutes.",
    "The JWT expired, so the client re-authenticated with its refresh flow.",
    "Merged PR #482 into main; ticket OPS-1193 closed.",
    "亚太区货号 ASIAPACIFICSALES2026 本月补货 1,200 件。",
]


@pytest.mark.parametrize("text", ORDINARY)
def test_ordinary_business_sentences_are_not_taken_for_credentials(text):
    assert credential_shape(text) is None


def test_there_are_at_least_twenty_ordinary_sentences():
    assert len(ORDINARY) >= 20


@pytest.mark.parametrize("name, text", SAMPLES)
def test_redact_wipes_every_shape(name, text):
    wiped = redact(text)
    assert REDACTED in wiped and SHAPES[name].search(wiped) is None


def test_bearer_goes_with_its_token_and_a_private_key_goes_with_its_body():
    assert redact("头 Bearer " + JWT + " 尾") == f"头 {REDACTED} 尾"
    assert redact("私钥：\n" + PEM + "\n以上") == f"私钥：\n{REDACTED}\n以上"
    assert ALNUM * 4 not in redact("截断的私钥 " + PEM.split("-----END")[0])


@pytest.mark.parametrize("name, text", [
    ("assignment", "配置里 password=hunter2 还没删"),
    ("assignment", "API key: abc123"),
    ("bearer_any", "试了 Bearer nexus，被拒"),
    ("sk_any", "截了一半的 sk" + "-lf-abc"),
    ("sk_any", "sk" + "-abcdefghijkl"),
    ("long_random", "凭证 " + "Ab1-" * 16),
])
def test_the_loose_rules_wipe_more_on_the_read_side_only(name, text):
    assert credential_shape(text) is None, "宽松规则不进写入侧"
    assert LOOSE[name].search(text) and REDACTED in redact(text)


def test_long_ids_without_mixed_case_survive_the_long_random_rule():
    for text in (_sha("x", "sha256"), f"world-mcp-{uuid4()}", "A" * 64, "Ab" * 30):
        assert redact(text) == text
