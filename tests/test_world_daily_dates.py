"""日进展日期选择：法定休息日、调休、长假、跨年与本人日历例外。脚本随插件 world-daily 带着（老技能那份 11/20 后删了）。"""
from datetime import date
import importlib.util
import json
from pathlib import Path
import sys
from urllib.error import HTTPError
from unittest.mock import Mock

import pytest


ROOT = Path(__file__).resolve().parents[1]
SKILLS = {"world-daily": ROOT / "plugins/world/skills/world-daily"}
CALENDAR = json.loads((ROOT / "tests/fixtures/holiday-cn-2026.json").read_text(encoding="utf-8"))


@pytest.fixture(params=SKILLS.values(), ids=SKILLS.keys())
def selector(request, monkeypatch):
    spec = importlib.util.spec_from_file_location("world_daily_select_dates", request.param / "scripts/select_dates.py")
    module = importlib.util.module_from_spec(spec)
    monkeypatch.setattr(sys, "dont_write_bytecode", True)  # 插件目录整个打进包，不能留下 __pycache__
    spec.loader.exec_module(module)
    response = Mock()
    response.__enter__ = Mock(return_value=response)
    response.__exit__ = Mock(return_value=False)
    response.read.return_value = json.dumps(CALENDAR).encode()
    monkeypatch.setattr(module, "urlopen", Mock(return_value=response))
    return module


@pytest.mark.parametrize("today,previous", [
    ("2026-10-23", "2026-10-22"),
    ("2026-10-08", "2026-09-30"),  # 国庆长假，回看超过三个自然日
    ("2026-10-10", "2026-10-09"),  # 周六调休
    ("2026-10-12", "2026-10-10"),  # 周一补的是调休周六
    ("2026-09-28", "2026-09-24"),  # 中秋长假
    ("2026-02-24", "2026-02-14"),  # 春节前最后一个工作日也是周六
])
def test_cn_workdays_use_the_served_calendar(selector, today, previous):
    assert selector.select_dates(date.fromisoformat(today)) == {
        "calendar": "cn", "date": today, "previous_workday": previous,
    }


@pytest.mark.parametrize("today", ["2026-10-01", "2026-10-07", "2026-10-11"])
def test_auto_run_skips_holidays_and_regular_weekends(selector, today):
    assert selector.select_dates(date.fromisoformat(today)) == {
        "calendar": "cn", "date": None, "previous_workday": None,
    }


def test_cross_year_loads_each_year_once(selector):
    def response_for(request, timeout):
        response = Mock()
        response.__enter__ = Mock(return_value=response)
        response.__exit__ = Mock(return_value=False)
        year = int(request.rsplit("/", 1)[1].split(".")[0])
        # 跨年候选只到 2025-12-31，该天没有节假日例外。
        response.read.return_value = json.dumps(CALENDAR if year == 2026 else {"year": year, "days": []}).encode()
        return response
    selector.urlopen.side_effect = response_for
    assert selector.select_dates(date(2026, 1, 4))["previous_workday"] == "2025-12-31"
    assert [call.args[0] for call in selector.urlopen.call_args_list] == [
        "https://cdn.jsdelivr.net/gh/NateScarlet/holiday-cn@master/2026.json",
        "https://cdn.jsdelivr.net/gh/NateScarlet/holiday-cn@master/2025.json",
    ]


@pytest.mark.parametrize("today,previous", [
    ("2026-10-01", "2026-09-30"),
    ("2026-10-05", "2026-10-02"),
    ("2026-10-08", "2026-10-07"),
])
def test_weekdays_exception_keeps_siyis_holiday_writing_and_backfill(selector, today, previous):
    selector.urlopen.side_effect = OSError("日历离线")
    assert selector.select_dates(date.fromisoformat(today), "weekdays") == {
        "calendar": "weekdays", "date": today, "previous_workday": previous,
    }
    selector.urlopen.assert_not_called()


def test_weekdays_exception_keeps_the_existing_weekend_rest(selector):
    assert selector.select_dates(date(2026, 10, 10), "weekdays")["date"] is None
    selector.urlopen.assert_not_called()


@pytest.mark.parametrize("calendar", ["cn", "weekdays"])
@pytest.mark.parametrize("requested", ["2026-10-01", "2026-10-11"])
def test_explicit_backfill_is_not_filtered_or_dependent_on_the_calendar(selector, calendar, requested):
    selector.urlopen.side_effect = OSError("日历离线")
    assert selector.select_dates(date(2026, 10, 23), calendar, date.fromisoformat(requested)) == {
        "calendar": "explicit", "date": requested, "previous_workday": None,
    }
    selector.urlopen.assert_not_called()


def test_calendar_failure_stops_instead_of_silently_skipping(selector):
    selector.urlopen.side_effect = OSError("日历离线")
    with pytest.raises(OSError, match="日历离线"):
        selector.select_dates(date(2026, 10, 23))


def test_a_missing_year_is_reported_instead_of_guessed(selector):
    selector.urlopen.side_effect = HTTPError("https://example.invalid/2025.json", 404, "Not Found", {}, None)
    with pytest.raises(OSError, match="2025 年日历读取失败.*404"):
        selector.load_calendar(2025)


@pytest.mark.parametrize("bad", [
    {"year": 2025, "days": []},
    {"year": 2026, "days": {}},
    {"year": 2026, "days": [{"date": "2026-10-01", "isOffDay": "true"}]},
    {"year": 2026, "days": [{"date": "2025-10-01", "isOffDay": True}]},
])
def test_bad_calendar_cannot_turn_into_an_implicit_workday(selector, bad):
    selector.urlopen.return_value.read.return_value = json.dumps(bad).encode()
    with pytest.raises(ValueError):
        selector.select_dates(date(2026, 10, 23))


def test_cli_reads_the_personal_calendar_setting(selector, tmp_path, capsys):
    config = tmp_path / "daily.json"
    config.write_text('{"work_calendar": "weekdays"}', encoding="utf-8")
    assert selector.main(["--config", str(config)]) == 0
    assert json.loads(capsys.readouterr().out)["calendar"] == "weekdays"
    selector.urlopen.assert_not_called()


def test_cli_reports_an_invalid_calendar_setting(selector, tmp_path, capsys):
    config = tmp_path / "daily.json"
    config.write_text('{"work_calendar": "typo"}', encoding="utf-8")
    assert selector.main(["--config", str(config)]) == 2
    assert "work_calendar" in capsys.readouterr().err


def test_cli_calendar_error_returns_no_plan(selector, tmp_path, capsys):
    config = tmp_path / "daily.json"
    config.write_text("{}", encoding="utf-8")
    selector.urlopen.side_effect = HTTPError("https://example.invalid/calendar.json", 404, "Not Found", {}, None)
    assert selector.main(["--config", str(config)]) == 2
    captured = capsys.readouterr()
    assert captured.out == "" and "404" in captured.err and "不收集、不写入" in captured.err


SWITCH = {"confirmed_at": "2026-11-06T10:00:00+08:00", "selection_id": "4b1e5a0c-8d3f-4a62-9c17-2f6d0a9b7e11"}


def _run(selector, tmp_path, capsys, config, *args):
    path = tmp_path / "daily.json"
    path.write_text(json.dumps(config), encoding="utf-8")
    code = selector.main(["--config", str(path), *args])
    captured = capsys.readouterr()
    return code, captured


@pytest.mark.parametrize("config", [{}, {"work_calendar": "weekdays"}, {"person": {"name": "张三"}, "session_dirs": ["~/World"]}])
def test_without_a_capture_switch_the_run_writes_as_before(selector, tmp_path, capsys, config):
    code, captured = _run(selector, tmp_path, capsys, config, "--date", "2026-10-01")
    assert code == 0
    assert json.loads(captured.out) == {
        "calendar": "explicit", "date": "2026-10-01", "previous_workday": None, "mode": "write",
    }


@pytest.mark.parametrize("confirmed_at", [
    "2026-11-06T10:00:00+08:00", "2026-11-06T02:00:00Z", "2026-11-06T10:00:00.123456-05:00",
])
def test_a_valid_capture_switch_means_check_only(selector, tmp_path, capsys, confirmed_at):
    config = {"capture_switch": {**SWITCH, "confirmed_at": confirmed_at}}
    code, captured = _run(selector, tmp_path, capsys, config, "--date", "2026-10-01")
    assert code == 0
    assert json.loads(captured.out) == {
        "calendar": "explicit", "date": "2026-10-01", "previous_workday": None, "mode": "check_only",
    }


def test_selection_id_is_case_insensitive_like_world_object_ids(selector, tmp_path, capsys):
    config = {"capture_switch": {**SWITCH, "selection_id": SWITCH["selection_id"].upper()}}
    code, captured = _run(selector, tmp_path, capsys, config, "--date", "2026-10-01")
    assert code == 0 and json.loads(captured.out)["mode"] == "check_only"


@pytest.mark.parametrize("switch,expected", [(None, "write"), (SWITCH, "check_only")])
def test_regular_run_reports_the_mode_next_to_the_dates(selector, tmp_path, capsys, switch, expected):
    config = {"work_calendar": "weekdays", **({"capture_switch": switch} if switch else {})}
    code, captured = _run(selector, tmp_path, capsys, config)
    plan = json.loads(captured.out)
    assert code == 0 and plan["calendar"] == "weekdays" and plan["mode"] == expected
    assert set(plan) == {"calendar", "date", "previous_workday", "mode"}


@pytest.mark.parametrize("bad", [
    None,
    "on",
    True,
    [],
    {},
    {"confirmed_at": SWITCH["confirmed_at"]},
    {"selection_id": SWITCH["selection_id"]},
    {**SWITCH, "note": "多出来的一项"},
    {**SWITCH, "confirmed_at": "2026-11-06T10:00:00"},
    {**SWITCH, "confirmed_at": "2026-11-06"},
    {**SWITCH, "confirmed_at": "昨天下午"},
    {**SWITCH, "confirmed_at": 20261106},
    {**SWITCH, "confirmed_at": None},
    {**SWITCH, "selection_id": ""},
    {**SWITCH, "selection_id": "not-a-uuid"},
    {**SWITCH, "selection_id": "{" + SWITCH["selection_id"] + "}"},
    {**SWITCH, "selection_id": SWITCH["selection_id"].replace("-", "")},
    {**SWITCH, "selection_id": 7},
])
@pytest.mark.parametrize("args", [(), ("--date", "2026-10-01")])
def test_a_malformed_capture_switch_stops_instead_of_falling_back_to_write(selector, tmp_path, capsys, bad, args):
    code, captured = _run(selector, tmp_path, capsys, {"work_calendar": "cn", "capture_switch": bad}, *args)
    assert code == 2
    assert captured.out == ""
    assert "capture_switch" in captured.err and "不收集、不写入" in captured.err
    selector.urlopen.assert_not_called()  # 切换状态不明就停在读日历之前


@pytest.mark.parametrize("folder", SKILLS.values(), ids=SKILLS.keys())
def test_skill_and_scheduling_use_the_same_date_selector(folder):
    skill = (folder / "SKILL.md").read_text(encoding="utf-8")
    scheduling = (folder / "references/scheduling.md").read_text(encoding="utf-8")
    assert "scripts/select_dates.py" in skill and "previous_workday" in skill
    assert '"work_calendar": "weekdays"' in skill and ("于斯一" in skill or "已经在 `~/.world/daily.json` 里写了" in skill)
    assert "最多回看 3 个自然日" not in skill
    assert "BYDAY=MO,TU,WE,TH,FR" not in scheduling and "**Weekdays**" not in scheduling
    assert "每个自然日" in scheduling and "select_dates.py" in scheduling
