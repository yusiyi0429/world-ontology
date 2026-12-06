"""对象别名的规范化与写入请求（#23，ADR-0034）。不连数据库；读写与找候选见 test_world_object_aliases_db.py。"""
from __future__ import annotations

import pytest
from pydantic import ValidationError

from memory_service_runtime.governed.world_object_aliases import (
    MAX_ALIAS_LENGTH,
    MAX_ALIASES,
    AliasesWrite,
    match_key,
    normalize,
)


def test_normalization_folds_width_and_whitespace_and_the_key_also_folds_case():
    assert normalize("  ＡＰＩ　网关\t重构 \n") == "API 网关 重构"
    assert match_key("  ＡＰＩ　网关\t重构 ") == match_key("api 网关 重构") == "api 网关 重构"
    assert normalize("Straße") == "Straße" and match_key("Straße") == match_key("STRASSE")


def test_a_write_keeps_the_normalized_aliases_in_their_order():
    body = AliasesWrite.model_validate({"aliases": [" 支付重构 ", "Pay　v2"], "expected_version": 0})
    assert body.aliases == ["支付重构", "Pay v2"]
    assert AliasesWrite.model_validate({"aliases": [], "expected_version": 3}).aliases == []


@pytest.mark.parametrize("aliases", [
    ["支付重构", " 支付重构"],  # 规范化后相同
    ["Pay V2", "pay v2"],  # 只差大小写
    ["   "],  # 规范化后是空的
    ["长" * (MAX_ALIAS_LENGTH + 1)],
    ["有\x00空字符"], ["响铃\x07"],  # 库里的 text 存不下 NUL
    [f"别名{n}" for n in range(MAX_ALIASES + 1)],
])
def test_a_write_refuses_repeats_blanks_and_overlong_lists_or_aliases(aliases):
    with pytest.raises(ValidationError):
        AliasesWrite.model_validate({"aliases": aliases, "expected_version": 0})


def test_a_write_takes_the_limits_themselves():
    body = AliasesWrite.model_validate({"aliases": ["长" * (MAX_ALIAS_LENGTH - 2) + f"{n:02d}" for n in range(MAX_ALIASES)],
                                        "expected_version": 0})
    assert len(body.aliases) == MAX_ALIASES and {len(alias) for alias in body.aliases} == {MAX_ALIAS_LENGTH}


@pytest.mark.parametrize("body", [{"aliases": ["a"], "expected_version": -1}, {"aliases": ["a"], "expected_version": "1"},
                                  {"aliases": "a", "expected_version": 0}, {"aliases": ["a"]},
                                  {"aliases": ["a"], "expected_version": 0, "extra": True}])
def test_a_write_is_strict_about_its_shape(body):
    with pytest.raises(ValidationError):
        AliasesWrite.model_validate(body)
