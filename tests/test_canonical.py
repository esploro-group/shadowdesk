"""Pin shadowdesk's canonical JSON, the form every journal hash depends on.

shadowdesk does not use RFC 8785 (JCS); docs/architecture.md says why. These
tests fix today's bytes for the cases where the two forms differ, so a change
to the canonical form cannot slip in and silently break existing journals.
"""

import hashlib
import json
import shutil
from datetime import UTC, datetime
from pathlib import Path

import pytest

from shadowdesk.journal import GENESIS, Journal, JournalError, canonical, verify_journal

FIXTURE = Path(__file__).parent / "fixtures" / "journal-v0.1.0.jsonl"
# Head of the fixture journal, written by the v0.1.0 journal code.
FIXTURE_HEAD = "41c4cb410314dce650aa0479098ebbf23e9ec89cb8e8cc42b11345f216a87273"
T = datetime(2024, 1, 1, tzinfo=UTC)


def fixture_lines() -> list[str]:
    # Split on "\n" only, as verify_journal does: the strings hold a raw U+2028,
    # which str.splitlines() would treat as a line break.
    return FIXTURE.read_text(encoding="utf-8").rstrip("\n").split("\n")


@pytest.mark.parametrize(
    ("value", "written"),
    [
        (0.1, "0.1"),
        (0.1 + 0.2, "0.3"),  # rounded to 10 decimal places
        (123456.123456789012, "123456.123456789"),
        (5e-11, "1e-10"),  # below 10 places: rounds up to the last place
        (4e-11, "0"),  # rounds to zero, then written as an integer
        (2.0, "2"),
        (-0.0, "0"),
        (1e-07, "1e-07"),  # Python repr; JCS would write 1e-7
        (999999999999999.0, "999999999999999"),
        (1e15, "1000000000000000.0"),  # integral but not below 1e15: stays a float
        (1e16, "1e+16"),  # JCS would write 10000000000000000
        (2**60, "1152921504606846976"),  # exact; JCS needs values that fit a double
    ],
)
def test_numbers(value, written):
    assert canonical(value) == written


@pytest.mark.parametrize("value", [float("nan"), float("inf"), float("-inf")])
def test_nan_and_infinity_are_written_as_null(value):
    assert canonical({"x": value}) == '{"x":null}'


def test_keys_sort_by_code_point_not_utf16():
    # U+FF5E sorts before U+1F600 by code point. RFC 8785 and regulus sort by
    # UTF-16 code units, where U+1F600 (D83D DE00) comes first.
    obj = {"\U0001f600": 1, "\uff5e": 2, "z": 3, "A": 4, "\u00e9": 5}
    assert canonical(obj) == '{"A":4,"z":3,"é":5,"～":2,"😀":1}'
    utf16 = sorted(obj, key=lambda k: k.encode("utf-16-be"))
    assert [k for k in json.loads(canonical(obj))] != utf16


def test_nested_keys_sort_and_arrays_keep_their_order():
    assert canonical({"b": [{"d": 1, "c": 2}, 3], "a": {"y": 1, "x": 2}}) == (
        '{"a":{"x":2,"y":1},"b":[{"c":2,"d":1},3]}'
    )


def test_strings_are_utf8_with_short_and_lowercase_escapes():
    text = 'café\t"q"\\ \x1f \x7f \u2028 / \U0001f600'
    assert canonical(text) == '"café\\t\\"q\\"\\\\ \\u001f \x7f \u2028 / \U0001f600"'


def test_datetimes_are_iso_strings():
    assert canonical({"at": T}) == '{"at":"2024-01-01T00:00:00Z"}'


def test_a_lone_surrogate_is_refused_and_nothing_is_written(tmp_path):
    j = Journal(tmp_path / "j.jsonl")
    j.append("note", {"ok": True}, T)
    before = j.path.read_bytes()
    with pytest.raises(UnicodeEncodeError):
        j.append("note", {"text": "\ud800"}, T)
    assert j.path.read_bytes() == before
    assert verify_journal(j.path).ok


def test_nan_is_journalled_as_null_and_verifies(tmp_path):
    j = Journal(tmp_path / "j.jsonl")
    rec = j.append("note", {"pnl": float("nan"), "w": 1.0}, T)
    assert rec.data == {"pnl": None, "w": 1}
    assert '"data":{"pnl":null,"w":1}' in j.path.read_text()
    assert verify_journal(j.path).ok


def test_a_journal_written_by_v0_1_0_still_verifies(tmp_path):
    path = tmp_path / "journal.jsonl"
    shutil.copy(FIXTURE, path)
    res = verify_journal(path)
    assert res.ok, res.error
    assert res.records == 5
    assert res.head == FIXTURE_HEAD
    # Appending continues the old chain in the same form.
    Journal(path).append("note", {"after": 0.25}, T)
    assert verify_journal(path).ok


def test_the_v0_1_0_journal_lines_are_todays_canonical_bytes():
    for line in fixture_lines():
        assert canonical(json.loads(line)) == line


def test_the_v0_1_0_journal_checks_with_plain_json_dumps():
    """The regulog and carveout writer, no shadowdesk code: the regulus and
    bondfoundry chain construction, sha256(prev + "|" + canonical(event))."""
    prev = GENESIS
    for line in fixture_lines():
        r = json.loads(line)
        event = {k: r[k] for k in ("seq", "ts", "kind", "actor", "data")}
        body = json.dumps(event, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
        assert r["prev"] == prev
        assert hashlib.sha256((prev + "|" + body).encode("utf-8")).hexdigest() == r["hash"]
        prev = r["hash"]
    assert prev == FIXTURE_HEAD


def test_editing_the_v0_1_0_journal_is_detected(tmp_path):
    path = tmp_path / "journal.jsonl"
    text = FIXTURE.read_text(encoding="utf-8")
    path.write_text(text.replace('"tilde"', '"tildes"'), encoding="utf-8")
    res = verify_journal(path)
    assert not res.ok and res.line == 3
    with pytest.raises(JournalError):
        Journal(path)
