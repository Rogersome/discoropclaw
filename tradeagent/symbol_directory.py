"""Nasdaq Trader's symbol directory: which US-listed symbols are ETFs, and their security names.

Databento's US equity definitions carry no CFI codes, so this is how the scanner tells ETFs from
stocks when Databento is the source. Two public pipe-delimited files, updated each business day:
  nasdaqlisted.txt  Symbol|Security Name|Market Category|Test Issue|Financial Status|Round Lot Size|ETF|NextShares
  otherlisted.txt   ACT Symbol|Security Name|Exchange|CQS Symbol|ETF|Round Lot Size|Test Issue|NASDAQ Symbol
Each ends with a "File Creation Time" line. Columns are found by header name.

Limitation: the files list today's symbols. A symbol that has since delisted is not in them, so a
backtest cannot type it this way (reported in the run notes).
"""
from __future__ import annotations

import re
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Dict, List, Optional, Tuple

URLS = ("https://www.nasdaqtrader.com/dynamic/SymDir/nasdaqlisted.txt",
        "https://www.nasdaqtrader.com/dynamic/SymDir/otherlisted.txt")
# otherlisted.txt exchange codes
EXCHANGES = {"A": "XASE", "N": "XNYS", "P": "ARCX", "Z": "BATS", "V": "IEXG"}
SYMBOL_COLUMNS = ("Symbol", "ACT Symbol", "CQS Symbol", "NASDAQ Symbol")


@dataclass(frozen=True)
class Listing:
    symbol: str
    name: str
    etf: bool
    test_issue: bool
    exchange: str


def norm(symbol: str) -> str:
    """One spelling for share-class separators: BRK.B, BRK/B, BRK-B and BRK B are the same."""
    return re.sub(r"[ ./\-=]", ".", symbol.strip().upper())


def parse_directory(text: str) -> Dict[str, Listing]:
    lines = [x for x in text.splitlines() if x.strip()]
    if not lines:
        raise ValueError("empty file")
    header = [h.strip() for h in lines[0].split("|")]
    col = {h: i for i, h in enumerate(header)}
    syms = [c for c in SYMBOL_COLUMNS if c in col]
    if not syms or "Security Name" not in col or "ETF" not in col:
        raise ValueError(f"unexpected header: {lines[0][:120]}")
    nasdaq = "Market Category" in col
    out: Dict[str, Listing] = {}
    for line in lines[1:]:
        if line.startswith("File Creation Time"):
            continue
        f = line.split("|")
        if len(f) < len(header):
            continue
        get = lambda c: f[col[c]].strip() if c in col else ""  # noqa: E731
        exch = "XNAS" if nasdaq else EXCHANGES.get(get("Exchange"), get("Exchange"))
        listing = Listing(get(syms[0]), get("Security Name"), get("ETF") == "Y", get("Test Issue") == "Y", exch)
        for c in syms:
            s = get(c)
            if s:
                out.setdefault(s, listing)
                out.setdefault(norm(s), listing)
    return out


def lookup(directory: Dict[str, Listing], symbol: str) -> Optional[Listing]:
    return directory.get(symbol) or directory.get(norm(symbol))


def _http_get(url: str) -> str:
    import requests

    r = requests.get(url, timeout=30, headers={"User-Agent": "Mozilla/5.0 (compatible; tradeagent)"})
    r.raise_for_status()
    return r.text


def load_directory(cache_dir: str | Path, get: Optional[Callable[[str], str]] = None,
                   max_age_days: float = 3) -> Tuple[Dict[str, Listing], List[str]]:
    """Both files, downloaded when the cached copy is older than max_age_days. Returns the merged
    directory and notes (a failed download falls back to the cached copy if there is one)."""
    cache = Path(cache_dir)
    out: Dict[str, Listing] = {}
    notes: List[str] = []
    for url in URLS:
        name = url.rsplit("/", 1)[1]
        path = cache / name
        text = None
        if not (path.exists() and time.time() - path.stat().st_mtime < max_age_days * 86400):
            try:
                text = (get or _http_get)(url)
                parse_directory(text)  # check before replacing a good copy
                cache.mkdir(parents=True, exist_ok=True)
                path.write_text(text, encoding="utf-8")
            except Exception as e:
                text = None
                stale = f"; using the copy saved {time.strftime('%Y-%m-%d', time.localtime(path.stat().st_mtime))}" \
                    if path.exists() else ""
                notes.append(f"could not download {name} ({type(e).__name__}: {e}){stale}")
        if text is None and path.exists():
            text = path.read_text(encoding="utf-8")
        if text:
            try:
                for k, v in parse_directory(text).items():
                    out.setdefault(k, v)
            except ValueError as e:
                notes.append(f"{name} unreadable ({e})")
    return out, notes
