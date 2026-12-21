"""同一件事重复写进来的认定（#63）：只比文字，不碰库；评测脚本 experiments/world_capture_judge/duplicates.py 直接用这里。

照抄（copied）是规范化后逐字相同，服务端拒收；换了说法的（resemblance 不低于 SUSPECT）只记下来给本人看。只差数字或否定的
两条说的是两件事，两样都不算。只有同一目标、同一验收条目下的两个不同条目才比。
"""
from dataclasses import dataclass
from functools import cached_property
import re


CRITERION_LEAD = re.compile(r"^【([^】]+)】")
# 阶段 0 两轮标注（ADR-0025，共 53 条非 null）上定的，样本小，只用于观察，不据它拒收。
SUSPECT = 0.35
NAMED = 3

_HALF_WIDTH = {0x3000: " ", **{code: code - 0xFEE0 for code in range(0xFF01, 0xFF5F)}}
_DIGIT = r"[\d¹²³⁰⁴-⁹₀-₉①-⑳]"
_NUMERAL = "[零〇一二两三四五六七八九十百千万亿半]"
# 一段文字按数字、否定、虚词、标点拆开。虚词是说做没做完的（已、了、尚），加上肯定和否定两种说法里一边有、一边没有的
# （有报错与没有报错、可以登录与无法登录、上线与未能上线）：两边都去掉以后剩下的字才对得上。
_PARTS = re.compile(
    rf"(?P<number>[-+−±<>≤≥≈~=]*{_DIGIT}+(?:[.,]{_DIGIT}+)*[%‰]?|{_NUMERAL}+(?:(?:分之|点){_NUMERAL}+)*)"
    r"|(?P<negation>没有|无法|[不没未无非别勿莫]"
    r"|(?<![a-z])(?:not|no|never|without)(?![a-z])|(?<=can)not(?![a-z])|(?:(?<!ca)n|(?<=can))['’]t(?![a-z]))"
    r"|(?P<particle>已经|正在|可以|能够|从(?=[没未])|[已了曾尚还仍刚有能可再并暂]"
    r"|(?<![a-z])(?:with|do|does|did|yet|already|still)(?![a-z]))"
    r"|(?P<mark>[\W_]+)")


@dataclass(frozen=True)
class Fact:
    item_id: str
    item_version: str
    object_id: str
    criterion_id: str | None
    text: str
    import_id: str | None = None

    @cached_property
    def _bare(self) -> str:
        return re.sub(r"[\W_]+", "", self.text)

    @cached_property
    def _bigrams(self) -> set[str]:
        return {self._bare[at:at + 2] for at in range(len(self._bare) - 1)}

    @cached_property
    def _outline(self) -> tuple[str, str]:
        """去掉数字、否定、虚词和标点后剩下的字，以及同一串字里把数字和否定标在原位的写法。"""
        marked = _PARTS.sub(lambda part: {"number": f"\0{part[0]}\0", "negation": "\1"}.get(part.lastgroup, ""),
                            self.text.lower())
        return re.sub("\0[^\0]*\0|\1", "", marked), marked


def _normalized(text: str) -> str:
    """全角 ASCII 转半角；空白去掉，两侧都是 ASCII 字符时留一个空格（v1. 5 与 v1.5 是两回事），百分号前的除外；
    去掉句末的句号、分号。不用 NFKC（10² 会变成 102），不改大小写，不去别的标点（1.5 与 15、-5% 与 5% 是两回事）。"""
    text = re.sub(r"\s+", " ", text.translate(_HALF_WIDTH)).strip()
    return re.sub(r"(?<![!-~]) | (?![!-~])| (?=%)", "", text).rstrip("。.;")


def fact(item_id: str, item_version: str, object_id: str, value: str | list[str] | None, import_id: str | None = None) -> Fact:
    """value 照 SourceItem：一段字或几个短字符串，开头的 `【id】` 是它对上的验收条目。"""
    text = "；".join(value) if isinstance(value, list) else value or ""
    lead = CRITERION_LEAD.match(text)
    return Fact(item_id, item_version, object_id, lead and lead[1], _normalized(text[lead.end():] if lead else text), import_id)


def _comparable(one: Fact, other: Fact) -> bool:
    """同一条目的另一版本、换了来源选择后重交的同一条，走原有的版本关系，不在这里认。"""
    return ((one.object_id, one.criterion_id) == (other.object_id, other.criterion_id)
            and one.item_id != other.item_id)


def copied(one: Fact, other: Fact) -> bool:
    return _comparable(one, other) and bool(one._bare) and one.text == other.text


def resemblance(one: Fact, other: Fact) -> float:
    """去标点后字符二元组的 Dice 相似度；不该比的、只差数字或否定的是 0。"""
    if not _comparable(one, other) or not (one._bigrams and other._bigrams):
        return 0.0
    (rest, marked), (other_rest, other_marked) = one._outline, other._outline
    if rest == other_rest and marked != other_marked:
        return 0.0
    return 2 * len(one._bigrams & other._bigrams) / (len(one._bigrams) + len(other._bigrams))


def suspected(new: Fact, earlier: list[Fact]) -> list[dict]:
    """earlier 里疑似与 new 同一件事的，最像的在前，每个导入一项。"""
    likeness = {known.import_id: (resemblance(new, known), known) for known in earlier}
    close = sorted((pair for pair in likeness.values() if pair[0] >= SUSPECT), key=lambda pair: -pair[0])
    return [{"import_id": known.import_id, "item_id": known.item_id, "item_version": known.item_version,
             "similarity": round(similarity, 2)} for similarity, known in close[:NAMED]]
