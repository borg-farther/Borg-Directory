"""Atom interference/redundancy check at registry ingestion.

Scoped in docs/20261210-0000_atom_interference_check/PRD.md.

Problem: `collective_learning.py`'s dedupe step buckets atoms into a
"problem family" by a deterministic text key (`normalize_problem_signature`),
and registry promotion gates only on tenant quorum. Nothing checks whether
two atoms in the *same* problem family actually say the same thing or
contradict each other before both reach the shared `atoms/` directory.

This module adds that one check, using the embedder Borg already loads
(`borg.core.embeddings`, frozen all-MiniLM-L6-v2) and a schema field Borg
already reserves but never populates (`embedding_ref`). It is deliberately
narrow:

- Only compares atoms already bucketed in the same problem-family cluster
  (never a global similarity scan).
- Never auto-merges or auto-resolves anything. It only returns a
  classification; the caller decides what to do with it (in
  `atom_registry.ingest_atom_envelope`, that means routing the new candidate
  to quarantine for human review instead of writing it to `atoms/`).
- Fails open: if the embedder is unavailable, every comparison reports
  "clear" so ingestion is never silently blocked by a missing optional
  dependency (`sentence-transformers`).

Thresholds are explicitly unproven starting guesses (see PRD "Honest
uncertainty"), not something to trust without a measured A/B pass.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, List, Optional

from borg.core.embeddings import embed_text

try:
    import numpy as np
    _NUMPY_AVAILABLE = True
except ImportError:  # pragma: no cover - mirrors borg.core.embeddings' own guard
    np = None
    _NUMPY_AVAILABLE = False

#: Cosine similarity at or above this, within the same problem family, is
#: treated as "the same learning restated" rather than a new atom.
REDUNDANT_SIMILARITY_THRESHOLD = 0.92

#: Cosine similarity at or above this (but below redundant) is treated as
#: "related enough to the same problem that a divergence is worth a human
#: looking at", not an unrelated atom that happens to share vocabulary.
CONFLICT_SIMILARITY_THRESHOLD = 0.55


@dataclass(frozen=True)
class InterferenceMatch:
    """One existing atom the candidate was compared against."""
    atom_id: str
    similarity: float


@dataclass(frozen=True)
class InterferenceResult:
    """Outcome of comparing a candidate atom to its problem-family peers.

    outcome is one of:
      - "clear": no existing atom in the same family is similar enough to
        matter; proceed as today.
      - "redundant": near-duplicate of an existing atom; don't publish a
        second copy.
      - "conflicting": related to an existing atom but diverges enough to
        need a human decision; don't silently publish either side.
      - "unavailable": the embedder could not run (e.g. sentence-transformers
        not installed); no comparison was possible, so treat as clear
        rather than blocking ingestion on a missing optional dependency.
    """
    outcome: str
    match: Optional[InterferenceMatch] = None


def _atom_embedding_text(atom: Dict[str, Any]) -> str:
    """Build the text to embed from an atom's task + learning fields.

    Mirrors the fields `collective_learning.build_learning_atom_candidate`
    actually populates, so comparisons are apples-to-apples.
    """
    task = atom.get("task") or {}
    learning = atom.get("learning") or {}
    parts: List[str] = []
    if task.get("type"):
        parts.append(f"type: {task['type']}")
    if task.get("error_class"):
        parts.append(f"error_class: {task['error_class']}")
    if task.get("error_pattern"):
        parts.append(f"error_pattern: {task['error_pattern']}")
    if learning.get("worked"):
        parts.append(f"worked: {learning['worked']}")
    avoid = learning.get("avoid")
    if isinstance(avoid, list) and avoid:
        parts.append("avoid: " + " | ".join(str(a) for a in avoid[:5]))
    if learning.get("why"):
        parts.append(f"why: {learning['why']}")
    return "\n".join(parts)


def _cosine(a: Any, b: Any) -> Optional[float]:
    if not _NUMPY_AVAILABLE or np is None or a is None or b is None:
        return None
    try:
        denom = float(np.linalg.norm(a)) * float(np.linalg.norm(b))
        if denom <= 0:
            return None
        return float(np.dot(a, b) / denom)
    except Exception:
        return None


def load_atoms_in_cluster(registry_root: Path, cluster_id_fn, candidate_cluster_id: str) -> List[Dict[str, Any]]:
    """Load existing registry atoms whose computed cluster id matches.

    `cluster_id_fn` takes an atom payload and returns its problem-family
    cluster id — callers pass `normalize_problem_signature` wired up the
    same way `atom_registry.ingest_atom_envelope` already does, so this
    module has no import-time dependency on `collective_learning`.
    """
    atoms_dir = registry_root / "atoms"
    if not atoms_dir.is_dir():
        return []
    matches: List[Dict[str, Any]] = []
    for path in sorted(atoms_dir.glob("*.json")):
        try:
            envelope = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        payload = envelope.get("payload") if isinstance(envelope, dict) else None
        if not isinstance(payload, dict):
            continue
        task = payload.get("task") or {}
        try:
            existing_cluster_id = cluster_id_fn(
                task.get("type", "other"),
                task.get("technology", []),
                task.get("error_class", ""),
                task.get("error_pattern", ""),
            )
        except Exception:
            continue
        if existing_cluster_id == candidate_cluster_id:
            matches.append(payload)
    return matches


def classify_interference(
    candidate_atom: Dict[str, Any],
    peer_atoms: List[Dict[str, Any]],
    *,
    redundant_threshold: float = REDUNDANT_SIMILARITY_THRESHOLD,
    conflict_threshold: float = CONFLICT_SIMILARITY_THRESHOLD,
) -> InterferenceResult:
    """Compare a candidate atom against its already-bucketed peers.

    Pure function: takes atom payloads in, returns a classification out.
    Does not read or write the registry, does not call embed_text's model
    loader more than once per call per atom, does not mutate either input.
    """
    if not peer_atoms:
        return InterferenceResult(outcome="clear")

    candidate_vec = embed_text(_atom_embedding_text(candidate_atom))
    if candidate_vec is None:
        return InterferenceResult(outcome="unavailable")

    best_match: Optional[InterferenceMatch] = None
    best_similarity = -1.0
    for peer in peer_atoms:
        peer_id = str(peer.get("atom_id", ""))
        if peer_id and peer_id == str(candidate_atom.get("atom_id", "")):
            continue  # never compare an atom against itself
        peer_vec = embed_text(_atom_embedding_text(peer))
        similarity = _cosine(candidate_vec, peer_vec)
        if similarity is None:
            continue
        if similarity > best_similarity:
            best_similarity = similarity
            best_match = InterferenceMatch(atom_id=peer_id, similarity=similarity)

    if best_match is None:
        return InterferenceResult(outcome="clear")
    if best_match.similarity >= redundant_threshold:
        return InterferenceResult(outcome="redundant", match=best_match)
    if best_match.similarity >= conflict_threshold:
        return InterferenceResult(outcome="conflicting", match=best_match)
    return InterferenceResult(outcome="clear")
