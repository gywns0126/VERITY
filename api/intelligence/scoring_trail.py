"""JSONL I/O shared by the prediction, observation and regime scorers."""

import json
import os
import tempfile
from typing import Any, Dict, List


def read_trail(path: str) -> List[Dict[str, Any]]:
    if not os.path.exists(path):
        return []
    out: List[Dict[str, Any]] = []
    with open(path, encoding="utf-8") as f:
        for number, line in enumerate(f, 1):
            line = line.strip()
            if not line:
                continue
            try:
                entry = json.loads(line)
            except json.JSONDecodeError as exc:
                raise ValueError(f"{os.path.basename(path)}:{number}: invalid JSON") from exc
            if not isinstance(entry, dict):
                raise ValueError(f"{os.path.basename(path)}:{number}: expected a JSON object")
            out.append(entry)
    return out


def rewrite_trail(path: str, entries: List[Dict[str, Any]]) -> None:
    """원자적 rewrite (scored 플래그 갱신 반영). temp → replace."""
    os.makedirs(os.path.dirname(path), exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=os.path.dirname(path), suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            for e in entries:
                f.write(json.dumps(e, ensure_ascii=False) + "\n")
        os.replace(tmp, path)
    except Exception:
        if os.path.exists(tmp):
            os.unlink(tmp)
        raise
