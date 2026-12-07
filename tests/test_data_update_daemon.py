"""每日行情自动补全的先行契约测试。"""

import os
import io
import json
import pytest
import subprocess
import sys
import importlib
from pathlib import Path

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_SRC = os.path.join(_ROOT, "src")
if _SRC not in sys.path:
    sys.path.insert(0, _SRC)

import data_update_daemon as D  # noqa: E402


@pytest.fixture(autouse=True)
def _isolated_completion_inputs(monkeypatch):
    """Keep contract tests independent of ignored runtime data files.

    The production planner must refuse to invent dates when the official
    calendar is unavailable.  These tests exercise the positive path, so they
    inject the small calendar explicitly instead of relying on a developer's
    local ``data/trade_calendar.json``.  The round tests likewise explicitly
    enable the write-capable fallback they are testing.
    """
    import trading_calendar

    monkeypatch.setattr(
        trading_calendar,
        "_calendar_days",
        lambda: {"20261023", "20261026"},
    )
    monkeypatch.setenv("BACKFILL_ENABLED", "1")


def _plan(*, engine_day, h5i_watermark, expected_day, enabled=True):
    return D.plan_daily_completion(
        engine_day=engine_day,
        h5i_watermark=h5i_watermark,
        expected_day=expected_day,
        calendar_strength="official",
        enabled=enabled,
        today="2026-10-27",
        lookback_days=10,
    )


def test_whole_missing_trade_day_is_discovered_from_calendar():
    """已有日线没有 10-26 行时，也必须发现该交易日缺口。"""
    result = _plan(
        engine_day="2026-10-23",
        h5i_watermark="2026-10-23",
        expected_day="2026-10-26",
    )

    assert result["action"] == "trigger"
    assert result["triggered"] is True
    assert result["missing_days"] == ["20261026"]


def test_primary_and_storage_caught_up_does_not_trigger_fallback():
    result = _plan(
        engine_day="2026-10-26",
        h5i_watermark="2026-10-26",
        expected_day="2026-10-26",
    )

    assert result["action"] == "no_gap"
    assert result["triggered"] is False
    assert result["missing_days"] == []


def test_storage_only_gap_does_not_use_backup_source():
    result = _plan(
        engine_day="2026-10-26",
        h5i_watermark="2026-10-23",
        expected_day="2026-10-26",
    )

    assert result["action"] == "no_gap"
    assert result["triggered"] is False
    assert "摄入链路" in " ".join(result["reasons"])


def test_disabled_completion_does_not_even_calculate_missing_days():
    result = _plan(
        engine_day="2026-10-23",
        h5i_watermark="2026-10-23",
        expected_day="2026-10-26",
        enabled=False,
    )

    assert result["action"] == "disabled"
    assert result["triggered"] is False
    assert result["missing_days"] == []


def test_weak_calendar_is_not_treated_as_no_gap():
    result = D.plan_daily_completion(
        engine_day="2026-10-23",
        h5i_watermark="2026-10-23",
        expected_day="2026-10-26",
        calendar_strength="data_derived",
        enabled=True,
        today="2026-10-27",
        lookback_days=10,
    )

    assert result["action"] == "refuse_weak_calendar"
    assert result["triggered"] is False


def test_missing_observation_is_not_guessed():
    result = D.plan_daily_completion(
        engine_day=None,
        h5i_watermark="2026-10-23",
        expected_day="2026-10-26",
        enabled=True,
        today="2026-10-27",
        lookback_days=10,
    )

    assert result["action"] == "cannot_decide"
    assert result["triggered"] is False


def test_trigger_with_zero_lookback_stays_explicitly_unresolved():
    result = D.plan_daily_completion(
        engine_day="2026-10-23",
        h5i_watermark="2026-10-23",
        expected_day="2026-10-26",
        enabled=True,
        today="2026-10-27",
        lookback_days=0,
    )

    assert result["action"] == "trigger"
    assert result["triggered"] is True
    assert result["missing_days"] == []


def _primary_result(*, engine_day="2026-10-23", h5i_day="2026-10-23"):
    return {
        "ok": True,
        "engine_last_day": engine_day.replace("-", ""),
        "h5i_max_before": h5i_day,
        "h5i_max_after": h5i_day,
        "expected_day": "20261026",
        "calendar_strength": "official",
    }


def test_orchestration_runs_primary_before_fallback_on_double_gap():
    events = []

    def primary():
        events.append("primary")
        return _primary_result()

    def fallback(days):
        events.append(("fallback", days))
        return {
            "ok": True,
            "written": days,
            "verify": {"ok": True, "h5i_advanced": True,
                       "engine_unchanged": True},
        }

    result = D.run_daily_completion(
        primary_runner=primary,
        fallback_runner=fallback,
        enabled=True,
        lookback_days=10,
        today="2026-10-27",
    )

    assert events == ["primary", ("fallback", ["20261026"])]
    assert result["ok"] is True
    assert result["decision"]["triggered"] is True
    assert result["fallback"]["written"] == ["20261026"]


def test_orchestration_does_not_fallback_when_primary_is_caught_up():
    called = []

    def fallback(days):
        called.append(days)
        return {"ok": True, "written": days}

    result = D.run_daily_completion(
        primary_runner=lambda: _primary_result(
            engine_day="2026-10-26", h5i_day="2026-10-26"),
        fallback_runner=fallback,
        enabled=True,
        lookback_days=10,
        today="2026-10-27",
    )

    assert result["ok"] is True
    assert result["decision"]["action"] == "no_gap"
    assert called == []


def test_orchestration_does_not_fallback_for_storage_only_gap():
    called = []

    result = D.run_daily_completion(
        primary_runner=lambda: _primary_result(
            engine_day="2026-10-26", h5i_day="2026-10-23"),
        fallback_runner=lambda days: called.append(days),
        enabled=True,
        lookback_days=10,
        today="2026-10-27",
    )

    assert result["ok"] is True
    assert result["decision"]["action"] == "no_gap"
    assert called == []


def test_orchestration_rejects_partial_fallback_and_keeps_retryable():
    result = D.run_daily_completion(
        primary_runner= lambda: _primary_result(),
        fallback_runner=lambda days: {
            "ok": True,
            "written": [],
            "verify": {"ok": True, "h5i_advanced": True,
                       "engine_unchanged": True},
        },
        enabled=True,
        lookback_days=10,
        today="2026-10-27",
    )

    assert result["ok"] is False
    assert result["retryable"] is True
    assert "written" in result["error"]


def test_run_round_persists_primary_fallback_receipt(tmp_path, monkeypatch):
    mark = tmp_path / "data_update_last.json"
    monkeypatch.setattr(D, "MARK", str(mark))
    monkeypatch.setattr(D, "_now_min", lambda: D.T_CLOSE_HINT)
    monkeypatch.setattr(D, "_primary_daily_sync", lambda: _primary_result())
    monkeypatch.setattr(
        D,
        "_run_backfill_subprocess",
        lambda days: {
            "ok": True,
            "written": days,
            "verify": {"ok": True, "h5i_advanced": True,
                       "engine_unchanged": True},
        },
    )
    monkeypatch.setattr(D, "_valu_stale_day", lambda: None)
    monkeypatch.setattr(
        D,
        "_run_once",
        lambda stage, args, day=None: {
            "ok": True,
            "stage": stage,
            "out": '{"ok": true, "missing_legs": {}}',
        },
    )

    D.run_round()

    saved = mark.read_text(encoding="utf-8")
    assert '"last_round"' in saved
    assert '"daily"' in saved
    assert '"20261026"' in saved


@pytest.mark.parametrize("minute, expected", [
    (8 * 60 + 15, True),
    (9 * 60, True),
    (9 * 60 + 1, False),
    (15 * 60 + 44, False),
    (15 * 60 + 45, True),
])
def test_daily_stage_runs_in_premarket_and_after_close_only(minute, expected):
    assert D._daily_window_open(minute) is expected


def test_premarket_round_retries_published_data_stages_once(tmp_path, monkeypatch):
    mark = tmp_path / "data_update_last.json"
    monkeypatch.setattr(D, "MARK", str(mark))
    monkeypatch.setattr(D, "_now_min", lambda: 8 * 60 + 15)
    monkeypatch.setattr(D, "_primary_daily_sync", lambda: _primary_result(
        engine_day="2026-10-26", h5i_day="2026-10-26"))
    monkeypatch.setattr(D, "run_daily_completion", lambda **kwargs: {"ok": True})
    monkeypatch.setattr(D, "_valu_stale_day", lambda: "2026-10-26")
    events = []
    monkeypatch.setattr(
        D, "_sync_northbound",
        lambda: events.append("northbound") or {"ok": True}, raising=False)

    def run_once(stage, args, day=None):
        events.append(stage)
        out = '{"ok": true, "missing_legs": {}}' if stage == "margin" else ""
        return {"ok": True, "stage": stage, "day": day, "out": out}

    monkeypatch.setattr(D, "_run_once", run_once)
    D.run_round()
    D.run_round()

    assert events == ["valuation", "northbound", "margin"]
    saved = json.loads(mark.read_text(encoding="utf-8"))
    assert saved["daily_premarket_success_day"] == D.datetime.now().strftime("%Y-%m-%d")
    assert saved["northbound_premarket_success_day"] == D.datetime.now().strftime("%Y-%m-%d")
    assert saved["margin_premarket_success_day"] == D.datetime.now().strftime("%Y-%m-%d")


def test_money_flow_does_not_capture_before_close_publish_window(tmp_path, monkeypatch):
    mark = tmp_path / "data_update_last.json"
    monkeypatch.setattr(D, "MARK", str(mark))
    monkeypatch.setattr(D, "_now_min", lambda: 8 * 60 + 15)
    monkeypatch.setattr(D, "_primary_daily_sync", lambda: _primary_result(
        engine_day="2026-10-26", h5i_day="2026-10-26"))
    monkeypatch.setattr(D, "run_daily_completion", lambda **kwargs: {"ok": True})
    monkeypatch.setattr(D, "_valu_stale_day", lambda: None)
    calls = []
    monkeypatch.setattr(
        D, "_sync_northbound", lambda: {"ok": True}, raising=False)
    monkeypatch.setattr(
        D, "_run_once",
        lambda *args, **kwargs: calls.append(args) or {
            "ok": True, "out": '{"ok": true, "missing_legs": {}}'})

    D.run_round(force=True)

    assert all(args[0] != "money_flow" for args in calls)


def test_money_flow_refreshes_once_after_close_even_if_premarket_row_exists(
        tmp_path, monkeypatch):
    mark = tmp_path / "data_update_last.json"
    monkeypatch.setattr(D, "MARK", str(mark))
    monkeypatch.setattr(D, "_now_min", lambda: 17 * 60)
    monkeypatch.setattr(D, "_primary_daily_sync", lambda: _primary_result(
        engine_day="2026-10-26", h5i_day="2026-10-26"))
    monkeypatch.setattr(D, "run_daily_completion", lambda **kwargs: {"ok": True})
    monkeypatch.setattr(D, "_valu_stale_day", lambda: None)
    monkeypatch.setattr(
        D, "_sync_northbound", lambda: {"ok": True}, raising=False)
    monkeypatch.setattr(D, "_is_official_trading_day", lambda day=None: True,
                        raising=False)
    calls = []

    def run_once(stage, args, day=None):
        calls.append((stage, args))
        return {"ok": True, "stage": stage, "day": day,
                "out": '{"ok": true, "missing_legs": {}}'}

    monkeypatch.setattr(D, "_run_once", run_once)
    D.run_round()
    D.run_round()

    money_flow = [args for stage, args in calls if stage == "money_flow"]
    assert len(money_flow) == 1
    assert "--force" in money_flow[0]


def test_money_flow_does_not_label_weekend_snapshot_as_trade_day(
        tmp_path, monkeypatch):
    mark = tmp_path / "data_update_last.json"
    monkeypatch.setattr(D, "MARK", str(mark))
    monkeypatch.setattr(D, "_now_min", lambda: 17 * 60)
    monkeypatch.setattr(D, "_is_official_trading_day", lambda day=None: False,
                        raising=False)
    monkeypatch.setattr(D, "_primary_daily_sync", lambda: _primary_result(
        engine_day="2026-10-26", h5i_day="2026-10-26"))
    monkeypatch.setattr(D, "run_daily_completion", lambda **kwargs: {"ok": True})
    monkeypatch.setattr(D, "_valu_stale_day", lambda: None)
    monkeypatch.setattr(D, "_sync_northbound", lambda: {"ok": True}, raising=False)
    calls = []
    monkeypatch.setattr(
        D, "_run_once",
        lambda stage, args, day=None: calls.append(stage) or {
            "ok": True, "stage": stage,
            "out": '{"ok": true, "missing_legs": {}}',
        })

    result = D.run_round()

    assert "money_flow" not in result
    assert "money_flow" not in calls


@pytest.mark.parametrize("stage, minute, day, output", [
    ("margin", 8 * 60 + 15, None, '{"ok": false, "error": "source unavailable"}'),
    ("money_flow", 17 * 60, None, '{"ok": false, "error": "source unavailable"}'),
])
def test_auxiliary_stage_json_failure_remains_retryable(
        tmp_path, monkeypatch, stage, minute, day, output):
    mark = tmp_path / "data_update_last.json"
    monkeypatch.setattr(D, "MARK", str(mark))
    monkeypatch.setattr(D, "_now_min", lambda: minute)
    monkeypatch.setattr(D, "_primary_daily_sync", lambda: _primary_result(
        engine_day="2026-10-26", h5i_day="2026-10-26"))
    monkeypatch.setattr(D, "run_daily_completion", lambda **kwargs: {"ok": True})
    monkeypatch.setattr(D, "_valu_stale_day", lambda: None)
    monkeypatch.setattr(
        D, "_sync_northbound", lambda: {"ok": True}, raising=False)
    if stage == "money_flow":
        monkeypatch.setattr(D, "_is_official_trading_day", lambda day=None: True,
                            raising=False)
    monkeypatch.setattr(
        D, "_run_once",
        lambda called_stage, args, day=None: {
            "ok": True, "stage": called_stage, "day": day,
            "out": output if called_stage == stage else '{"ok": true, "missing_legs": {}}',
        },
    )

    result = D.run_round()

    saved = json.loads(mark.read_text(encoding="utf-8"))
    assert result[stage]["ok"] is False
    assert stage in saved["fail"]
    marker = ("margin_premarket_success_day" if stage == "margin"
              else "money_flow_close_success_day")
    assert saved.get(marker) is None


def test_backfill_timeout_preserves_subprocess_output_for_diagnosis(monkeypatch):
    monkeypatch.setattr(D, "_backfill_interpreter", lambda: "python.exe")

    def timeout(*args, **kwargs):
        raise subprocess.TimeoutExpired(
            args[0], kwargs["timeout"], output="baostock login blocked")

    monkeypatch.setattr(D.subprocess, "run", timeout)

    result = D._run_backfill_subprocess(["20261026"])

    assert result["ok"] is False
    assert "TimeoutExpired" in result["error"]
    assert "baostock login blocked" in result["output_tail"]
    assert result["timeout_s"] == D.BACKFILL_TIMEOUT_S


def test_default_backfill_timeout_allows_full_market_rate_limited_fetch(tmp_path, monkeypatch):
    # 5,212 targets at 200ms require at least 1,042s before processing.
    monkeypatch.setattr(D, "BACKFILL_TIMEOUT_S", D.BACKFILL_TIMEOUT_S)
    monkeypatch.delenv("DATA_UPDATE_BACKFILL_TIMEOUT_S", raising=False)
    importlib.reload(D)
    monkeypatch.setattr(D, "__file__", str(tmp_path / "src" / "data_update_daemon.py"))
    monkeypatch.setattr(D, "_backfill_interpreter", lambda: "python.exe")

    def completed_after_market_fetch(cmd, **kwargs):
        if kwargs["timeout"] < 1100:
            raise subprocess.TimeoutExpired(cmd, kwargs["timeout"])
        Path(cmd[-1]).write_text(json.dumps({
            "written": ["2026-10-26"], "verify": {"ok": True}, "fetch_failed": {},
        }), encoding="utf-8")
        return subprocess.CompletedProcess(cmd, 0, stdout="done")

    monkeypatch.setattr(D.subprocess, "run", completed_after_market_fetch)
    result = D._run_backfill_subprocess(["20261026"])
    assert result["ok"] is True
    assert result["written"] == ["2026-10-26"]
    assert result["fetch_failed"] == {}


def test_explicit_backfill_timeout_remains_honored(tmp_path, monkeypatch):
    monkeypatch.setattr(D, "BACKFILL_TIMEOUT_S", D.BACKFILL_TIMEOUT_S)
    monkeypatch.setenv("DATA_UPDATE_BACKFILL_TIMEOUT_S", "30")
    importlib.reload(D)
    monkeypatch.setattr(D, "__file__", str(tmp_path / "src" / "data_update_daemon.py"))
    monkeypatch.setattr(D, "_backfill_interpreter", lambda: "python.exe")

    def timeout(cmd, **kwargs):
        raise subprocess.TimeoutExpired(cmd, kwargs["timeout"])

    monkeypatch.setattr(D.subprocess, "run", timeout)
    result = D._run_backfill_subprocess(["20261026"])
    assert result["ok"] is False
    assert result["timeout_s"] == 30


def test_failed_symbol_details_survive_failed_backfill_receipt(tmp_path, monkeypatch):
    monkeypatch.setattr(D, "__file__", str(tmp_path / "src" / "data_update_daemon.py"))
    monkeypatch.setattr(D, "_backfill_interpreter", lambda: "python.exe")

    def rejected(cmd, **kwargs):
        Path(cmd[-1]).write_text(json.dumps({
            "written": [], "days": {"2026-10-26": {"status": "rejected_by_coverage"}},
            "fetch_failed": {"601200": "request timed out"},
        }), encoding="utf-8")
        return subprocess.CompletedProcess(cmd, 1, stdout="incomplete")

    monkeypatch.setattr(D.subprocess, "run", rejected)
    result = D._run_backfill_subprocess(["20261026"])
    assert result["ok"] is False
    assert result["written"] == []
    assert result["fetch_failed"] == {"601200": "request timed out"}


def test_verified_result_file_survives_post_write_console_exit(tmp_path, monkeypatch):
    monkeypatch.setattr(D, "__file__", str(tmp_path / "src" / "data_update_daemon.py"))
    monkeypatch.setattr(D, "_backfill_interpreter", lambda: "python.exe")

    def wrote_then_console_failed(cmd, **kwargs):
        assert kwargs["env"]["PYTHONIOENCODING"] == "utf-8"
        assert kwargs["env"]["PYTHONUTF8"] == "1"
        Path(cmd[-1]).write_text(json.dumps({
            "ok": True,
            "written": ["2026-10-26"],
            "verify": {"ok": True, "h5i_advanced": True,
                       "engine_unchanged": True},
            "days": {"2026-10-26": {"status": "written"}},
            "fetch_failed": {},
        }), encoding="utf-8")
        return subprocess.CompletedProcess(
            cmd, 1, stdout="UnicodeEncodeError after result file was written")

    monkeypatch.setattr(D.subprocess, "run", wrote_then_console_failed)
    result = D._run_backfill_subprocess(["20261026"])

    assert result["ok"] is True
    assert result["exit"] == 1
    assert result["written"] == ["2026-10-26"]
    assert "nonzero" in result["process_warning"].lower()


def test_once_summary_is_safe_for_legacy_windows_console(monkeypatch):
    sink = io.TextIOWrapper(io.BytesIO(), encoding="cp936")
    monkeypatch.setattr(D.sys, "stdout", sink)
    monkeypatch.setattr(D.sys, "argv", ["data_update_daemon.py", "--once"])
    monkeypatch.setattr(D, "run_round", lambda force=True: {"note": "⇒"})

    D.main()
    sink.flush()

    assert b"\\u21d2" in sink.buffer.getvalue()


def test_daily_failure_receipt_survives_later_round_without_daily_stage(
    tmp_path, monkeypatch
):
    mark = tmp_path / "data_update_last.json"
    monkeypatch.setattr(D, "MARK", str(mark))
    monkeypatch.setattr(D, "_now_min", lambda: D.T_CLOSE_HINT)
    monkeypatch.setattr(D, "_primary_daily_sync", lambda: _primary_result())
    monkeypatch.setattr(
        D,
        "_run_backfill_subprocess",
        lambda days: {"ok": False, "written": [], "error": "login timeout"},
    )
    monkeypatch.setattr(D, "_valu_stale_day", lambda: None)
    monkeypatch.setattr(
        D,
        "_run_once",
        lambda stage, args, day=None: {
            "ok": True,
            "stage": stage,
            "out": '{"ok": true, "missing_legs": {}}',
        },
    )

    first = D.run_round()
    first_saved = json.loads(mark.read_text(encoding="utf-8"))
    assert first["daily"]["ok"] is False
    assert first_saved["daily_last"]["error"]

    second = D.run_round()
    second_saved = json.loads(mark.read_text(encoding="utf-8"))
    assert "daily" not in second
    assert second_saved["daily_last"] == first_saved["daily_last"]
