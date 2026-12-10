Historical/internal — not current product documentation. Kept for design
provenance only; see "What actually got built" below for the real,
tested outcome. Do not cite this PRD's "Proposed mechanism" section as
current behavior — it was revised after implementation found a real bug.

# PRD: Atom Interference Check at Registry Ingestion

Status: BUILT AND TESTED (2026-12-10). `borg/core/atom_interference.py`,
wired into `borg/core/atom_registry.py::ingest_atom_envelope`, tested in
`tests/security/test_atom_interference.py` (9 tests, all passing), full
suite re-run clean (2665 passed before this feature; same count + 9 after,
0 regressions once the fix below was applied).

## What actually got built (read this first, then the original scope below)

The original plan (section "Proposed mechanism" below) called for blocking
BOTH "redundant" (near-duplicate) and "conflicting" atoms at ingestion.
Building it exposed a real bug in that plan: blocking near-duplicates broke
`tests/security/test_key_management.py::
test_sync_skips_atoms_from_revoked_submitter_key`, which depends on two
independently-signed, identically-worded atoms from two different tenants
both successfully ingesting (the test is specifically about filtering one
out later, by revoked signing key — not by content).

That failure was the system correctly telling me the original plan was
wrong: two independent tenants discovering and submitting the *same* true
fix is the strongest corroboration signal the registry has, not spam. A
blunt "block near-duplicates" rule would have thrown that away.

**Shipped behavior, v1:**
- `classify_interference()` still computes and returns both outcomes
  (`redundant`, `conflicting`, `clear`, `unavailable`) — the classification
  logic from the original plan is intact and tested.
- Only `atom_registry.ingest_atom_envelope` acts differently from the
  original plan: it quarantines on `conflicting` only. `redundant` atoms
  ingest normally, same as `clear`.
- Merging redundant atoms into one strengthened record (instead of either
  blocking the second or letting two near-identical atoms sit side by side)
  is real future work, deliberately not attempted here — it needs its own
  merge/re-sign design, which is a bigger and riskier change than this PRD
  scoped.

## Where this came from

Reading Buehler's MIT paper ("By Their Own Making") on orthogonal per-agent
LoRA adapters sharing one base model. That mechanism is weight-level and does
not apply to Borg (Borg has no model training — confirmed by grep: zero
`torch`/`transformers`/`peft` imports, and "no fine-tuned ML model in the
wheel" is an explicit non-goal in `docs/20260408-0623_classifier_prd/
ARCHITECTURE_SPEC.md:49`). The one transferable *pattern*, translated to
text: before a private learning merges into a shared pool, check it doesn't
collide with what's already there.

## Problem (verified against current code)

- `learning_atoms.py` already reserves `embedding_ref` as a schema field
  (`ALLOWED_TOP_FIELDS`, validated as a non-empty string ≤256 chars, no
  whitespace) but **nothing in the codebase computes it or reads it**
  (grep confirms zero non-validation references). It remains unused by
  this feature too — v1 compares atom text directly via `embed_text()`
  rather than persisting/reading a stored `embedding_ref`, to avoid adding
  a schema-write path before the merge-as-corroboration design above
  exists to make use of it.
- `collective_learning.py`'s promotion path (`dedupe/generalize -> registry
  quorum -> unified scored retrieval`) dedupes by a **deterministic text key**
  for a "problem family" (`normalize_problem_signature`, line ~344) and gates
  promotion on **how many distinct trusted tenants found it helpful**
  (quorum, line ~1266). Neither step checks whether two atoms in the same
  family *contradict* each other.
- `embeddings.py` already loads a frozen `SentenceTransformer
  ('all-MiniLM-L6-v2')` for retrieval — the only model Borg uses anywhere.
  No new dependency was needed; this feature reuses `embed_text()` directly.

Net effect before this change: two agents could independently learn
opposite "fixes" for the same problem family, and both could reach
`global` scope as long as each separately cleared tenant quorum. Nothing
flagged the conflict.

## Mechanism (as shipped)

`borg/core/atom_interference.py::classify_interference(candidate, peers)`:
1. Embeds the candidate atom's `task` + `learning` text fields.
2. Compares only against atoms already bucketed into the same problem-family
   cluster by `normalize_problem_signature` (never a global similarity scan).
3. Returns one of:
   - `redundant` (similarity ≥ 0.92): classified, but NOT acted on by the
     registry gate (see "What actually got built" above).
   - `conflicting` (0.55 ≤ similarity < 0.92): the registry gate quarantines
     the new candidate via the existing `_quarantine()` path, with a reason
     string naming the matched atom id and similarity. The atom already in
     `atoms/` is untouched — this only gates the later arrival.
   - `clear` (similarity < 0.55, or no peers): proceeds exactly as before.
   - `unavailable` (embedder failed to load, e.g. `sentence-transformers`
     not installed): fails open, treated as `clear`. Ingestion is never
     blocked by a missing optional dependency.

Called from `atom_registry.ingest_atom_envelope`, right after the
local-scope rejection and before `classify_atom_policy`, so it runs after
the existing privacy/prompt-injection scans and before anything is written
to `atoms/`.

## Explicit non-goals for v1

- No cross-tenant raw-text comparison bypassing privacy/prompt-injection
  scans — the check runs *after* those scans, never before.
- No automatic resolution of a detected conflict. A human decides later;
  this only makes the conflict visible via quarantine instead of silent.
- No change to existing dedupe-by-text-key logic — this sits alongside it.
- No redundant-atom merging (see "What actually got built").
- `embedding_ref` remains unused/unwritten by this feature (see Problem
  section above) — it's a narrower, honest scope than originally proposed.

## Test plan (as implemented)

`tests/security/test_atom_interference.py`, three empirically-separated
fixture pairs (probed once with the real embedder before locking the test
text in; probe script deleted after use):
1. **Near-duplicate pair** (similarity ≈0.99): classifier reports
   `redundant`; integration test confirms BOTH atoms ingest normally
   (this is the corrected behavior — see "What actually got built").
2. **Genuine conflict pair** (similarity ≈0.86): classifier reports
   `conflicting`; integration test confirms the second atom is quarantined
   and the first is untouched.
3. **Unrelated pair sharing a cluster bucket** (similarity ≈0.26):
   classifier reports `clear`; integration test confirms both ingest.

Plus: fails open with no embedder (`monkeypatch`), returns `clear` with no
peers, and never compares an atom against itself if it appears in its own
peer list.

Regression check: full existing suite (`tests/security/test_atom_registry.py`,
`test_federated_atom_registry.py`, `test_learning_atom_publish.py`,
`test_atom_policy.py`, `test_key_management.py`, and the broader
`tests/learning/test_collective_intelligence_loop.py`) re-run after the
fix, all green.

## Honest uncertainty

- Thresholds (0.92 / 0.55) came from one empirical probe against three
  hand-written fixture pairs, not a measured A/B pass across real atom
  traffic. They need the same discipline `borg-skill-design-principles`
  already requires before being trusted as production defaults.
- This is a text/embedding similarity signal, not semantic contradiction
  detection — it will miss conflicts phrased very differently, and may
  occasionally flag genuinely-compatible atoms that happen to use similar
  words for a different situation.
- The conflict-threshold lower bound (0.55) is wide; it will likely flag
  some atoms as "conflicting" that a human would call unrelated-but-similar.
  Treat it as a trip-wire for review, not a correctness oracle.
