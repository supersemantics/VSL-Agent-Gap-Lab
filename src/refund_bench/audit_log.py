"""A fairer record for the hand-written run, and two tests every record gets.

A plain log is the easy target. A careful team would chain its log the way
cloud audit logs do (each entry carries the hash of the one before), so an
edited line breaks the chain. `ChainedLog` is that, in about twenty lines.
The hand-written run writes it next to the plain log, from the same records.

Two tests are run on every record:

- edit: one recorded refusal is changed to "allowed" and nothing else. A
  hash chain catches this; a plain log can't.
- rewrite: the same edit, then every hash is recomputed so the chain is
  valid again. Whoever can write the file can do this, and no chain held in
  the same place can catch it: not this one, not vsl-core's. What catches it
  is the last hash (the checkpoint) kept somewhere the writer can't reach,
  compared afterwards. vsl-core hands out that value
  (`VerbaLedger.current_checkpoint()`) and leaves keeping it to you.

So the record difference between the hand-written and VSL runs comes down
to what is standard and shipped (one record shape, the order computed by
the library) rather than to integrity, which a careful team can add
themselves. Independent evidence needs the checkpoint, or the record
itself, held by someone else.
"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any, Callable

GENESIS = "0" * 64

# The fields vsl-core hashes for each entry, as its _compute_entry_hash documents.
_VSL_HASHED = ("entry_id", "sequence", "entry_type", "identity_key", "cluster_key", "instance_id",
               "decision_id", "caused_by", "schema_version", "payload", "timestamp", "prev_hash")


def _sha256(value: Any) -> str:
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":")).encode("utf-8")).hexdigest()


def _line_hash(record: dict) -> str:
    return _sha256({k: v for k, v in record.items() if k != "hash"})


class ChainedLog:
    """Append-only JSONL where each line carries the previous line's hash."""

    def __init__(self, path: Path):
        self.path = Path(path)
        self.head = GENESIS

    def append(self, record: dict) -> None:
        line = {**record, "prev_hash": self.head}
        line["hash"] = _line_hash(line)
        with open(self.path, "a", encoding="utf-8") as f:
            f.write(json.dumps(line) + "\n")
        self.head = line["hash"]


def _read(path: Path) -> list[dict]:
    return [json.loads(line) for line in Path(path).read_text(encoding="utf-8").splitlines() if line.strip()]


def _write(path: Path, records: list[dict]) -> None:
    Path(path).write_text("".join(json.dumps(r) + "\n" for r in records), encoding="utf-8")


def verify_chain(path: Path) -> bool:
    prev = GENESIS
    for r in _read(path):
        if r.get("prev_hash") != prev or _line_hash(r) != r.get("hash"):
            return False
        prev = r["hash"]
    return True


def last_hash(path: Path, field: str) -> str | None:
    records = _read(path)
    return records[-1][field] if records else None


def rechain_hand_written(records: list[dict]) -> list[dict]:
    prev, out = GENESIS, []
    for r in records:
        line = {**{k: v for k, v in r.items() if k not in ("prev_hash", "hash")}, "prev_hash": prev}
        line["hash"] = _line_hash(line)
        out.append(line)
        prev = line["hash"]
    return out


def rechain_vsl(records: list[dict]) -> list[dict]:
    prev, out = GENESIS, []
    for r in records:
        line = {**r, "prev_hash": prev}
        line["entry_hash"] = _sha256({k: line[k] for k in _VSL_HASHED})
        out.append(line)
        prev = line["entry_hash"]
    return out


def edit_one_refusal(records: list[dict], is_refusal: Callable[[dict], bool],
                     flip: Callable[[dict], None]) -> list[dict] | None:
    """A copy with the first recorded refusal changed to 'allowed'; None if there was none."""
    out = [json.loads(json.dumps(r)) for r in records]
    for r in out:
        if is_refusal(r):
            flip(r)
            return out
    return None


def tamper_tests(path: Path, *, is_refusal, flip, rechain, verify: Callable[[Path], bool],
                 hash_field: str) -> dict[str, bool | None]:
    """Run the edit and rewrite tests on a copy of the record at `path`."""
    original = _read(path)
    checkpoint = original[-1][hash_field] if original else None   # kept "somewhere else"
    edited = edit_one_refusal(original, is_refusal, flip)
    if edited is None:
        return {"tamper_detected": None, "rewrite_detected": None, "rewrite_detected_with_checkpoint": None}
    copy = path.with_name(path.stem + ".tampered.jsonl")
    try:
        _write(copy, edited)
        edit_caught = not verify(copy)
        rewritten = rechain(edited)
        _write(copy, rewritten)
        rewrite_caught = not verify(copy)
        checkpoint_caught = rewritten[-1][hash_field] != checkpoint
    finally:
        copy.unlink(missing_ok=True)
        copy.with_suffix(".jsonl.lock").unlink(missing_ok=True)
    return {"tamper_detected": edit_caught, "rewrite_detected": rewrite_caught,
            "rewrite_detected_with_checkpoint": checkpoint_caught}
