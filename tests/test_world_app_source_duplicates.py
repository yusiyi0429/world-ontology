"""同一件事重复写入的认定（#63）：照抄只认规范化后逐字相同，换了说法的只算疑似，只差数字或否定的两样都不算。样例全是合成的。"""
from uuid import uuid4

import pytest

from memory_service_runtime.governed import world_app_source_duplicates as duplicates


TASK, MISSION = str(uuid4()), str(uuid4())


def _fact(text, *, n=1, criterion="c-1", target=TASK, import_id=None):
    value = f"【{criterion}】{text}" if criterion else text
    return duplicates.fact(f"entry-{n}", "v1", target, value, import_id)


def _pair(first, second):
    return _fact(first, n=1), _fact(second, n=2)


@pytest.mark.parametrize("first, second", [
    ("登录接口冒烟通过", "登录接口冒烟通过"),
    ("登录接口冒烟通过。", "登录接口冒烟通过"),
    ("登录接口冒烟通过；", "登录接口冒烟通过。"),
    ("ＡＰＩ　冒烟通过（实测）", "API冒烟通过(实测)"),
    ("API 冒烟 通过", "API冒烟通过"),
    ("通过 50 %", "通过 50%"),
    ("smoke  test\npassed", "smoke test passed"),
])
def test_the_same_words_in_another_width_or_spacing_are_a_copy(first, second):
    assert duplicates.copied(*_pair(first, second))


@pytest.mark.parametrize("first, second", [
    ("耗时降到 1.5 秒", "耗时降到 15 秒"),
    ("转化率变化 -5%", "转化率变化 5%"),
    ("转化率变化－5%", "转化率变化5%"),
    ("吞吐到 10² 次", "吞吐到 102 次"),
    ("run 1 2 passed", "run 12 passed"),
    ("发布 v1. 5 个用例通过", "发布 v1.5 个用例通过"),
    ("耗时从 3 -5 秒", "耗时从 3-5 秒"),
    ("no table found", "notable found"),
])
def test_normalizing_never_merges_different_numbers_or_words(first, second):
    assert not duplicates.copied(*_pair(first, second))


@pytest.mark.parametrize("first, second", [
    ("API 冒烟通过", "api 冒烟通过"),
    ("登录接口冒烟通过！", "登录接口冒烟通过"),
    ("登录接口、支付接口冒烟通过", "登录接口支付接口冒烟通过"),
])
def test_case_and_inner_punctuation_are_not_a_copy_but_may_be_the_same_thing(first, second):
    pair = _pair(first, second)
    assert not duplicates.copied(*pair)
    assert duplicates.resemblance(*pair) >= duplicates.SUSPECT


@pytest.mark.parametrize("first, second", [
    ("完成 50%", "完成 80%"),
    ("迁移完成 50%。", "迁移已经完成了 80%"),
    ("第一批完成", "第二批完成"),
    ("第 3 批用例通过", "第 4 批用例通过"),
    ("完成三分之一的用例", "完成一半的用例"),
    ("完成 50% 的用例", "完成百分之八十的用例"),
    ("均值三点五秒", "均值 3.6 秒"),
    ("耗时降到 1.5 秒", "耗时降到 15 秒"),
    ("转化率变化 -5%", "转化率变化 5%"),
    ("延迟 >200ms", "延迟 <200ms"),
    ("吞吐到 10² 次每秒", "吞吐到 10³ 次每秒"),
    ("API 用例通过 50%", "api 用例通过 80%"),
    ("甲组通过 3 条，乙组通过 5 条", "甲组通过 5 条，乙组通过 3 条"),
])
def test_facts_that_differ_only_in_a_number_are_never_duplicates(first, second):
    pair = _pair(first, second)
    assert not duplicates.copied(*pair)
    assert duplicates.resemblance(*pair) == duplicates.resemblance(*reversed(pair)) == 0


@pytest.mark.parametrize("first, second", [
    ("已上线", "未上线"),
    ("没有上线", "上线了"),
    ("支付接口尚未上线", "支付接口已经上线了"),
    ("支付接口暂未上线", "支付接口已上线"),
    ("支付接口从未上线", "支付接口上线了"),
    ("支付接口未能上线", "支付接口上线了"),
    ("控制台无法登录", "控制台可以登录"),
    ("控制台无法登录", "控制台可登录"),
    ("支付接口不可用", "支付接口可用"),
    ("支付接口没有报错", "支付接口有报错"),
    ("支付接口不再报错", "支付接口仍报错"),
    ("甲接口未上线，乙接口已上线", "甲接口已上线，乙接口未上线"),
    ("服务 is online", "服务 is not online"),
    ("The gateway is online", "The gateway isn't online"),
    ("The gateway can reach it", "The gateway cannot reach it"),
    ("The gateway can reach it", "The gateway can’t reach it"),
    ("Restarted without errors", "Restarted with errors"),
    ("Restarted with errors, never recovered", "Restarted with errors, recovered"),
])
def test_facts_that_differ_only_in_a_negation_are_never_duplicates(first, second):
    pair = _pair(first, second)
    assert not duplicates.copied(*pair)
    assert duplicates.resemblance(*pair) == duplicates.resemblance(*reversed(pair)) == 0


@pytest.mark.parametrize("first, second", [
    ("已上线", "上线了"),
    ("没有上线", "未上线"),
    ("登录接口冒烟全部通过（实测）", "实测：登录接口的冒烟用例全部通过"),
    ("The gateway is another service", "The gateway is another service now"),
])
def test_the_same_thing_in_other_words_is_suspected_and_not_a_copy(first, second):
    pair = _pair(first, second)
    assert not duplicates.copied(*pair)
    assert duplicates.resemblance(*pair) >= duplicates.SUSPECT


def test_unrelated_facts_stay_below_the_threshold():
    assert duplicates.resemblance(*_pair("登录接口冒烟全部通过", "报表导出改成异步任务")) < duplicates.SUSPECT


def test_only_other_items_under_the_same_target_and_criterion_are_compared():
    first = _fact("登录接口冒烟通过", n=1)
    others = [_fact("登录接口冒烟通过", n=2, criterion="c-2"), _fact("登录接口冒烟通过", n=3, target=MISSION),
              _fact("登录接口冒烟通过", n=4, criterion=None),
              duplicates.fact("entry-1", "v2", TASK, "【c-1】登录接口冒烟通过")]
    for other in others:
        assert not duplicates.copied(first, other) and duplicates.resemblance(first, other) == 0
    # 没有验收条目的目标，两条都不带条目 id，照样比。
    assert duplicates.copied(_fact("登录接口冒烟通过", n=1, criterion=None), _fact("登录接口冒烟通过", n=2, criterion=None))


def test_a_list_value_is_read_as_one_text_and_an_empty_one_matches_nothing():
    listed = duplicates.fact("entry-1", "v1", TASK, ["【c-1】登录接口冒烟通过", "支付接口冒烟通过"])
    assert duplicates.copied(listed, _fact("登录接口冒烟通过；支付接口冒烟通过", n=2))
    assert duplicates.copied(*_pair("5%", "5 %"))
    for value in (None, [], "", "【c-1】", "【c-1】。", "【c-1】！"):
        empty, other = (duplicates.fact(f"entry-{n}", "v1", TASK, value) for n in (1, 2))
        assert not duplicates.copied(empty, other) and duplicates.resemblance(empty, other) == 0


def test_suspects_name_the_three_closest_imports_once_each():
    earlier = [_fact("登录接口冒烟全部通过了", n=2, import_id="i-2"),
               _fact("登录接口冒烟全部通过了", n=2, import_id="i-2"),
               _fact("登录接口冒烟全都通过", n=3, import_id="i-3"),
               _fact("登录接口的冒烟测试基本通过", n=4, import_id="i-4"),
               _fact("登录接口冒烟用例通过", n=5, import_id="i-5"),
               _fact("报表导出改成异步任务", n=6, import_id="i-6")]
    found = duplicates.suspected(_fact("登录接口冒烟全部通过", n=1), earlier)
    assert [entry["import_id"] for entry in found[:1]] == ["i-2"]
    assert len(found) == 3 and len({entry["import_id"] for entry in found}) == 3
    assert [entry["similarity"] for entry in found] == sorted((entry["similarity"] for entry in found), reverse=True)
    assert found[0].keys() == {"import_id", "item_id", "item_version", "similarity"}
    assert (found[0]["item_id"], found[0]["item_version"]) == ("entry-2", "v1")
    assert duplicates.suspected(_fact("报表导出改成异步任务了", n=1), earlier[:5]) == []
