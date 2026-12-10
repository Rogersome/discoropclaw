"""Leave the laptop running unattended: an Alpaca backtest (default: the H5 test) and the forward test.

Run it from the project folder and leave the window open:

    .venv\\Scripts\\python deploy\\laptop_day.py

What it does:
- keeps Windows from going to sleep while this window is open (the screen may still turn off; closing
  the lid can still put the laptop to sleep, depending on the power settings)
- runs the backtest and the forward test as two separate processes, each writing to runs/logs/
- if the forward test stops (a network drop, for example), starts it again after 2 minutes; the
  backtest is tried again up to 5 times and resumes from its cache
- when both run, the backtest uses 150 Alpaca requests a minute instead of 180, leaving room for the
  forward test on the same account (the free plan allows about 200 a minute)
- prints a status line when something changes (at most every 10 minutes); Ctrl+C stops everything

Options: --no-forward, --no-backtest, --forward-args "--mode h2 --broker alpaca-paper",
--backtest-args "backtest --source alpaca --days 250 ...". No Databento runs: they cost money.

Watch it on your phone: --ntfy <topic> also sends every status line to https://ntfy.sh/<topic>.
Open that address in the phone's browser, or subscribe to the topic in the free ntfy app for push
notifications. Pick a long random topic: anyone who knows it can read the messages (progress lines
and the final hypotheses summary; never keys).
"""
from __future__ import annotations

import argparse
import datetime as dt
import os
import re
import subprocess
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Dict, List, Optional

REPO = Path(__file__).resolve().parent.parent
BACKTEST = "backtest --source alpaca --days 250 --end 2025-06-13 --out runs/bt-alpaca-h5"  # the H5 test
FORWARD = "paper-scanner --mode h2"
SHARED_PER_MINUTE = 150
QUICK_EXIT_S = 60.0  # a forward test that ends this fast is failing at start-up (keys, config)
QUICK_EXITS_TO_GIVE_UP = 4


def keep_awake(on: bool) -> bool:
    """Ask Windows not to sleep while this process runs (False elsewhere: nothing to do)."""
    if sys.platform != "win32":
        return False
    import ctypes

    es_continuous, es_system_required = 0x80000000, 0x00000001
    flags = es_continuous | (es_system_required if on else 0)
    return bool(ctypes.windll.kernel32.SetThreadExecutionState(flags))


def rel(path: Path) -> str:
    try:
        return str(path.relative_to(REPO))
    except ValueError:
        return str(path)


def last_line(path: Path, size: int = 8192) -> str:
    """The last non-empty line of a log file ('' if none)."""
    try:
        with open(path, "rb") as f:
            f.seek(0, 2)
            n = f.tell()
            f.seek(max(0, n - size))
            text = f.read().decode("utf-8", "replace")
    except OSError:
        return ""
    lines = [ln.strip() for ln in text.replace("\r", "\n").splitlines()
             if ln.strip() and not ln.startswith("=== ")]  # skip the launcher's own start headers
    return lines[-1] if lines else ""


def section(path: Path, heading: str) -> List[str]:
    """Lines of a markdown section, from the heading that starts with `heading` to the next '## '."""
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except OSError:
        return []
    out: List[str] = []
    for ln in lines:
        if out and ln.startswith("## "):
            break
        if out or ln.startswith(heading):
            out.append(ln)
    return out


DAY_RE = re.compile(r"day (\d+)/(\d+)")
LEFT_RE = re.compile(r"about ([\dhms ]+?) left")


def progress(line: str) -> str:
    """A phone-friendly version of a backtest day line; other lines unchanged."""
    m = DAY_RE.search(line)
    if not m:
        return line
    done, total = int(m.group(1)), int(m.group(2))
    pct = 100 * done / max(total, 1)
    bar = "▓" * int(pct // 10) + "░" * (10 - int(pct // 10))
    left = LEFT_RE.search(line)
    return f"{bar} {pct:.0f}%  day {done}/{total}" + (f", about {left.group(1)} left" if left else "") \
        + f"\n{line}"


class Ntfy:
    """Sends messages to an ntfy.sh topic. Never raises: a phone message is not worth stopping for."""

    def __init__(self, topic: str, server: str = "https://ntfy.sh", post=None):
        self.url = f"{server.rstrip('/')}/{topic}"
        self.failures = 0
        self._post = post
        if post is None:
            try:
                import truststore  # same TLS setup as the app (antivirus or proxies that re-sign HTTPS)

                truststore.inject_into_ssl()
            except Exception:
                pass
            import requests

            self._post = requests.post

    def send(self, message: str, title: str = "tradeagent", priority: str = "default", tags: str = "") -> None:
        headers = {"Title": title, "Priority": priority}
        if tags:
            headers["Tags"] = tags
        try:
            self._post(self.url, data=message.encode("utf-8"), headers=headers, timeout=10)
        except Exception:
            self.failures += 1


@dataclass
class Job:
    name: str
    argv: List[str]
    log: Path
    always: bool  # True: restart whenever it stops; False: retry until it succeeds
    max_attempts: int = 5
    delay_s: float = 120.0
    on_success: Optional[Callable[[], List[str]]] = None
    proc: Optional[subprocess.Popen] = None
    attempts: int = 0
    quick_exits: int = 0
    started: float = 0.0
    next_start: float = 0.0
    finished: bool = False
    gave_up: bool = False
    _out: object = field(default=None, repr=False)

    @property
    def done(self) -> bool:
        return self.finished or self.gave_up

    def start(self, env: Dict[str, str], now: float, say: Callable[[str], None]) -> None:
        self.attempts += 1
        self.log.parent.mkdir(parents=True, exist_ok=True)
        self._out = open(self.log, "ab")
        stamp = dt.datetime.fromtimestamp(now).strftime("%Y-%m-%d %H:%M")
        self._out.write(f"\n=== {stamp} start {self.attempts}: {' '.join(self.argv[1:])}\n".encode("utf-8"))
        self._out.flush()
        self.proc = subprocess.Popen(self.argv, cwd=str(REPO), env=env, stdout=self._out, stderr=subprocess.STDOUT)
        self.started = now
        say(f"{self.name}: started (attempt {self.attempts}), log {rel(self.log)}")

    def _closed(self) -> None:
        if self._out is not None:
            self._out.close()
            self._out = None
        self.proc = None

    def poll(self, env: Dict[str, str], now: float, say: Callable[[str], None]) -> None:
        if self.done:
            return
        if self.proc is None:
            if now >= self.next_start:
                self.start(env, now, say)
            return
        code = self.proc.poll()
        if code is None:
            return
        ran = now - self.started
        self._closed()
        if not self.always:
            if code == 0:
                self.finished = True
                say(f"{self.name}: finished")
                for ln in (self.on_success() if self.on_success else []):
                    say("  " + ln)
            elif self.attempts >= self.max_attempts:
                self.gave_up = True
                say(f"{self.name}: stopped with exit code {code} after {self.attempts} attempts; "
                    f"see {rel(self.log)}")
            else:
                self.next_start = now + self.delay_s
                say(f"{self.name}: stopped with exit code {code}; trying again in {self.delay_s / 60:.0f} min "
                    f"(it resumes from the cache)")
            return
        self.quick_exits = self.quick_exits + 1 if ran < QUICK_EXIT_S else 0
        if self.quick_exits >= QUICK_EXITS_TO_GIVE_UP:
            self.gave_up = True
            say(f"{self.name}: stopped {self.quick_exits} times right after starting (exit code {code}); "
                f"not restarting. Last line: {last_line(self.log)}")
            return
        self.next_start = now + self.delay_s
        say(f"{self.name}: stopped (exit code {code}) after {ran / 60:.0f} min; restarting in "
            f"{self.delay_s / 60:.0f} min")

    def stop(self, wait_s: float = 30.0) -> None:
        if self.proc is not None:
            try:
                self.proc.wait(timeout=wait_s)  # on Windows it got the same Ctrl+C and is shutting down
            except subprocess.TimeoutExpired:
                self.proc.terminate()
                try:
                    self.proc.wait(timeout=10)
                except subprocess.TimeoutExpired:
                    self.proc.kill()
        self._closed()


def build_jobs(backtest: Optional[str], forward: Optional[str], stamp: str,
               python: str = sys.executable) -> List[Job]:
    jobs: List[Job] = []
    logs = REPO / "runs" / "logs"
    if backtest:
        args = backtest.split()
        if forward and "--alpaca-per-minute" not in args:
            args += ["--alpaca-per-minute", str(SHARED_PER_MINUTE)]
        out = args[args.index("--out") + 1] if "--out" in args else "runs/backtest-scanner"
        report = REPO / out / "report.md"
        jobs.append(Job("backtest", [python, "-m", "tradeagent", *args], logs / f"backtest-{stamp}.log",
                        always=False,
                        on_success=lambda: section(report, "## Hypotheses") or [f"report: {report}"]))
    if forward:
        jobs.append(Job("forward test", [python, "-m", "tradeagent", *forward.split()],
                        logs / f"forward-{stamp}.log", always=True))
    return jobs


def supervise(jobs: List[Job], env: Dict[str, str], say: Callable[[str], None],
              now: Callable[[], float] = time.time, sleep: Callable[[float], None] = time.sleep,
              tick_s: float = 5.0, first_status_s: float = 60.0, status_every_s: float = 600.0,
              stop_wait_s: float = 30.0) -> None:
    """Run until every job is done (a forward test only ends by giving up) or Ctrl+C."""
    shown: Dict[str, str] = {}
    t0 = now()
    next_status = t0 + first_status_s
    try:
        while not all(j.done for j in jobs):
            t = now()
            for j in jobs:
                j.poll(env, t, say)
            if t >= next_status:
                for j in jobs:
                    ln = last_line(j.log) if not j.done else ""
                    if ln and shown.get(j.name) != ln:
                        shown[j.name] = ln
                        say(f"{j.name}: {progress(ln[:200])}")
                next_status = t + status_every_s
            sleep(tick_s)
    except KeyboardInterrupt:
        say(f"Stopping (waiting up to {stop_wait_s:.0f} s for each process to save its work)...")
        for j in jobs:
            j.stop(stop_wait_s)
        say("Stopped. Run the same command to continue; the cache and results are kept.")
        return
    say("Nothing left to run.")


def main(argv: Optional[List[str]] = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--no-backtest", action="store_true")
    ap.add_argument("--no-forward", action="store_true")
    ap.add_argument("--backtest-args", default=BACKTEST)
    ap.add_argument("--forward-args", default=FORWARD)
    ap.add_argument("--ntfy", default=os.environ.get("NTFY_TOPIC", ""),
                    help="also send status lines to https://ntfy.sh/<topic> (watch on your phone)")
    a = ap.parse_args(argv)
    missing = [k for k in ("APCA_API_KEY_ID", "APCA_API_SECRET_KEY") if not os.environ.get(k)]
    if missing:
        print(f"Missing {', '.join(missing)}: set them as Windows user variables, then open a new window.")
        return 1
    stamp = dt.datetime.now().strftime("%Y%m%d-%H%M")
    jobs = build_jobs(None if a.no_backtest else a.backtest_args, None if a.no_forward else a.forward_args, stamp)
    if not jobs:
        print("Nothing to run.")
        return 1
    env = {**os.environ, "PYTHONUNBUFFERED": "1", "PYTHONIOENCODING": "utf-8"}

    phone = Ntfy(a.ntfy) if a.ntfy else None
    pending: List[str] = []  # the lines of one multi-line message (the hypotheses summary)

    def say(msg: str) -> None:
        print(f"[{dt.datetime.now():%m-%d %H:%M}] {msg}", flush=True)
        if phone is None:
            return
        if msg.startswith("  "):  # continuation lines arrive one by one: send them together
            pending.append(msg.strip())
            return
        if pending:
            phone.send("\n".join(pending), title="Backtest result", tags="white_check_mark")
            pending.clear()
        bad = any(w in msg for w in ("stopped", "Stopping", "not restarting"))
        phone.send(msg, priority="high" if bad else "default", tags="warning" if bad else "")

    awake = keep_awake(True)
    say("Paper only. " + ("Windows will stay awake while this window is open. " if awake else "")
        + "Ctrl+C stops everything.")
    if phone is not None:
        print(f"Phone: open {phone.url} (or subscribe to '{a.ntfy}' in the ntfy app).")
    try:
        supervise(jobs, env, say)
    finally:
        keep_awake(False)
        if phone is not None and pending:
            phone.send("\n".join(pending), title="Backtest result", tags="white_check_mark")
    return 0


if __name__ == "__main__":
    sys.exit(main())
