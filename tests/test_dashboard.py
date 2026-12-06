import json
import threading
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer

import pytest

from tradeagent.config import AgentConfig
from tradeagent.dashboard import DashboardData, make_handler, tail_jsonl
from tradeagent.decider import HeuristicDecider
from tradeagent.journal import Journal
from tradeagent.synth import synthetic_candles

from .conftest import make_setup
from .test_loop import make_agent, run


def test_tail_jsonl_reads_the_end_and_skips_a_half_written_line(tmp_path):
    p = tmp_path / "x.jsonl"
    with open(p, "w", encoding="utf-8") as f:
        for i in range(5000):
            f.write(json.dumps({"i": i, "pad": "x" * 50}) + "\n")
        f.write('{"i": 5000, "pad": "trunc')  # the agent is mid-write
    out = tail_jsonl(p, 10, block=1024)
    assert [r["i"] for r in out] == list(range(4990, 5000))
    assert tail_jsonl(tmp_path / "missing.jsonl", 10) == []


@pytest.fixture
def run_dir(tmp_path):
    candles = synthetic_candles(400, seed=3, granularity_s=60)
    agent = make_agent(tmp_path, HeuristicDecider(), setups=[make_setup("s1")])
    agent.journal = Journal(tmp_path / "journal")
    run(agent, candles)
    return tmp_path


def _data(run_dir):
    return DashboardData(run_dir, AgentConfig(granularity_s=60), [make_setup("s1")], "BTC-USD")


def test_state_has_everything_the_page_needs(run_dir):
    st = _data(run_dir).state(None)
    assert not st["unchanged"]
    assert st["meta"]["setups"][0]["name"] == "s1"
    assert st["steps"] and st["decisions"] and st["candles"]
    last = st["steps"][-1]
    for key in ("price", "equity", "det_risk", "snapshot", "position_qty", "bracket", "kill_file"):
        assert key in last
    ts = [c["ts_open"] for c in st["candles"]]
    assert ts == sorted(set(ts))  # de-duplicated and ordered
    # nothing changed since: the server says so instead of resending everything
    assert _data(run_dir).state(st["v"])["unchanged"]


@pytest.fixture
def server(run_dir):
    data = _data(run_dir)
    srv = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(data, "secret-token"))
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{srv.server_address[1]}", data
    srv.shutdown()
    srv.server_close()


def _post(url, body, token=None):
    req = urllib.request.Request(url, data=json.dumps(body).encode(), method="POST",
                                 headers={"Content-Type": "application/json",
                                          **({"X-Dashboard-Token": token} if token else {})})
    return urllib.request.urlopen(req, timeout=5)


def test_page_and_api_are_served(server):
    base, _ = server
    html = urllib.request.urlopen(base + "/", timeout=5).read().decode()
    assert "secret-token" in html and "__TOKEN__" not in html
    st = json.loads(urllib.request.urlopen(base + "/api/state", timeout=5).read())
    assert st["meta"]["product"] == "BTC-USD"


def test_kill_switch_needs_the_token(server):
    base, data = server
    with pytest.raises(urllib.error.HTTPError) as e:
        _post(base + "/api/kill", {"action": "stop"})
    assert e.value.code == 403 and not data.kill_file.exists()
    assert json.loads(_post(base + "/api/kill", {"action": "stop"}, "secret-token").read())["kill_file"] is True
    assert data.kill_file.exists()
    assert json.loads(_post(base + "/api/kill", {"action": "resume"}, "secret-token").read())["kill_file"] is False
    with pytest.raises(urllib.error.HTTPError) as e:
        _post(base + "/api/kill", {"action": "delete-everything"}, "secret-token")
    assert e.value.code == 400
