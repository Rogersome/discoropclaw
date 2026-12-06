"""Append-only JSONL journal. One file per record kind, so the review can read each stream."""
from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, Iterator, List, Optional


def _default(o):
    if hasattr(o, "model_dump"):
        return o.model_dump(mode="json")
    if hasattr(o, "value"):
        return o.value
    if hasattr(o, "__dict__"):
        return o.__dict__
    raise TypeError(f"not serialisable: {type(o).__name__}")


@dataclass
class Journal:
    directory: Optional[Path] = None  # None keeps records in memory (tests)
    memory: Dict[str, List[dict]] = field(default_factory=dict)

    def write(self, kind: str, record: dict) -> None:
        line = json.dumps(record, default=_default, sort_keys=True)
        if self.directory is None:
            self.memory.setdefault(kind, []).append(json.loads(line))
            return
        self.directory.mkdir(parents=True, exist_ok=True)
        with open(self.directory / f"{kind}.jsonl", "a", encoding="utf-8") as f:
            f.write(line + "\n")

    def read(self, kind: str) -> Iterator[dict]:
        if self.directory is None:
            yield from self.memory.get(kind, [])
            return
        path = self.directory / f"{kind}.jsonl"
        if not path.exists():
            return
        with open(path, encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if line:
                    yield json.loads(line)
