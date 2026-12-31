# Architecture

```mermaid
flowchart TB
    subgraph inputs["Inputs"]
      CFG["desk/config.yaml<br/>strategies, data, costs"]
      MAN["desk/mandate.yaml<br/>risk and options limits"]
      TEAM["desk/team.yaml<br/>people and roles"]
      KB["desk/knowledge/<br/>cards, notes, pins"]
    end
    subgraph core["shadowdesk"]
      FEED["Market data adapter<br/>read-only"]
      AG["Agent or strategy"]
      GATE["Desk gate<br/>risk engine, options gate,<br/>event risk, advisory checks"]
      OMS["Order manager<br/>state machine"]
      EXE["Execution<br/>sim, paper"]
    end
    J[("Journal<br/>hash-chained JSONL")]
    REP["Reports<br/>Markdown, JSON"]
    CFG --> FEED --> AG --> GATE
    MAN --> GATE
    KB --> GATE
    TEAM --> GATE
    GATE --> OMS --> EXE
    GATE --> J
    OMS --> J
    EXE --> J
    J --> REP
```

## Parts

| Module | Job |
|---|---|
| `config.py` | Loads the desk config, the mandate file and the selected strategy; records the mandate's SHA-256 |
| `data/` | Read-only market data adapters. Registering one with an order method raises `ReadOnlyViolation` |
| `venues.py`, `venue_types.py` | The venue protocol, capability flags and the `shadowdesk.venues` entry point group |
| `agents.py` | The built-in strategies (momentum) and the agent interface |
| `risk.py` | The risk engine: fixed checks, one reason code each |
| `options/` | Contracts, pricing, synthetic chains, templates, the options gate and the options simulator |
| `gate.py` | The desk gate: risk, options, event risk, sign-off, carveout advice, citations |
| `oms.py` | Order state machine, idempotent client order ids, reconciliation |
| `execution/` | Paper execution: Alpaca paper, IB paper, ccxt testnets. The only code allowed to call order methods |
| `journal.py`, `verify.py` | The hash-chained journal and its checker |
| `knowledge.py` | The knowledge base and its search index |
| `team.py` | Roles, segregation of duties and approvals |
| `terms.py`, `keycheck.py` | Venue terms acknowledgements, residency checks and API key scope checks |
| `mcp_server.py` | The MCP server |
| `report.py` | Markdown and JSON reports |

## The journal

Each run writes `runs/<desk>-<strategy>-<mode>/journal.jsonl`. Every line is one
record:

```json
{"seq": 12, "ts": "2026-12-01T00:00:00Z", "kind": "decision", "actor": "system:shadowdesk",
 "data": {...}, "prev": "<64 hex>", "hash": "<64 hex>"}
```

`hash = sha256(prev + "|" + canonical_json({seq, ts, kind, actor, data}))`.
The first record's `prev` is 64 zeros. This is the chain construction regulus
and bondfoundry use, so a verifier written to their form can check a shadowdesk
journal (see [Canonical JSON and RFC 8785](#canonical-json-and-rfc-8785)).

Canonical JSON (`journal.canonical`): values are normalised first, then written
with Python's `json.dumps(obj, sort_keys=True, separators=(",", ":"),
ensure_ascii=False)`. In detail:

- Floats are rounded to 10 decimal places (`round(x, 10)`, so `5e-11` becomes
  `1e-10`). A rounded float with an integral value below 1e15 in magnitude is
  written as an integer (`1.0` becomes `1`, `-0.0` becomes `0`). Other floats
  use Python's `repr`: `0.1`, `1e-07`, `1e+16`, `1000000000000000.0`.
- NaN and infinity are written as `null`.
- Integers are written exactly, at any size.
- Object keys are sorted by Unicode code point, at every depth. Arrays keep
  their order.
- Strings are UTF-8, not ASCII-escaped. Only `"`, `\` and characters below
  U+0020 are escaped (`\n`, `\t` and so on, otherwise `\u001f` with lowercase
  hex). A lone surrogate cannot be encoded, so a record holding one is refused
  and nothing is written. U+2028 and U+2029 are written raw, so split a
  journal on `\n` only (Python's `str.splitlines()` also splits on them).
- Datetimes are written as ISO-8601 strings.

`tests/test_canonical.py` pins each of these, together with a journal written
by v0.1.0 that must keep verifying.

### Canonical JSON and RFC 8785

shadowdesk does **not** use RFC 8785 (JSON Canonicalization Scheme, JCS), and
v0.1 recommends against switching (issue #51). The reasons follow.

**Where JCS differs from today's form.** For the values shadowdesk writes:

| | shadowdesk today | RFC 8785 |
|---|---|---|
| Floats | rounded to 10 decimal places, then Python `repr`: `1e-07`, `1e+16`, `1000000000000000.0` | ECMAScript shortest round-trip, no rounding: `1e-7`, `10000000000000000`, `1000000000000000` |
| Integers above 2^53 | exact | must fit an IEEE double, so precision is lost |
| Key order | Unicode code point: `"～"` (U+FF5E) before `"😀"` (U+1F600) | UTF-16 code units: `"😀"` (`D83D DE00`) before `"～"` (`FF5E`) |
| NaN, infinity | written as `null` | not allowed: the input is rejected |
| Strings | the same: UTF-8, short escapes, lowercase `\u00xx` | |

So a switch would change the hash of any record holding a non-BMP key, a float
outside the plain decimal range or a large integer, and would drop the 10-place
rounding that keeps float noise out of the hashes.

**What the other chains use.** None of them uses JCS today (checked against
their `main` branches on 2026-12-31):

- **regulus** hashes `sha256(previousEventHash + "|" + canonical)` with a
  64-zero genesis. Its canonical form is written down in
  `documentation/docs/reference/audit-chain.md` and produced by
  `CanonicalAuditJson` (Jackson): event fields in record order, map keys sorted
  by UTF-16 code units, doubles as Java writes them (`100.0`, `1.0E-7`),
  uppercase `\u001F`, and non-BMP characters as escaped pairs. That page lists
  four differences from RFC 8785 and says the form is not versioned; regulus
  #261 closed by documenting today's bytes and leaving any move to JCS to a
  separate versioning decision. `tools/verify.py` and `regulus audit verify`
  check regulus's own event schema, so they cannot read a shadowdesk journal
  directly in any canonical form.
- **bondfoundry** hashes `sha256(prev_hash + "|" + canonical_row_json(row))`
  with a 64-zero genesis per tenant (`bondfoundry/audit/chain.py`). Its
  canonical form is `json.dumps(data, sort_keys=True, separators=(",", ":"),
  default=str)` over a fixed list of columns, with Decimals as strings. This is
  shadowdesk's form except that non-ASCII is escaped (`ensure_ascii` is left
  at its default). `desk/governance.verify_audit_chain` is likewise tied to
  bondfoundry's columns.
- **regulog** and **carveout** use `json.dumps(obj, sort_keys=True,
  separators=(",", ":"), ensure_ascii=False)` for `record_sha256` and
  `decision_id` (`regulog_core/provenance.py`, `carveout/provenance.py`). That
  is exactly shadowdesk's writer; shadowdesk only adds the float and NaN
  normalisation in front of it. regulus already reproduces these bytes in Java
  (`ProofRecordCanonicalJson` in its GRC importer) to re-check regulog records.

What the chains share, and what "a regulus or bondfoundry verifier can check a
shadowdesk journal" means, is the construction: `sha256(prev + "|" +
canonical)`, a 64-zero genesis, and a canonical form that a few lines of any
language can rebuild. `test_regulus_chain_form_can_be_checked_independently`
is that verifier: plain `json.dumps` over each stored event, no shadowdesk
code. Because stored values are already normalised, that check needs no
rounding step. Switching shadowdesk to JCS would move it away from regulog and
carveout, whose records it hashes and cites, without bringing it closer to
regulus or bondfoundry, which do not use JCS either.

**Every other hash over `canonical`.** These would all change with the
canonical form, and none carries a form marker:

- `DeskConfig.digest` and `risk_digest` (`config.py`), recorded in session
  records and proof records, and the gate's run key derived from the config
  digest;
- approval fingerprints (`team.request_fingerprint`), which bind a person's
  approval to the exact request;
- market-data snapshot files and their sha256 (`shadow.py`), cited from
  `snapshot` records;
- carveout `record_sha256` (`integrations/carveout.py`), regulog proof ids and
  `proof_sha256` (`integrations/regulog.py`);
- report output, which goes through `canonical` for stable numbers but is not
  hashed (`report.py`).

Knowledge citations are not affected: they hash the item file's bytes
(`knowledge.file_sha256`).

**If JCS is wanted later.** Do it only when regulus or bondfoundry adopt it,
and then as a versioned form, never in place:

1. Write the form in the first record of a new journal, for example
   `"canonical": "jcs"` in the `session` record's data. No marker means
   today's form, so every existing journal keeps verifying unchanged.
2. `verify_journal` reads the marker from record 0 and uses that form for the
   whole file; a marker anywhere else is an error.
3. Add JCS test vectors (the RFC 8785 appendix, plus the edge cases in
   `tests/test_canonical.py`) and a test that checks a JCS chain with the same
   `prev + "|" + canonical` algorithm.
4. Give each of the other digests above its own prefix (`jcs-sha256:`) rather
   than changing what an unprefixed sha256 means.

**Known limit of today's form.** `verify_journal` hashes the parsed record, not
the stored line, so a line rewritten in a different JSON spelling with the
same values (for example `NaN` in place of `null`, or extra spaces) still
verifies. Every value that counts is covered by the hash; only the spelling of
the line is not.

Record kinds include `session`, `snapshot`, `proposal`, `decision`, `order`,
`fill`, `mark`, `option_fill`, `option_event`, `reconcile`, `kill_switch`,
`kill_switch_reset`, `compliance`, `voice_ref`, `approval`, `knowledge`, `proof` and
`note`. Every record has an `actor`: `system:shadowdesk`, `agent:<name>`,
`human:<name>` or `system:<integration>`.

A `voice_ref` record points to a recording held by another system, currently
voicegate. It carries the system and identifiers, the recording window and
SHA-256 digests of the audio and transcript; the audio and transcript text stay
in voicegate and are never copied into the journal:

```json
{"system": "voicegate", "job_id": "job-123",
 "audio_sha256": "<64 hex>", "transcript_sha256": "<64 hex>",
 "window": {"from": 12.3, "to": 18.9}, "about_seq": 12}
```

`record_id` is optional. `about_seq` must name an earlier journal record. The
writer rejects a malformed payload, and `verify` checks that every `voice_ref`
still points to an earlier record.

`shadowdesk verify RUN` recomputes every hash, checks the sequence, and reports
any knowledge item a decision cites whose content has changed since. Secrets are
redacted before anything is written; a test proves it.

## Determinism

sim takes no wall-clock time and no randomness: synthetic data uses fixed
seeds, and the clock is the bar time. Two runs of the same config give the
same journal head.

**Not investment advice. Trading can lose money. shadowdesk is software you run yourself; it is not a fund, adviser or broker. You are responsible for your venue's terms and the rules where you live.**
