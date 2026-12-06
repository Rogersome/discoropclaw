"""Local real-time dashboard for a running agent.

    python -m tradeagent ui --run-dir runs     # every run under runs/, with a selector

It reads the journal the agent writes (it never places orders) and serves one page on
http://127.0.0.1:<port>. The only thing it can change is the KILL file, which stops new risk;
that needs a token embedded in the served page, so another website cannot trigger it.
"""
from __future__ import annotations

import dataclasses
import json
import secrets
import threading
import time
import webbrowser
from dataclasses import dataclass, field
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Callable, Dict, List, Optional
from urllib.parse import unquote

from .config import AgentConfig
from .schema import SetupSpec

PAGE = Path(__file__).with_name("dashboard.html")
KINDS = ("steps", "decisions", "shadows", "candles", "fills", "trades", "escalations", "errors")
LIMITS = {"steps": 400, "decisions": 2400, "shadows": 2400, "candles": 1500, "fills": 300, "trades": 300,
          "escalations": 200, "errors": 100}


def tail_jsonl(path: Path, max_lines: int, block: int = 1 << 16) -> List[dict]:
    """The last `max_lines` JSON records of a file, read from the end. Skips a half-written line."""
    if not path.exists():
        return []
    with open(path, "rb") as f:
        f.seek(0, 2)
        pos = f.tell()
        data = b""
        while pos > 0 and data.count(b"\n") <= max_lines + 1:
            step = min(block, pos)
            pos -= step
            f.seek(pos)
            data = f.read(step) + data
    lines = data.splitlines()
    if pos > 0:
        lines = lines[1:]  # the first line may start mid-record
    out = []
    for line in lines[-(max_lines + 1):]:  # one spare, in case the last line is half-written
        line = line.strip()
        if not line:
            continue
        try:
            out.append(json.loads(line))
        except json.JSONDecodeError:
            continue  # the agent is writing this line right now
    return out[-max_lines:]


@dataclass
class Ticker:
    """Polls the exchange for the last trade price, for display only."""

    feed: object
    interval_s: float = 10.0
    price: Optional[float] = None
    ts: Optional[float] = None
    error: Optional[str] = None
    _stop: threading.Event = field(default_factory=threading.Event)

    def start(self) -> None:
        if self.feed is not None:
            threading.Thread(target=self._run, daemon=True).start()

    def _run(self) -> None:
        while not self._stop.is_set():
            try:
                self.price, self.ts, self.error = self.feed.ticker(), time.time(), None
            except Exception as e:  # display only: report and keep going
                self.error = f"{type(e).__name__}: {e}"[:300]
            self._stop.wait(self.interval_s)


@dataclass
class DashboardData:
    run_dir: Path
    cfg: AgentConfig
    setups: List[SetupSpec]
    product: str
    exchange: Optional[str] = None
    ticker: Optional[Ticker] = None
    run_meta: Optional[dict] = None

    @property
    def journal_dir(self) -> Path:
        return self.run_dir / "journal"

    @property
    def kill_file(self) -> Path:
        return self.run_dir / self.cfg.risk.kill_switch_file

    def version(self) -> str:
        parts = []
        for k in KINDS:
            p = self.journal_dir / f"{k}.jsonl"
            parts.append(f"{p.stat().st_size}:{p.stat().st_mtime_ns}" if p.exists() else "-")
        parts.append("K" if self.kill_file.exists() else "k")
        return "|".join(parts)

    def state(self, since_version: Optional[str]) -> dict:
        v = self.version()
        live = None
        if self.ticker is not None:
            live = {"price": self.ticker.price, "ts": self.ticker.ts, "error": self.ticker.error,
                    "exchange": self.exchange}
        base = {"v": v, "server_time": time.time(), "live": live, "kill_file": self.kill_file.exists()}
        if since_version == v:
            return {**base, "unchanged": True}
        data = {k: tail_jsonl(self.journal_dir / f"{k}.jsonl", LIMITS[k]) for k in KINDS}
        data["candles"] = sorted({c["ts_open"]: c for c in data["candles"]}.values(), key=lambda c: c["ts_open"])
        risk_file = self.run_dir / "risk_state.json"
        risk = json.loads(risk_file.read_text(encoding="utf-8")) if risk_file.exists() else None
        return {
            **base,
            "unchanged": False,
            "meta": {
                "run_dir": str(self.run_dir),
                "product": self.product,
                "market": self.cfg.market,
                "exchange": self.exchange,
                "granularity_s": self.cfg.granularity_s,
                "gate": {"min_setup_quality": self.cfg.gate.min_setup_quality,
                         "min_direction_prob": self.cfg.gate.min_direction_prob,
                         "block_toxic_flow": self.cfg.gate.block_toxic_flow,
                         "kelly_multiplier": self.cfg.gate.kelly_multiplier},
                "risk": {"max_drawdown": self.cfg.risk.max_drawdown,
                         "max_position_frac": self.cfg.risk.max_position_frac,
                         "max_daily_loss": self.cfg.risk.max_daily_loss},
                "fee_bps": self.cfg.costs.taker_fee_bps,
                "decider": self.cfg.decider.kind,
                "decider_model": self.cfg.decider.claude_model if self.cfg.decider.kind == "claude" else "",
                **({"run_decider": self.run_meta.get("decider"),
                    "decider_model": self.run_meta.get("decider_model", ""),
                    "shadows": self.run_meta.get("shadows", [])} if self.run_meta else {}),
                "shadows": list(self.cfg.decider.shadows),
                "setups": [s.model_dump(mode="json") for s in self.setups
                           if s.enabled and s.symbol == self.product],
            },
            "risk_state": risk,
            **data,
        }

    def set_kill(self, stop: bool) -> bool:
        if stop:
            self.run_dir.mkdir(parents=True, exist_ok=True)
            self.kill_file.write_text(f"created from dashboard at {time.strftime('%Y-%m-%d %H:%M:%S')}\n",
                                      encoding="utf-8")
        elif self.kill_file.exists():
            self.kill_file.unlink()
        return self.kill_file.exists()


def _run_meta(run_dir: Path) -> Optional[dict]:
    p = run_dir / "run_meta.json"
    try:
        return json.loads(p.read_text(encoding="utf-8")) if p.exists() else None
    except (OSError, json.JSONDecodeError):
        return None


@dataclass
class RunCatalog:
    """Every run folder under `root` (the root itself, or up to two levels below it) that has a
    journal. Each run is described by its run_meta.json; older runs fall back to the CLI defaults."""

    root: Path
    default_cfg: AgentConfig
    default_setups: List[SetupSpec]
    default_product: str = "BTC-USD"
    default_exchange: Optional[str] = None
    feed_factory: Optional[Callable[[str, str, int], object]] = None  # (exchange, product, granularity)
    _cache: Dict[str, DashboardData] = field(default_factory=dict)

    def discover(self) -> List[str]:
        found = []
        candidates = [self.root] + sorted(p for p in self.root.glob("*") if p.is_dir()) + \
            sorted(p for p in self.root.glob("*/*") if p.is_dir())
        for d in candidates:
            if (d / "journal").is_dir():
                rel = d.relative_to(self.root).as_posix()
                found.append("." if rel == "." else rel)
        return found

    def describe(self) -> List[dict]:
        out = []
        for rid in self.discover():
            meta = _run_meta(self.root / rid) or {}
            out.append({"id": rid, "product": meta.get("product"), "market": meta.get("market"),
                        "granularity_s": meta.get("granularity_s"), "decider": meta.get("decider")})
        return out

    def get(self, run_id: Optional[str]) -> DashboardData:
        runs = self.discover()
        if not runs:
            raise LookupError(f"no runs with a journal under {self.root}")
        if run_id not in runs:  # also rejects any path that is not a discovered run
            run_id = runs[0]
        if run_id not in self._cache:
            self._cache[run_id] = self._build(run_id)
        return self._cache[run_id]

    def _build(self, run_id: str) -> DashboardData:
        run_dir = self.root / run_id
        meta = _run_meta(run_dir)
        if meta:
            cfg = AgentConfig.from_dict(meta["config"])
            setups = [SetupSpec(**x) for x in meta["setups"]]
            product, exchange = meta["product"], meta.get("exchange")
        else:
            cfg, setups, product, exchange = self.default_cfg, self.default_setups, self.default_product, self.default_exchange
            last = tail_jsonl(run_dir / "journal" / "steps.jsonl", 1)
            if last:
                product = last[0].get("symbol") or product
                if last[0].get("granularity_s"):
                    cfg = dataclasses.replace(cfg, granularity_s=int(last[0]["granularity_s"]))
        ticker = None
        if exchange and self.feed_factory is not None:
            try:
                ticker = Ticker(self.feed_factory(exchange, product, cfg.granularity_s))
                ticker.start()
            except Exception as e:  # e.g. missing Alpaca keys in this window: show it, keep going
                ticker = Ticker(None, error=f"{type(e).__name__}: {e}"[:300])
        return DashboardData(run_dir, cfg, setups, product, exchange.capitalize() if exchange else None, ticker,
                             run_meta=meta)


def make_handler(data, token: str):
    """`data` is a RunCatalog, or a single DashboardData (one run)."""
    page = PAGE.read_text(encoding="utf-8").replace("__TOKEN__", token)

    def pick(run_id):
        return data.get(run_id) if isinstance(data, RunCatalog) else data

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):  # keep the console quiet
            pass

        def _send(self, status: int, body: bytes, ctype: str) -> None:
            self.send_response(status)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.end_headers()
            self.wfile.write(body)

        def _json(self, status: int, obj) -> None:
            self._send(status, json.dumps(obj).encode("utf-8"), "application/json")

        def do_GET(self):
            path, _, query = self.path.partition("?")
            if path == "/":
                self._send(HTTPStatus.OK, page.encode("utf-8"), "text/html; charset=utf-8")
            elif path == "/api/runs":
                runs = data.describe() if isinstance(data, RunCatalog) else [{"id": ".", "product": data.product}]
                self._json(HTTPStatus.OK, {"runs": runs})
            elif path == "/api/state":
                params = {k: unquote(v) for k, v in (p.split("=", 1) for p in query.split("&") if "=" in p)}
                try:
                    d = pick(params.get("run"))
                    self._json(HTTPStatus.OK, {**d.state(params.get("v")), "run": params.get("run")})
                except Exception as e:  # never take the page down; show the error in it
                    self._json(HTTPStatus.INTERNAL_SERVER_ERROR, {"error": f"{type(e).__name__}: {e}"})
            else:
                self._send(HTTPStatus.NOT_FOUND, b"not found", "text/plain")

        def do_POST(self):
            if self.path != "/api/kill":
                return self._send(HTTPStatus.NOT_FOUND, b"not found", "text/plain")
            if not secrets.compare_digest(self.headers.get("X-Dashboard-Token", ""), token):
                return self._json(HTTPStatus.FORBIDDEN, {"error": "bad token"})
            length = min(int(self.headers.get("Content-Length", "0") or 0), 1024)
            try:
                body = json.loads(self.rfile.read(length) or b"{}")
            except json.JSONDecodeError:
                body = {}
            action = body.get("action")
            if action not in ("stop", "resume"):
                return self._json(HTTPStatus.BAD_REQUEST, {"error": "action must be stop or resume"})
            try:
                d = pick(body.get("run"))
            except LookupError as e:
                return self._json(HTTPStatus.NOT_FOUND, {"error": str(e)})
            self._json(HTTPStatus.OK, {"kill_file": d.set_kill(action == "stop")})

    return Handler


def serve(data, port: int = 8765, open_browser: bool = True) -> None:
    token = secrets.token_urlsafe(24)
    server = ThreadingHTTPServer(("127.0.0.1", port), make_handler(data, token))
    url = f"http://127.0.0.1:{port}/"
    if isinstance(data, RunCatalog):
        runs = data.discover()
        print(f"Dashboard: {url}  ({len(runs)} run(s) under {data.root}: {', '.join(runs) or 'none yet'}; Ctrl+C to stop)")
    else:
        print(f"Dashboard: {url}  (reading {data.journal_dir}; Ctrl+C to stop)")
        if data.ticker is not None:
            data.ticker.start()
    if open_browser:
        threading.Timer(0.5, lambda: webbrowser.open(url)).start()
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
