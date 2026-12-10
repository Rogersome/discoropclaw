"""The unattended laptop launcher (deploy/laptop_day.py) and the Alpaca retries it relies on."""
import importlib.util
import sys
import time
from pathlib import Path
from types import SimpleNamespace

import pytest
import requests

ROOT = Path(__file__).resolve().parent.parent


def _launcher():
    spec = importlib.util.spec_from_file_location("laptop_day", ROOT / "deploy" / "laptop_day.py")
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod  # dataclasses look the module up while it loads
    spec.loader.exec_module(mod)
    return mod


LD = _launcher()


def _run(jobs, **kw):
    said = []
    LD.supervise(jobs, {}, said.append, sleep=lambda s: time.sleep(0.02), tick_s=0, first_status_s=0,
                 status_every_s=0, **kw)
    return said


def _py(code):
    return [sys.executable, "-c", code]


def test_backtest_is_retried_until_it_succeeds(tmp_path):
    marker, log = tmp_path / "failed-once", tmp_path / "bt.log"
    code = (f"import pathlib,sys; m=pathlib.Path(r'{marker}')\n"
            "if m.exists(): print('all days done'); sys.exit(0)\n"
            "m.touch(); print('network dropped'); sys.exit(3)")
    job = LD.Job("backtest", _py(code), log, always=False, delay_s=0, on_success=lambda: ["H3 holds"])
    said = _run([job])
    assert job.finished and job.attempts == 2
    assert any("exit code 3; trying again" in s for s in said)
    assert "backtest: finished" in said and "  H3 holds" in said
    text = log.read_text(encoding="utf-8")
    assert text.count("=== ") == 2 and "network dropped" in text and "all days done" in text


def test_backtest_gives_up_after_its_attempts(tmp_path):
    job = LD.Job("backtest", _py("import sys; sys.exit(2)"), tmp_path / "bt.log", always=False, delay_s=0,
                 max_attempts=2)
    said = _run([job])
    assert job.gave_up and not job.finished and job.attempts == 2
    assert any("after 2 attempts" in s for s in said)


def test_forward_test_restarts_but_not_when_it_fails_at_start(tmp_path):
    log = tmp_path / "fw.log"
    job = LD.Job("forward test", _py("print('set APCA_API_KEY_ID'); raise SystemExit(1)"), log, always=True,
                 delay_s=0)
    said = _run([job])
    assert job.gave_up and job.attempts == LD.QUICK_EXITS_TO_GIVE_UP
    assert any("not restarting" in s and "set APCA_API_KEY_ID" in s for s in said)


def test_a_long_forward_run_resets_the_quick_exit_count():
    class Ended:
        def poll(self):
            return 1

    job = LD.Job("forward test", ["x"], Path("fw.log"), always=True, delay_s=120)
    job.quick_exits, job.proc, job.started = 3, Ended(), 0.0
    job.poll({}, 100.0, lambda s: None)  # it ran 100 s: a real run that ended, not a start-up failure
    assert job.quick_exits == 0 and not job.gave_up and job.next_start == 220.0
    job.proc, job.started = Ended(), 219.0
    job.poll({}, 230.0, lambda s: None)
    assert job.quick_exits == 1


def test_ctrl_c_stops_the_processes(tmp_path):
    job = LD.Job("forward test", _py("import time; time.sleep(60)"), tmp_path / "fw.log", always=True)
    ticks = []

    def sleep(s):
        ticks.append(s)
        if len(ticks) == 3:
            raise KeyboardInterrupt
        time.sleep(0.05)

    said = []
    t = time.time()
    LD.supervise([job], {}, said.append, sleep=sleep, tick_s=0, stop_wait_s=0.2)
    assert time.time() - t < 15 and job.proc is None
    assert said[-1].startswith("Stopped.")


def test_status_lines_show_each_logs_latest_line(tmp_path):
    job = LD.Job("forward test", _py("print('Alpaca OK (320 SPY candles)', flush=True); import time; time.sleep(30)"),
                 tmp_path / "fw.log", always=True)
    said, n = [], []

    def sleep(s):
        n.append(s)
        if any("Alpaca OK" in x for x in said) or len(n) > 400:
            raise KeyboardInterrupt
        time.sleep(0.02)

    LD.supervise([job], {}, said.append, sleep=sleep, tick_s=0, first_status_s=0, status_every_s=0, stop_wait_s=0.2)
    assert "forward test: Alpaca OK (320 SPY candles)" in said
    assert sum("Alpaca OK" in s for s in said) == 1  # an unchanged line is not repeated


def test_build_jobs_shares_the_alpaca_rate_when_both_run():
    both = LD.build_jobs(LD.BACKTEST, LD.FORWARD, "s", python="py")
    bt, fw = both
    assert bt.argv[:3] == ["py", "-m", "tradeagent"] and "runs/bt-alpaca-1y" in bt.argv
    assert bt.argv[-2:] == ["--alpaca-per-minute", str(LD.SHARED_PER_MINUTE)]
    assert fw.argv == ["py", "-m", "tradeagent", "paper-scanner", "--mode", "h2"] and fw.always
    alone = LD.build_jobs(LD.BACKTEST, None, "s", python="py")
    assert len(alone) == 1 and "--alpaca-per-minute" not in alone[0].argv
    assert [j.name for j in LD.build_jobs(None, LD.FORWARD, "s")] == ["forward test"]


def test_last_line_and_report_section(tmp_path):
    log = tmp_path / "a.log"
    log.write_bytes("first\nday 3/250, t ≥ 1.65\r\n\n".encode("utf-8"))
    assert LD.last_line(log) == "day 3/250, t ≥ 1.65"
    assert LD.last_line(tmp_path / "missing.log") == ""
    rep = tmp_path / "report.md"
    rep.write_text("# Report\n\n## Hypotheses fixed before testing\n\n- H3: holds\n\n## Arms\nx\n", encoding="utf-8")
    assert LD.section(rep, "## Hypotheses") == ["## Hypotheses fixed before testing", "", "- H3: holds", ""]


def test_launcher_needs_alpaca_keys(monkeypatch, capsys):
    monkeypatch.delenv("APCA_API_KEY_ID", raising=False)
    monkeypatch.delenv("APCA_API_SECRET_KEY", raising=False)
    assert LD.main([]) == 1
    assert "APCA_API_KEY_ID" in capsys.readouterr().out


def test_keep_awake_is_windows_only():
    if sys.platform != "win32":
        assert LD.keep_awake(True) is False and LD.keep_awake(False) is False


# ---------------------------------------------------------------- the retries it relies on
class _Resp:
    def __init__(self, code, payload=None, headers=None):
        self.status_code, self._payload, self.headers, self.text = code, payload or {}, headers or {}, "x"

    def json(self):
        return self._payload

    def raise_for_status(self):
        if self.status_code >= 400:
            raise requests.HTTPError(f"HTTP {self.status_code}", response=self)


def _keys(monkeypatch):
    monkeypatch.setenv("APCA_API_KEY_ID", "k")
    monkeypatch.setenv("APCA_API_SECRET_KEY", "s")


def test_alpaca_feed_retries_rate_limits_and_dropped_connections(monkeypatch):
    from tradeagent.data import AlpacaFeed

    _keys(monkeypatch)
    f = AlpacaFeed("SPY", 900)
    waits = []
    f._sleep = waits.append
    seq = [requests.ConnectionError("reset"), _Resp(429, headers={"Retry-After": "3"}), _Resp(200, {"ok": 1})]

    def get(url, params=None, timeout=None):
        x = seq.pop(0)
        if isinstance(x, Exception):
            raise x
        return x

    f.session.get = get
    assert f._get("u") == {"ok": 1} and waits == [1, 3.0]
    f.session.get = lambda *a, **k: _Resp(429)
    with pytest.raises(requests.HTTPError):
        f._get("u")
    f.session.get = lambda *a, **k: _Resp(401)
    with pytest.raises(ValueError, match="refused the keys"):
        f._get("u")


def test_alpaca_history_retries_a_dropped_connection(monkeypatch, tmp_path):
    from tradeagent import universe

    _keys(monkeypatch)
    h = universe.AlpacaHistory(tmp_path, per_minute=6000)
    monkeypatch.setattr(universe.time, "sleep", lambda s: None)
    seq = [requests.ConnectionError("reset"), _Resp(200, {"bars": {}})]

    def get(url, params=None, timeout=None):
        x = seq.pop(0)
        if isinstance(x, Exception):
            raise x
        return x

    h.http.get = get
    assert h._get("u", {}) == {"bars": {}} and h.calls == 2


def test_backtest_alpaca_rate_option(monkeypatch, tmp_path):
    from tradeagent.cli import make_history

    _keys(monkeypatch)
    scfg = SimpleNamespace(data_feed="sip", bar_minutes=5)
    h = make_history(SimpleNamespace(source="alpaca", cache=str(tmp_path), alpaca_per_minute=120), scfg)
    assert h.min_gap == pytest.approx(0.5)
    h = make_history(SimpleNamespace(source="alpaca", cache=str(tmp_path)), scfg)  # scan has no such option
    assert h.min_gap == pytest.approx(60 / 180)


def test_phone_progress_line():
    line = "2025-06-23: 1422 candidates | day 25/250, 30m 01s elapsed, about 4h 30m 10s left, 180 requests"
    out = LD.progress(line)
    assert out.startswith("▓░░░░░░░░░ 10%  day 25/250, about 4h 30m 10s left\n") and out.endswith(line)
    assert LD.progress("Alpaca OK (320 SPY candles)") == "Alpaca OK (320 SPY candles)"


def test_ntfy_posts_and_never_raises():
    sent = []
    n = LD.Ntfy("ta-test", post=lambda url, **kw: sent.append((url, kw)))
    n.send("day 5/250", priority="high", tags="warning")
    url, kw = sent[0]
    assert url == "https://ntfy.sh/ta-test" and kw["data"] == "day 5/250".encode("utf-8")
    assert kw["headers"] == {"Title": "tradeagent", "Priority": "high", "Tags": "warning"} and kw["timeout"] == 10

    def down(url, **kw):
        raise OSError("no network")

    n = LD.Ntfy("ta-test", post=down)
    n.send("x")
    assert n.failures == 1
