"""像凭据的文字：一张有名字的正则表，写入侧与读出、外发侧共用（#62，本人 2026-12-11 定）。

- SHAPES：只按形状认，写入侧拒收用（来源写入的 credential_like，governed/world_app_sources_guards）。口径是凭据一条不放过、
  经营句子一个字不动：订单号、提交号、UUID、对象引用、摘要这类长串都不认，所以不收按字符组成认长串的规则。覆盖面参考
  Harbor 的 secret-patterns.ts（提交 6946b25），不逐条照搬。
- LOOSE：读出、外发侧另加的宽松规则，宁可多抹。原先 world_mcp.tracing 与 governed/narrative_facts 各有一份，合到这里；
  不进写入侧。
- credential_shape 交回第一个命中的名字（写入侧用）；redact 依次把 SHAPES、LOOSE 命中的都换成 [redacted]（tracing 交给
  Langfuse 之前、narrative_facts 交给叙述生成之前）。
"""
from __future__ import annotations

import re

REDACTED = "[redacted]"
# 全部按 ASCII 认（re.A）：Python 默认把汉字算单词字符，「令牌ghp_…」里 \b 就不成立，紧挨着汉字的凭据会漏掉。

# 按这个顺序替换：Bearer 排第一，头连同后面的令牌一起换掉，不会先被别的形状从中间截走一段。
SHAPES: dict[str, re.Pattern[str]] = {
    # Bearer 后跟令牌：令牌字符、20 位以上、至少一个数字。「Bearer token 过期了」「用 Bearer 凭证调用」不算。
    "bearer": re.compile(r"\bbearer\s+(?=[A-Za-z0-9._~+/=-]*[0-9])[A-Za-z0-9._~+/=-]{20,}", re.A | re.I),
    # 链接里带密码：// 后面、@ 前面的用户信息里有冒号和密码；用户名可以空（redis 常这么写）。
    "url_password": re.compile(r"\b[A-Za-z][A-Za-z0-9+.-]*://[^\s/?#@:]*:[^\s/?#@]+@", re.A),
    # PEM 私钥：从头一直到对应的结尾行，没有结尾行就到末尾。
    "private_key": re.compile(r"-----BEGIN (?:[A-Z0-9]+ )*PRIVATE KEY(?: BLOCK)?-----[\s\S]*?(?:-----END [A-Z0-9 ]*-----|\Z)", re.A),
    "jwt": re.compile(r"\beyJ[A-Za-z0-9_-]+\.eyJ[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+", re.A),
    # 云厂商：AWS 访问密钥 id（长期 AKIA、临时 ASIA，后 16 位是 base32 的 A-Z2-7，「ASIAPACIFICSALES2026」这类编号不算），
    # Google API key。
    "aws_access_key": re.compile(r"\b(?:AKIA|ASIA)[A-Z2-7]{16}\b", re.A),
    "google_api_key": re.compile(r"\bAIza[A-Za-z0-9_-]{35}", re.A),
    # GitHub 经典令牌 ghp_/gho_/ghu_/ghs_/ghr_、细粒度令牌 github_pat_，GitLab 个人令牌 glpat-。
    "github_token": re.compile(r"\bgh[pousr]_[A-Za-z0-9]{36,}", re.A),
    "github_pat": re.compile(r"\bgithub_pat_[A-Za-z0-9_]{22,}", re.A),
    "gitlab_token": re.compile(r"\bglpat-[A-Za-z0-9_-]{20,}", re.A),
    # 模型厂商与 Langfuse 的 sk- 系（sk-ant-、sk-proj-、sk-lf-…）：sk- 后 20 位以上、至少一个数字，
    # 「sk-hynix-memory-supply-agreement」这类连字符词组不算。
    "sk_key": re.compile(r"\bsk-(?=[A-Za-z0-9_-]*[0-9])[A-Za-z0-9_-]{20,}", re.A),
    "slack_token": re.compile(r"\bxox[abposr]-[A-Za-z0-9-]{10,}", re.A),
}

LOOSE: dict[str, re.Pattern[str]] = {
    # 赋值形：api key、token、password、secret 后跟冒号或等号和值（原 narrative_facts._SECRET_TEXT）。
    "assignment": re.compile(r"\b(?:api[_ -]?key|token|password|secret)\s*[:=]\s*\S+", re.A | re.I),
    # 任意长度的 Bearer 头（原 tracing._BEARER）。
    "bearer_any": re.compile(r"\bbearer\s+[A-Za-z0-9._~+/=-]+", re.A | re.I),
    # 不够 SHAPES 门槛的 sk- 串（原 narrative_facts 的 sk- 12 位以上、tracing 的 sk-lf- 任意长度），读出侧不因合表变松。
    "sk_any": re.compile(r"\bsk-lf-[A-Za-z0-9-]+|\bsk-[A-Za-z0-9_-]{12,}", re.A),
    # 40 位以上、大小写字母和数字都有的长串（原 tracing._LONG 加 _random）：world 签的凭证是 token_urlsafe(48)，64 位。
    # UUID、十六进制摘要、引用与工具生成的幂等键都没有大写，不受影响。前面的后顾让一段长串只在开头试一次。
    "long_random": re.compile(
        r"(?<![A-Za-z0-9_-])(?=[A-Za-z0-9_-]*?[A-Z])(?=[A-Za-z0-9_-]*?[a-z])(?=[A-Za-z0-9_-]*?[0-9])[A-Za-z0-9_-]{40,}", re.A),
}


def credential_shape(text: str) -> str | None:
    """text 里第一个命中的 SHAPES 名字，没有就是 None。只按形状认，写入侧拒收用。"""
    return next((name for name, pattern in SHAPES.items() if pattern.search(text)), None)


def redact(text: str) -> str:
    """SHAPES 与 LOOSE 命中的都换成 [redacted]。读出、外发侧用。"""
    for pattern in (*SHAPES.values(), *LOOSE.values()):
        text = pattern.sub(REDACTED, text)
    return text
