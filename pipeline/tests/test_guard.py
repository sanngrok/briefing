"""
test_guard.py — 중복 실행 가드(DB 직접 확인) 단위 테스트 (키·네트워크 불필요)

워크플로 셸 가드가 429·5xx 를 '오늘 리포트 없음'으로 오판해 재실행해도,
파이프라인이 Supabase 의 reports 를 직접 확인해 이미 있는 날은 아무것도
쓰지 않고 끝내는지 검증한다.

실행:  cd pipeline && python -m pytest tests/test_guard.py -v
"""

import json

import pipeline as P


def _write_event(tmp_path, payload):
    p = tmp_path / "event.json"
    p.write_text(json.dumps(payload), encoding="utf-8")
    return str(p)


# --- workflow_force_requested -------------------------------------------
def test_force_true_string_or_bool(tmp_path):
    assert P.workflow_force_requested(_write_event(tmp_path, {"inputs": {"force": "true"}}))
    assert P.workflow_force_requested(_write_event(tmp_path, {"inputs": {"force": True}}))


def test_force_false_or_absent(tmp_path):
    assert not P.workflow_force_requested(_write_event(tmp_path, {"inputs": {"force": "false"}}))
    assert not P.workflow_force_requested(_write_event(tmp_path, {"inputs": {"force": False}}))
    assert not P.workflow_force_requested(_write_event(tmp_path, {"inputs": {}}))
    # schedule 이벤트: inputs 자체가 없다
    assert not P.workflow_force_requested(_write_event(tmp_path, {"schedule": "0 2 * * 1-5"}))


def test_force_unreadable_event_is_false(tmp_path, monkeypatch):
    assert not P.workflow_force_requested(str(tmp_path / "missing.json"))
    bad = tmp_path / "bad.json"
    bad.write_text("{not json", encoding="utf-8")
    assert not P.workflow_force_requested(str(bad))
    monkeypatch.delenv("GITHUB_EVENT_PATH", raising=False)
    assert not P.workflow_force_requested()


# --- Supabase 가짜 --------------------------------------------------------
class _Result:
    def __init__(self, data):
        self.data = data


class _Query:
    def __init__(self, sb, table):
        self.sb, self.table = sb, table

    def select(self, cols):
        self.sb.log.append(("select", self.table, cols))
        return self

    def eq(self, col, val):
        self.sb.log.append(("eq", col, val))
        return self

    def limit(self, n):
        self.sb.log.append(("limit", n))
        return self

    def execute(self):
        return _Result(self.sb.tables.get(self.table, []))


class _FakeSB:
    def __init__(self, tables):
        self.tables = tables
        self.log = []

    def table(self, name):
        return _Query(self, name)


# --- today_report_exists --------------------------------------------------
def test_today_report_exists_queries_market_row_for_date(monkeypatch):
    sb = _FakeSB({"reports": [{"date": "2026-12-29"}]})
    monkeypatch.setattr(P, "get_sb", lambda: sb)
    assert P.today_report_exists(P.date(2026, 12, 29)) is True
    assert ("select", "reports", "date") in sb.log
    assert ("eq", "scope", "market") in sb.log
    assert ("eq", "date", "2026-12-29") in sb.log
    assert ("limit", 1) in sb.log


def test_today_report_missing_is_false(monkeypatch):
    monkeypatch.setattr(P, "get_sb", lambda: _FakeSB({"reports": []}))
    assert P.today_report_exists(P.date(2026, 12, 29)) is False


# --- skip_if_already_briefed ---------------------------------------------
def test_local_run_never_skips(monkeypatch):
    def boom(_=None):
        raise AssertionError("로컬 실행에서는 DB 가드를 조회하면 안 된다")
    monkeypatch.setattr(P, "today_report_exists", boom)
    assert P.skip_if_already_briefed(env={}) is False


def test_actions_with_force_runs_even_if_report_exists(monkeypatch, tmp_path):
    monkeypatch.setattr(P, "today_report_exists", lambda _=None: True)
    env = {"GITHUB_ACTIONS": "true",
           "GITHUB_EVENT_PATH": _write_event(tmp_path, {"inputs": {"force": "true"}})}
    assert P.skip_if_already_briefed(env=env) is False


def test_actions_skips_when_report_exists(monkeypatch, tmp_path):
    monkeypatch.setattr(P, "today_report_exists", lambda _=None: True)
    env = {"GITHUB_ACTIONS": "true",
           "GITHUB_EVENT_PATH": _write_event(tmp_path, {"inputs": {"force": "false"}})}
    assert P.skip_if_already_briefed(env=env) is True


def test_actions_runs_when_report_absent(monkeypatch, tmp_path):
    monkeypatch.setattr(P, "today_report_exists", lambda _=None: False)
    env = {"GITHUB_ACTIONS": "true",
           "GITHUB_EVENT_PATH": _write_event(tmp_path, {"inputs": {"force": "false"}})}
    assert P.skip_if_already_briefed(env=env) is False


def test_schedule_event_skips_when_report_exists(monkeypatch, tmp_path):
    monkeypatch.setattr(P, "today_report_exists", lambda _=None: True)
    env = {"GITHUB_ACTIONS": "true",
           "GITHUB_EVENT_PATH": _write_event(tmp_path, {"schedule": "0 2 * * 1-5"})}
    assert P.skip_if_already_briefed(env=env) is True


# --- main() 연결 ----------------------------------------------------------
def _patch_main(monkeypatch, skip):
    sb = _FakeSB({"tickers": [{"id": 1, "symbol": "005930", "name": "삼성전자"}]})
    monkeypatch.setattr(P, "get_sb", lambda: sb)
    calls = []
    monkeypatch.setattr(P, "skip_if_already_briefed", lambda: skip)
    for name in ("collect_prices", "collect_news", "enrich_news",
                 "aggregate_and_signal", "build_report", "notify_briefing"):
        monkeypatch.setattr(P, name, lambda *a, _n=name, **k: calls.append(_n))
    return calls


def test_main_skips_everything_when_already_briefed(monkeypatch):
    calls = _patch_main(monkeypatch, skip=True)
    P.main()
    assert calls == []


def test_main_runs_pipeline_when_not_briefed(monkeypatch):
    calls = _patch_main(monkeypatch, skip=False)
    P.main()
    assert calls == ["collect_prices", "collect_news", "enrich_news",
                     "aggregate_and_signal", "build_report", "notify_briefing"]


def test_notify_only_bypasses_guard(monkeypatch):
    sb = _FakeSB({"tickers": [{"id": 1, "symbol": "005930", "name": "삼성전자"}]})
    monkeypatch.setattr(P, "get_sb", lambda: sb)

    def boom():
        raise AssertionError("--notify-only 는 DB 가드를 타지 않는다")
    monkeypatch.setattr(P, "skip_if_already_briefed", boom)
    calls = []
    monkeypatch.setattr(P, "notify_briefing", lambda *a, **k: calls.append("notify_briefing"))
    P.main(notify_only=True)
    assert calls == ["notify_briefing"]
