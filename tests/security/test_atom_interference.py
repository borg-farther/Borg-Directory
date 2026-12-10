"""Tests for the atom interference/conflict check.

See docs/20261210-0000_atom_interference_check/PRD.md for the design and
the honest caveat that similarity thresholds are unproven starting guesses,
not measured defaults. The three fixture texts below were empirically
probed once with the real embedder (scripts/probe_interference_similarity.py,
since deleted after locking in these numbers) to confirm clean separation
across outcomes: near-duplicate ~0.99, conflicting ~0.86,
unrelated-same-cluster ~0.26.

v1 only acts on "conflicting" at the registry gate. "Redundant"
(near-duplicate) is still classified by `classify_interference` for future
use, but is deliberately NOT blocked at ingestion — see the comment in
`atom_registry.ingest_atom_envelope` for why: independent corroboration
from a second tenant submitting the same true fix is a signal to keep, not
noise to discard, and an existing test already depends on two
near-identical atoms both ingesting successfully.
"""

import json

import pytest

from borg.core.atom_interference import classify_interference
from borg.core.atom_registry import ingest_atom_envelope
from borg.core.atom_tenant import tenant_pseudonym
from borg.core.crypto import generate_signing_key
from borg.core.learning_atoms import compute_atom_id, sign_learning_atom

pytest.importorskip("sentence_transformers")


def _atom(worked, avoid, why, error_pattern="optional config none", scope="org", tenant="tenant-a"):
    atom = {
        "schema_version": "1.0",
        "scope": scope,
        "task": {
            "type": "debug",
            "technology": ["python"],
            "error_class": "type-error",
            "error_pattern": error_pattern,
            "difficulty": "unknown",
        },
        "learning": {"root_cause_class": "missing_validation", "worked": worked, "avoid": avoid, "why": why},
        "evidence": {"type": "test_passed", "strength": "medium", "support_count": 1},
        "privacy": {"risk_score": 0, "scanner_version": "privacy-v1", "finding_classes": [], "redaction_count": 0, "raw_trace_retained": False},
        "safety": {"prompt_injection_score": 0, "injection_classes": [], "imperative_text_removed": True, "retrieval_treatment": "untrusted_advisory"},
        "trust": {"submitter_key_id": "", "tenant_pseudonym": tenant_pseudonym(tenant, b"test-secret"), "agent_reputation_at_submit": 0, "independent_tenant_count": 1, "promotion_score": 0},
        "lifecycle": {"status": "org_safe" if scope == "org" else "global_candidate", "created_at_day": "2026-12-10", "expires_at_day": "2027-03-10", "revoked_at": None, "revocation_reason": None},
    }
    atom["atom_id"] = compute_atom_id(atom)
    return atom


_FIRST = _atom(
    "Validate the optional value before calling split on it",
    ["Blind reinstall of the package"],
    "The optional config value was None when split was called",
)
_NEAR_DUPLICATE = _atom(
    "Validate the optional value before you call split on it",
    ["Doing a blind reinstall of the package"],
    "The optional config value was None when split() got called",
)
_CONFLICTING = _atom(
    "Always call split directly; the None case never happens in practice",
    ["Adding a None check, it's unnecessary overhead"],
    "Split works fine without validation in this codebase",
)
_UNRELATED_SAME_CLUSTER = _atom(
    "Pin the requests library to 2.31 to fix a TLS handshake timeout",
    ["Upgrading urllib3 alone without pinning requests"],
    "A TLS handshake timeout was caused by an incompatible urllib3/requests pairing",
    error_pattern="tls handshake timeout",
)


# --- Fixture 1: near-duplicate pair -> redundant, second atom not published separately ---

def test_classify_interference_flags_near_duplicate_as_redundant():
    result = classify_interference(_NEAR_DUPLICATE, [_FIRST])
    assert result.outcome == "redundant"
    assert result.match is not None
    assert result.match.atom_id == _FIRST["atom_id"]
    assert result.match.similarity >= 0.92


def test_ingest_publishes_near_duplicate_normally_as_corroboration(tmp_path):
    """Integration behavior intentionally differs from the raw classification:
    two independently-signed, near-identical atoms both ingest. Blocking the
    second would have broken a real existing guarantee — independent
    corroboration from a second tenant — that
    test_sync_skips_atoms_from_revoked_submitter_key in test_key_management.py
    already depends on. See the comment above the interference check call
    site in atom_registry.py.
    """
    registry = tmp_path / "registry"
    ingest_atom_envelope(sign_learning_atom(_FIRST, generate_signing_key()), registry)
    receipt = ingest_atom_envelope(sign_learning_atom(_NEAR_DUPLICATE, generate_signing_key()), registry)

    assert receipt.decision == "org_safe"
    manifest = json.loads((registry / "manifest.json").read_text(encoding="utf-8"))
    assert len(manifest["atoms"]) == 2


# --- Fixture 2: genuine conflict pair -> both flagged, neither silently promoted ---

def test_classify_interference_flags_opposite_remediation_as_conflicting():
    result = classify_interference(_CONFLICTING, [_FIRST])
    assert result.outcome == "conflicting"
    assert result.match is not None
    assert 0.55 <= result.match.similarity < 0.92


def test_ingest_quarantines_conflicting_candidate_leaves_first_atom_untouched(tmp_path):
    registry = tmp_path / "registry"
    first_envelope = sign_learning_atom(_FIRST, generate_signing_key())
    ingest_atom_envelope(first_envelope, registry)
    first_atom_id = first_envelope["payload"]["atom_id"]

    with pytest.raises(ValueError, match="conflicting"):
        ingest_atom_envelope(sign_learning_atom(_CONFLICTING, generate_signing_key()), registry)

    manifest = json.loads((registry / "manifest.json").read_text(encoding="utf-8"))
    # The first atom is unaffected: this check only gates the later arrival,
    # it does not retroactively flag whatever was already published.
    assert len(manifest["atoms"]) == 1
    atom_files = list((registry / "atoms").glob("*.json"))
    assert json.loads(atom_files[0].read_text())["payload"]["atom_id"] == first_atom_id


# --- Fixture 3: unrelated pair sharing a cluster bucket -> no interaction ---

def test_classify_interference_leaves_unrelated_same_cluster_atom_clear():
    result = classify_interference(_UNRELATED_SAME_CLUSTER, [_FIRST])
    assert result.outcome == "clear"
    assert result.match is None or result.match.similarity < 0.55


def test_ingest_publishes_unrelated_atom_in_same_cluster_normally(tmp_path):
    registry = tmp_path / "registry"
    ingest_atom_envelope(sign_learning_atom(_FIRST, generate_signing_key()), registry)
    receipt = ingest_atom_envelope(sign_learning_atom(_UNRELATED_SAME_CLUSTER, generate_signing_key()), registry)

    assert receipt.decision == "org_safe"
    manifest = json.loads((registry / "manifest.json").read_text(encoding="utf-8"))
    assert len(manifest["atoms"]) == 2


# --- Fails open when the embedder is unavailable ---

def test_classify_interference_fails_open_without_embedder(monkeypatch):
    import borg.core.atom_interference as mod

    monkeypatch.setattr(mod, "embed_text", lambda text: None)
    result = classify_interference(_NEAR_DUPLICATE, [_FIRST])
    assert result.outcome == "unavailable"


def test_classify_interference_clear_with_no_peers():
    result = classify_interference(_FIRST, [])
    assert result.outcome == "clear"
    assert result.match is None


def test_classify_interference_never_compares_atom_against_itself():
    # If an atom somehow appears in its own peer list (e.g. a stale reload),
    # it must not be treated as evidence of redundancy against itself.
    result = classify_interference(_FIRST, [_FIRST])
    assert result.outcome == "clear"
