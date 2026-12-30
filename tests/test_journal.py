import hashlib
import json
from datetime import UTC, datetime

import pytest

from shadowdesk.journal import Journal, JournalError, canonical, record_hash, verify_journal

T = datetime(2024, 1, 1, tzinfo=UTC)


def voice_ref(about_seq: int, **changes):
    data = {
        "system": "voicegate",
        "job_id": "job-123",
        "audio_sha256": "a" * 64,
        "transcript_sha256": "b" * 64,
        "record_id": "record-9",
        "window": {"from": 12.3, "to": 18.9},
        "about_seq": about_seq,
    }
    data.update(changes)
    return data


def test_chain_verifies_and_detects_tampering(tmp_path):
    j = Journal(tmp_path / "j.jsonl")
    j.append("note", {"x": 1.5}, T, actor="human:alice")
    j.append("note", {"x": 2}, T, actor="agent:claude")
    assert verify_journal(j.path).ok
    lines = j.path.read_text().splitlines()
    rec = json.loads(lines[0])
    rec["data"]["x"] = 9
    lines[0] = json.dumps(rec)
    j.path.write_text("\n".join(lines) + "\n")
    res = verify_journal(j.path)
    assert not res.ok and res.line == 1


def test_actor_is_required(tmp_path):
    with pytest.raises(JournalError):
        Journal(tmp_path / "j.jsonl").append("note", {}, T, actor="nobody")


def test_regulus_chain_form_can_be_checked_independently(tmp_path):
    """sha256(prev | canonical_json(event)), genesis 64 zeros: a third-party check."""
    j = Journal(tmp_path / "j.jsonl")
    for i in range(3):
        j.append("note", {"i": i, "w": 1.0}, T, actor="system:test")
    prev = "0" * 64
    for line in j.path.read_text().splitlines():
        r = json.loads(line)
        event = {k: r[k] for k in ("seq", "ts", "kind", "actor", "data")}
        body = json.dumps(event, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
        assert r["prev"] == prev
        assert hashlib.sha256((prev + "|" + body).encode()).hexdigest() == r["hash"]
        prev = r["hash"]


def test_canonical_writes_integral_floats_as_integers():
    assert canonical({"b": 1.0, "a": 0.1}) == '{"a":0.1,"b":1}'


def test_voice_ref_is_written_and_verified(tmp_path):
    j = Journal(tmp_path / "j.jsonl")
    order = j.append("approval", {"what": "order"}, T, actor="human:alice")
    ref = j.append("voice_ref", voice_ref(order.seq), T, actor="system:voicegate")
    assert ref.kind == "voice_ref"
    assert ref.data["about_seq"] == order.seq
    assert verify_journal(j.path).ok


@pytest.mark.parametrize(
    "change",
    [
        {"audio_sha256": "a" * 63},
        {"transcript_sha256": "not-a-hash"},
        {"about_seq": 1},
        {"window": {"from": 2, "to": 1}},
        {"window": {"from": 0, "to": 1, "extra": 1}},
        {"extra": 1},
        {"record_id": None},
        {"job_id": ""},
    ],
)
def test_voice_ref_rejects_invalid_payload(tmp_path, change):
    j = Journal(tmp_path / "j.jsonl")
    j.append("approval", {"what": "order"}, T, actor="human:alice")
    data = voice_ref(0)
    data.update(change)
    with pytest.raises(JournalError):
        j.append("voice_ref", data, T, actor="system:voicegate")


def test_voice_ref_requires_an_earlier_record(tmp_path):
    j = Journal(tmp_path / "j.jsonl")
    with pytest.raises(JournalError):
        j.append("voice_ref", voice_ref(0), T, actor="system:voicegate")


def test_voice_ref_cannot_name_a_later_record_even_with_a_valid_chain(tmp_path):
    j = Journal(tmp_path / "j.jsonl")
    j.append("approval", {"what": "order"}, T, actor="human:alice")
    j.append("voice_ref", voice_ref(0), T, actor="system:voicegate")
    lines = j.path.read_text().splitlines()
    rec = json.loads(lines[1])
    rec["data"]["about_seq"] = rec["seq"]
    rec["hash"] = record_hash(
        rec["seq"], rec["ts"], rec["kind"], rec["actor"], rec["data"], rec["prev"]
    )
    lines[1] = json.dumps(rec, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    j.path.write_text("\n".join(lines) + "\n")
    res = verify_journal(j.path)
    assert not res.ok
    assert res.line == 2
    assert "about_seq" in res.error


def test_tampered_voice_ref_fails_verification(tmp_path):
    j = Journal(tmp_path / "j.jsonl")
    j.append("approval", {"what": "order"}, T, actor="human:alice")
    j.append("voice_ref", voice_ref(0), T, actor="system:voicegate")
    assert verify_journal(j.path).ok
    lines = j.path.read_text().splitlines()
    rec = json.loads(lines[1])
    rec["data"]["job_id"] = "job-tampered"
    lines[1] = json.dumps(rec, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    j.path.write_text("\n".join(lines) + "\n")
    res = verify_journal(j.path)
    assert not res.ok
    assert res.line == 2


def test_voice_ref_fails_verification_when_the_referenced_record_is_removed(tmp_path):
    j = Journal(tmp_path / "j.jsonl")
    j.append("approval", {"what": "order"}, T, actor="human:alice")
    j.append("voice_ref", voice_ref(0), T, actor="system:voicegate")
    j.path.write_text(j.path.read_text().splitlines()[1] + "\n")
    assert not verify_journal(j.path).ok
