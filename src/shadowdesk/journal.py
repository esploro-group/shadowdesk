"""Append-only, hash-chained journal (JSON Lines).

Every line is one record::

    {"seq": 0, "ts": "...", "kind": "session", "actor": "human:alice",
     "data": {...}, "prev": "000...0", "hash": "<sha256>"}

``actor`` says who or what acted: a person id from ``desk/team.yaml``
(``human:<id>``), an agent (``agent:<name>``) or the desk itself
(``system:shadowdesk``).

``hash`` is ``sha256(prev + "|" + canonical_json(event))`` where ``event`` is
``{seq, ts, kind, actor, data}`` and ``prev`` is the previous record's hash
(64 zeros for the first record). This is the chain form regulus and
bondfoundry use, so a verifier written to that construction can check a
shadowdesk journal too.
Changing, removing or reordering any line breaks the chain, and
:func:`verify_journal` reports the first line where it breaks.

The canonical JSON is ``json.dumps(sort_keys=True, separators=(",", ":"),
ensure_ascii=False)``, the writer regulog and carveout use, over normalised
values: floats rounded to 10 decimal places, integral floats below 1e15
written as integers, NaN and infinity written as null. Keys sort by code
point. It is not RFC 8785 (JCS); docs/architecture.md says where the two
differ and why the form is kept.

The journal never rewrites a line. Payloads are passed through
:func:`shadowdesk.secrets.redact` before they are written, so secret-named
fields and registered secret values never reach the file.
"""

from __future__ import annotations

import hashlib
import json
import math
import os
import re
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any

from shadowdesk.models import iso
from shadowdesk.secrets import redact

GENESIS = "0" * 64
SYSTEM_ACTOR = "system:shadowdesk"

#: Record kinds the desk writes. Anything else is rejected, so a typo cannot
#: create a record that reports and verification silently ignore.
KINDS = frozenset(
    {
        "session",  # a sim or shadow session starts or ends
        "snapshot",  # reference to the market data an agent saw
        "proposal",  # what an agent proposed
        "decision",  # the gate's answer for one order
        "fill",  # a simulated (sim) or hypothetical (shadow) fill
        "proof",  # reference to the proof record for one proposal
        "order",  # an order-state change (order manager)
        "reconcile",  # positions and orders checked against a venue
        "approval",  # a person reviewed or approved something (with SoD result)
        "knowledge",  # a knowledge item was written or changed
        "mark",  # a shadow book marked to a later real price
        "kill_switch",  # the drawdown kill switch tripped
        "kill_switch_reset",  # a person reset it
        "note",  # free-form operator note
        "option_fill",  # fills of the legs of an options structure
        "option_event",  # expiry, exercise, assignment, early assignment
        "compliance",  # an advisory rule check (carveout), never a gate decision
        "voice_ref",  # a reference to a recording held by another system
    }
)

FLOAT_DIGITS = 10

_VOICE_REF_REQUIRED = frozenset(
    {"system", "job_id", "audio_sha256", "transcript_sha256", "window", "about_seq"}
)
_VOICE_REF_KEYS = _VOICE_REF_REQUIRED | {"record_id"}
_HEX64 = re.compile(r"[0-9a-fA-F]{64}\Z")


def _normalise(obj: Any) -> Any:
    if isinstance(obj, float):
        if math.isnan(obj) or math.isinf(obj):
            return None
        r = round(obj, FLOAT_DIGITS)
        if r == int(r) and abs(r) < 1e15:
            return int(r)
        return r
    if isinstance(obj, dict):
        return {str(k): _normalise(v) for k, v in obj.items()}
    if isinstance(obj, list | tuple):
        return [_normalise(v) for v in obj]
    if isinstance(obj, datetime):
        return iso(obj)
    return obj


def canonical(obj: Any) -> str:
    """Deterministic JSON: sorted keys, no spaces, floats rounded."""
    return json.dumps(_normalise(obj), sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def record_hash(seq: int, ts: str, kind: str, actor: str, data: Any, prev: str) -> str:
    """``sha256(prev + "|" + canonical_json(event))``: the regulus and bondfoundry
    chain construction, so a journal can be checked without shadowdesk's code.
    ``event`` is the record without ``prev`` and ``hash``."""
    event = {"seq": seq, "ts": ts, "kind": kind, "actor": actor, "data": data}
    return sha256_text(prev + "|" + canonical(event))


@dataclass(frozen=True)
class JournalRecord:
    seq: int
    ts: str
    kind: str
    actor: str
    data: dict[str, Any]
    prev: str
    hash: str

    def to_json(self) -> str:
        return canonical(
            {
                "seq": self.seq,
                "ts": self.ts,
                "kind": self.kind,
                "actor": self.actor,
                "data": self.data,
                "prev": self.prev,
                "hash": self.hash,
            }
        )


class JournalError(RuntimeError):
    pass


def _is_voice_ref_id(value: Any) -> bool:
    return (isinstance(value, str) and bool(value)) or (
        isinstance(value, int) and not isinstance(value, bool)
    )


def _is_finite_number(value: Any) -> bool:
    return isinstance(value, int | float) and not isinstance(value, bool) and math.isfinite(value)


def _validate_voice_ref(data: Any, seq: int) -> None:
    """Validate a voice_ref payload before it reaches the hash chain."""
    if not isinstance(data, dict):
        raise JournalError("voice_ref data must be a JSON object")
    missing = _VOICE_REF_REQUIRED.difference(data)
    if missing:
        raise JournalError(f"voice_ref is missing {', '.join(sorted(missing))}")
    unknown = set(data).difference(_VOICE_REF_KEYS)
    if unknown:
        raise JournalError(f"voice_ref has unknown fields: {', '.join(sorted(unknown))}")
    if not isinstance(data["system"], str) or not data["system"]:
        raise JournalError("voice_ref system must be a non-empty string")
    if not _is_voice_ref_id(data["job_id"]):
        raise JournalError("voice_ref job_id must be a non-empty string or an integer")
    if "record_id" in data and not _is_voice_ref_id(data["record_id"]):
        raise JournalError("voice_ref record_id must be a non-empty string or an integer")
    for field in ("audio_sha256", "transcript_sha256"):
        value = data[field]
        if not isinstance(value, str) or not _HEX64.fullmatch(value):
            raise JournalError(f"voice_ref {field} must be 64 hex characters")
    window = data["window"]
    if not isinstance(window, dict) or set(window) != {"from", "to"}:
        raise JournalError("voice_ref window must contain exactly from and to")
    start, end = window["from"], window["to"]
    if not _is_finite_number(start) or not _is_finite_number(end):
        raise JournalError("voice_ref window bounds must be finite numbers")
    if start > end:
        raise JournalError("voice_ref window from must not be after to")
    about = data["about_seq"]
    if isinstance(about, bool) or not isinstance(about, int) or about < 0 or about >= seq:
        raise JournalError("voice_ref about_seq must refer to an earlier record")


class Journal:
    """Append records to a JSONL file, chaining each to the one before."""

    def __init__(self, path: str | Path, *, fsync: bool = False) -> None:
        self.path = Path(path)
        self.fsync = fsync
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._seq, self._prev = self._tail()

    def _tail(self) -> tuple[int, str]:
        if not self.path.exists() or self.path.stat().st_size == 0:
            return 0, GENESIS
        result = verify_journal(self.path)
        if not result.ok:
            raise JournalError(
                f"refusing to append to a broken journal ({self.path}): {result.error}"
            )
        return result.records, result.head

    @property
    def head(self) -> str:
        return self._prev

    @property
    def next_seq(self) -> int:
        return self._seq

    def append(
        self, kind: str, data: dict[str, Any], ts: datetime | str, *, actor: str = SYSTEM_ACTOR
    ) -> JournalRecord:
        if kind not in KINDS:
            raise JournalError(f"unknown journal record kind {kind!r}")
        if ":" not in actor:
            raise JournalError(
                f"actor {actor!r} must look like human:<id>, agent:<name> or system:<name>"
            )
        ts_s = ts if isinstance(ts, str) else iso(ts)
        clean = _normalise(redact(data))
        if kind == "voice_ref":
            _validate_voice_ref(clean, self._seq)
        h = record_hash(self._seq, ts_s, kind, actor, clean, self._prev)
        rec = JournalRecord(self._seq, ts_s, kind, actor, clean, self._prev, h)
        with self.path.open("a", encoding="utf-8") as f:
            f.write(rec.to_json() + "\n")
            if self.fsync:
                f.flush()
                os.fsync(f.fileno())
        self._seq += 1
        self._prev = h
        return rec


def read_journal(path: str | Path) -> Iterator[JournalRecord]:
    p = Path(path)
    if not p.exists():
        return
    with p.open(encoding="utf-8") as f:
        for line in f:
            if not line.strip():
                continue
            d = json.loads(line)
            yield JournalRecord(
                d["seq"], d["ts"], d["kind"], d.get("actor", ""), d["data"], d["prev"], d["hash"]
            )


@dataclass(frozen=True)
class VerifyResult:
    ok: bool
    records: int
    head: str
    error: str | None = None
    line: int | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "records": self.records,
            "head": self.head,
            "error": self.error,
            "line": self.line,
        }


def verify_journal(path: str | Path) -> VerifyResult:
    """Check every line's hash and link. Stops at the first problem."""
    p = Path(path)
    if not p.exists():
        return VerifyResult(False, 0, GENESIS, f"{p} does not exist")
    prev = GENESIS
    count = 0
    with p.open(encoding="utf-8") as f:
        for lineno, line in enumerate(f, start=1):
            if not line.strip():
                return VerifyResult(False, count, prev, "blank line in journal", lineno)
            try:
                d = json.loads(line)
                seq, ts, kind, actor, data, rprev, rhash = (
                    d["seq"],
                    d["ts"],
                    d["kind"],
                    d["actor"],
                    d["data"],
                    d["prev"],
                    d["hash"],
                )
            except (ValueError, KeyError) as exc:
                return VerifyResult(False, count, prev, f"unreadable record: {exc}", lineno)
            if seq != count:
                return VerifyResult(False, count, prev, f"seq {seq}, expected {count}", lineno)
            if rprev != prev:
                return VerifyResult(
                    False, count, prev, "prev does not match the line before", lineno
                )
            if kind not in KINDS:
                return VerifyResult(False, count, prev, f"unknown kind {kind!r}", lineno)
            if record_hash(seq, ts, kind, actor, data, rprev) != rhash:
                return VerifyResult(False, count, prev, "hash does not match the content", lineno)
            if kind == "voice_ref":
                try:
                    _validate_voice_ref(data, seq)
                except JournalError as exc:
                    return VerifyResult(False, count, prev, str(exc), lineno)
            prev = rhash
            count += 1
    return VerifyResult(True, count, prev)
