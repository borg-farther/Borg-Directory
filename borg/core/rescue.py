"""Day-one rescue engine for agents and humans.

This module is intentionally small and dependency-light.  It wraps the existing
seed-pack classifier/guidance path into a product-shaped response that answers
three first-user questions immediately:

1. what should the agent do next?
2. what dead-end should it avoid?
3. how does the human see Borg's value?

The explicit CLI (`borg rescue`) and MCP tool (`borg_rescue`) both use this
same engine so manual and automated paths cannot drift.
"""

from __future__ import annotations

from dataclasses import dataclass, asdict
import re
import shlex
from typing import Any, Dict, List, Optional

from borg.core.human_language import RELAY_INSTRUCTION, rescue_human_summary
from borg.core.pack_taxonomy import (
    classify_error,
    debug_error,
    load_pack_by_problem_class,
)


@dataclass(frozen=True)
class RescueResult:
    """Machine-readable rescue contract used by CLI, MCP, and agents."""

    success: bool
    status: str
    problem_class: str
    confidence: str
    action: List[str]
    stop: List[str]
    verify: List[str]
    next_command: str
    agent_instruction: str
    human_receipt: str
    guidance: str
    automation_policy: Dict[str, Any]
    evidence: Dict[str, Any]
    value_receipt: Dict[str, Any]
    fallback_states: List[Dict[str, Any]]
    # The one deterministic, human-vocabulary line a person must see when Borg
    # fires (firing visibility, E-014). Agents are instructed to relay it
    # verbatim; the CLI prints it first. <=140 chars, no internal terms.
    human_summary: str = ""

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


def _as_text(value: Any) -> str:
    if value is None:
        return ""
    return str(value).strip()


_IMPORT_TO_DISTRIBUTION = {
    "bs4": "beautifulsoup4",
    "cv2": "opencv-python",
    "dateutil": "python-dateutil",
    "dotenv": "python-dotenv",
    "google.protobuf": "protobuf",
    "jwt": "PyJWT",
    "PIL": "Pillow",
    "sklearn": "scikit-learn",
    "yaml": "PyYAML",
}

_MISSING_MODULE_RE = re.compile(
    r"(?:ModuleNotFoundError:\s*)?No module named\s+['\"]?([A-Za-z_][\w]*(?:\.[A-Za-z_][\w]*)*)['\"]?",
    re.IGNORECASE,
)


def _missing_dependency_hint(error_text: str) -> Optional[Dict[str, str]]:
    """Derive a concrete install command from common `No module named X` errors."""
    match = _MISSING_MODULE_RE.search(error_text or "")
    if not match:
        return None
    module = match.group(1)
    top_level = module.split(".", 1)[0]
    distribution = _IMPORT_TO_DISTRIBUTION.get(module) or _IMPORT_TO_DISTRIBUTION.get(top_level) or top_level
    return {"module": module, "distribution": distribution}


def _specialize_missing_dependency_actions(error_text: str, actions: List[str], limit: int = 3) -> List[str]:
    """Replace generic package advice with interpreter-bound safe guidance."""
    hint = _missing_dependency_hint(error_text)
    if not hint:
        return actions

    module = hint["module"]
    distribution = hint["distribution"]
    return [
        (
            f"confirm the intended project interpreter, then install the distribution for import `{module}` "
            f"with that interpreter — run/check: python -m pip --version && python -m pip install {distribution}"
        ),
        f"verify the import resolves from that same interpreter — run/check: python -c \"import {module}; print({module}.__file__)\"",
        "rerun the exact command that produced the missing-module error",
    ][:limit]


_EXECUTABLE_PERMISSION_RE = re.compile(
    r"(?:^|\s)(\./[^\s:]+)(?::)?\s+Permission\s+denied\b",
    re.IGNORECASE,
)


def _script_permission_guidance(error_text: str) -> Optional[Dict[str, List[str]]]:
    """Return diagnosis-first guidance for `./script: Permission denied`.

    Generic file-mode advice is unsafe here: ``chmod 644`` removes execute
    permission, while broad ``sudo``/``chown`` can damage ownership. The exact
    script path lets us give a narrow, conditional owner-execute fix.
    """
    match = _EXECUTABLE_PERMISSION_RE.search(error_text or "")
    if not match:
        return None
    script = match.group(1)
    quoted = shlex.quote(script)
    return {
        "action": [
            f"inspect the script and parent-path permissions — run/check: ls -l -- {quoted} && namei -l -- {quoted}",
            f"if the script is trusted, owned by you, and intended to execute, add only the owner execute bit — run/check: chmod u+x -- {quoted}",
            f"rerun the exact command — run/check: {quoted}",
        ],
        "stop": [
            "chmod 644 on the script — fails because it leaves the execute bit unset",
            "chmod 777 or blanket sudo — unsafe because it grants excessive access or creates root-owned files",
            "changing ownership before checking the current owner and parent-directory permissions",
        ],
        "verify": [
            f"test -x {quoted} && {quoted}",
            "confirm the script now runs as the intended non-root user",
        ],
    }


# --- conversational-miss detection (issue #9 mitigation) --------------------
# The matcher keys on the literal error signature (classify_error is a
# substring/keyword classifier). A user who *describes* the problem in prose
# ("my server won't start, can't find a module called django") therefore misses
# even when the underlying error is squarely in coverage. Default semantic
# retrieval is not viable for the pilot (the [semantic] extra is ~2.7 GB to
# download / ~5.1 GB installed / needs a network model download — see
# docs/SEMANTIC_RETRIEVAL_DECISION.md), so instead of leaving these as a SILENT
# zero, detect the likely-conversational miss and tell the user exactly how to
# get a match: paste the literal error text (and, when we can name the module
# from the prose, hand them the exact command that will match).

_ERROR_SIGNATURE_RES = [
    re.compile(r"\b[A-Z][A-Za-z0-9]*(?:Error|Exception|Warning|Fault)\b"),  # CamelCase error class
    re.compile(r"Traceback \(most recent call last\)", re.IGNORECASE),
    re.compile(r"\bno module named\b", re.IGNORECASE),
    re.compile(r"\bline\s+\d+\b", re.IGNORECASE),
    re.compile(r"\bErrno\s+\d+\b", re.IGNORECASE),
    re.compile(r"^\s*(?:error|fatal|panic)\b[:\s]", re.IGNORECASE | re.MULTILINE),
    re.compile(r"\bat\s+.+\(.+:\d+:\d+\)"),   # JS stack frame
    re.compile(r"\b[ET]\d{3,4}\b"),           # Rust E0xxx / TS TSxxxx
    re.compile(r":\d+:\d+\b"),                # file:line:col
]

_CONVERSATIONAL_MARKER_RE = re.compile(
    r"\b(i|i'm|i've|im|my|we|our|you|your|can't|cannot|can\s*not|won't|wont|"
    r"doesn't|isn't|keeps?|trying|how|why|what|something|somehow|weird|broken|"
    r"stuck|help|please|seem|seems)\b",
    re.IGNORECASE,
)

_MODULE_IN_PROSE_RE = re.compile(
    r"\b(?:module|package|library|import|lib)\b\s+"
    r"(?:called|named|like|for|of)?\s*['\"]?([A-Za-z_][\w\-]+)",
    re.IGNORECASE,
)

# words that are not a real package name even if they follow "module/import"
_NOT_A_MODULE = {"called", "named", "the", "a", "an", "some", "that", "this", "it", "my"}


def _has_error_signature(text: str) -> bool:
    return any(rx.search(text) for rx in _ERROR_SIGNATURE_RES)


def _looks_conversational(text: str) -> bool:
    """True when the input reads as a prose description rather than a literal error.

    Conservative: requires NO literal error signature AND a conversational marker,
    so bare tokens like ``ECONNREFUSED`` are never misread as conversational.
    """
    t = (text or "").strip()
    if len(t.split()) < 3:
        return False
    if _has_error_signature(t):
        return False
    return bool(_CONVERSATIONAL_MARKER_RE.search(t))


def _module_from_prose(text: str) -> Optional[str]:
    """Best-effort: pull a likely module/package name out of prose, or None."""
    match = _MODULE_IN_PROSE_RE.search(text or "")
    if not match:
        return None
    candidate = match.group(1).strip().lower()
    if candidate in _NOT_A_MODULE or len(candidate) < 2:
        return None
    return candidate


def _conversational_miss_extras(text: str) -> Optional[Dict[str, Any]]:
    """Return tailored miss guidance for a likely-conversational input, or None.

    Keeps status=no_confident_match (honest — no fabricated match); only changes
    what the user is told to do next so the miss is never a silent zero.
    """
    if not _looks_conversational(text):
        return None
    module = _module_from_prose(text)
    if module:
        literal = f"ModuleNotFoundError: No module named '{module}'"
        action = (
            f"this reads like a description, not the literal error — Borg matches the "
            f"exact error text. Re-run with the literal form, e.g.: "
            f"borg rescue \"{literal}\""
        )
        next_command = f'borg rescue "{literal}"'
    else:
        action = (
            "if this is about an error, paste the exact error text/traceback rather than a "
            "description — Borg matches the literal error signature (the ExceptionName and "
            "message), not a paraphrase — then re-run."
        )
        next_command = "borg rescue '<paste the exact error line or full traceback>'"
    return {
        "module": module,
        "action": action,
        "next_command": next_command,
        "fallback_state": _fallback_state(
            "CONVERSATIONAL_INPUT_LIKELY",
            "This looks like a description of the problem rather than the literal error text.",
            severity="info",
            next_step=next_command,
        ),
    }


def _extract_actions(pack: Dict[str, Any], limit: int = 3) -> List[str]:
    """Extract the highest-signal next actions from a seed pack."""
    actions: List[str] = []
    for step in pack.get("resolution_sequence", []) or []:
        if isinstance(step, dict):
            action = _as_text(step.get("action"))
            cmd = _as_text(step.get("command"))
            if action and cmd:
                actions.append(f"{action} — run/check: {cmd}")
            elif action:
                actions.append(action)
            elif cmd:
                actions.append(f"run/check: {cmd}")
        elif isinstance(step, str):
            actions.append(step.strip())
        if len(actions) >= limit:
            break
    if actions:
        return actions

    # Fallback to investigation trail when a pack has diagnosis before repair.
    for step in pack.get("investigation_trail", []) or []:
        if isinstance(step, dict):
            what = _as_text(step.get("what"))
            where = _as_text(step.get("file"))
            if what and where:
                actions.append(f"inspect {where}: {what}")
            elif what:
                actions.append(what)
        if len(actions) >= limit:
            break
    return actions or ["capture the full failing command, stack trace, and environment before changing code"]


def _extract_stops(pack: Dict[str, Any], limit: int = 3) -> List[str]:
    """Extract dead-end warnings from anti-patterns."""
    stops: List[str] = []
    for item in pack.get("anti_patterns", []) or []:
        if isinstance(item, dict):
            action = _as_text(item.get("action"))
            why = _as_text(item.get("why_fails"))
            if action and why:
                stops.append(f"{action} — fails because {why}")
            elif action:
                stops.append(action)
        elif isinstance(item, str):
            stops.append(item.strip())
        if len(stops) >= limit:
            break
    return stops or ["do not make broad rewrites before reproducing and isolating the failing path"]


def _extract_verify(pack: Dict[str, Any], limit: int = 3) -> List[str]:
    """Extract proof steps from pack checkpoints / verification fields."""
    verify: List[str] = []
    for key in ("verification", "checkpoints", "success_criteria"):
        raw = pack.get(key)
        if isinstance(raw, list):
            for item in raw:
                if isinstance(item, dict):
                    text = _as_text(item.get("checkpoint") or item.get("description") or item.get("assertion"))
                else:
                    text = _as_text(item)
                if text:
                    verify.append(text)
                if len(verify) >= limit:
                    return verify
        elif isinstance(raw, str) and raw.strip():
            verify.append(raw.strip())
    return verify or ["rerun the exact failing command", "add or run the smallest regression test", "only then continue broader changes"]


def _evidence(pack: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    if not pack:
        return {"success_count": 0, "failure_count": 0, "uses": 0, "source": "none"}
    evidence = pack.get("evidence", {}) if isinstance(pack, dict) else {}
    if not isinstance(evidence, dict):
        evidence = {}
    provenance = pack.get("provenance") if isinstance(pack, dict) else None
    if isinstance(provenance, str) and "seed pack" in provenance.lower():
        return {
            "success_count": 0,
            "failure_count": 0,
            "uses": 0,
            "success_rate": None,
            "verified_outcome_count": 0,
            "source": "seed_pack",
        }
    return {
        "success_count": int(evidence.get("success_count", 0) or 0),
        "failure_count": int(evidence.get("failure_count", 0) or 0),
        "uses": int(evidence.get("uses", 0) or 0),
        "success_rate": evidence.get("success_rate", 0),
        "source": "seed_pack",
    }


def _confidence_from_evidence(pack: Optional[Dict[str, Any]]) -> str:
    if not pack:
        return "unknown"
    provenance = pack.get("provenance", {}) if isinstance(pack, dict) else {}
    if isinstance(provenance, dict) and provenance.get("confidence"):
        return str(provenance.get("confidence"))
    if isinstance(provenance, str) and "seed pack" in provenance.lower():
        return "seed-only"
    ev = _evidence(pack)
    successes = ev.get("success_count", 0)
    failures = ev.get("failure_count", 0)
    total = successes + failures
    if total >= 10 and successes / max(total, 1) >= 0.7:
        return "tested"
    if total > 0:
        return "observed"
    return "seed-only"


def _fallback_state(code: str, message: str, *, severity: str = "info", next_step: str = "") -> Dict[str, Any]:
    state: Dict[str, Any] = {"code": code, "severity": severity, "message": message}
    if next_step:
        state["next"] = next_step
    return state


def _visible_fallback_states(*, status: str, matched: bool, evidence: Dict[str, Any]) -> List[Dict[str, Any]]:
    """Human/agent-visible degraded-mode and provenance states.

    These are deliberately explicit so agents do not hide weak/no-match states
    behind confident prose.
    """
    states: List[Dict[str, Any]] = []
    if status == "no_confident_match":
        states.append(_fallback_state(
            "NO_CONFIDENT_MATCH",
            "Borg had no confident memory hit for this input.",
            next_step="Proceed with ordinary debugging or rerun Borg with fuller failure text; do not attribute the fix to Borg.",
        ))
    if evidence.get("source") == "seed_pack":
        states.append(_fallback_state(
            "LOCAL_SEED_NOT_COLLECTIVE_PROOF",
            "This rescue came from bundled local seed knowledge, not verified collective proof.",
            next_step="Run VERIFY, then record an outcome receipt before treating this as measured Borg value.",
        ))
    states.append(_fallback_state(
        "OUTCOME_NOT_RECORDED",
        "No verified outcome receipt has been recorded for this intervention yet.",
        next_step="After VERIFY, call borg_record_outcome with outcome/helpful/verified evidence.",
    ))
    if not matched and status != "no_confident_match":
        states.append(_fallback_state(
            "NO_BORG_VALUE_CLAIM",
            "Borg is not claiming measured help for this response.",
            next_step="Provide exact failure evidence before asking Borg to retrieve a rescue path.",
        ))
    return states


def _value_receipt(
    *,
    matched: bool,
    problem_class: str,
    confidence: str,
    evidence: Dict[str, Any],
    stop: Optional[List[str]] = None,
) -> Dict[str, Any]:
    """Return the human-visible value receipt attached to every rescue.

    The receipt deliberately does **not** claim savings at rescue time. It tells
    the human what value Borg attempted to provide and which first-10 row fields
    are needed before dashboards may show measured savings.
    """
    dead_end = (stop or [""])[0] if stop else ""
    matched_pack_id = problem_class if matched and problem_class != "unknown" else None
    summary = (
        "Borg found a rescue path and prepared ACTION/STOP/VERIFY; savings are not measured "
        "until a consented first-10 outcome row records before/after time or token data."
        if matched
        else "Borg had no prior memory for this one; no savings are claimed."
    )
    return {
        "schema_version": 1,
        "measurement_status": "ready_to_measure" if matched else "not_measured_no_match",
        "matched_pack_id": matched_pack_id,
        "matched_pattern": problem_class if matched else None,
        "confidence": confidence,
        "evidence_source": evidence.get("source", "unknown"),
        "savings_claim_type": "none",
        "measured_minutes_saved": None,
        "measured_tokens_saved": None,
        "estimated_minutes_saved": None,
        "estimated_tokens_saved": None,
        "dead_end_avoidance_status": "suggested_not_confirmed" if matched else "not_applicable",
        "dead_end_avoided_candidate": dead_end or None,
        "human_visible_summary": summary,
        "first_10_row_fields_required_for_measured_savings": [
            "user_id_pseudonym",
            "external_user_evidence_uri",
            "consent_confirmed",
            "baseline_minutes_without_borg",
            "actual_minutes_with_borg",
            "net_minutes_saved",
            "baseline_tokens_without_borg",
            "actual_tokens_with_borg",
            "net_tokens_saved",
            "savings_counterfactual_basis",
            "dead_end_avoided_confirmed",
            "user_confirmed_value",
            "outcome_recorded",
        ],
    }


def rescue(task_or_error: str, *, source: str = "cli", show_guidance: bool = True) -> RescueResult:
    """Return a complete first-user rescue packet.

    Args:
        task_or_error: error, failing command, agent transcript, or task text.
        source: provenance tag (`cli`, `mcp`, `agent-hook`, etc.).
        show_guidance: include the full legacy guidance block for humans.

    The result is safe for automation: `success=False` means Borg had no
    confident memory hit and the agent should not pretend Borg helped.
    """
    text = _as_text(task_or_error)
    automation_policy = {
        "default": "automatic_for_agents",
        "call_when": [
            "technical task starts",
            "tool/command error appears",
            "same failure repeats",
            "agent says it is stuck or loops",
        ],
        "do_not_call_when": [
            "creative writing only",
            "pure preference question",
            "no technical action needed",
        ],
        "fail_closed": True,
        "human_visibility_required": True,
        "source": source,
    }

    if not text:
        return RescueResult(
            success=False,
            status="empty_input",
            problem_class="unknown",
            confidence="unknown",
            action=["paste the exact error, failing command, or agent transcript"],
            stop=["do not guess from an empty prompt"],
            verify=["rerun borg rescue with real failure text"],
            next_command="borg rescue '<paste exact failure>'",
            agent_instruction="NO_MATCH: ask for the exact error or failing command before changing code.",
            human_receipt="Borg needs exact failure text before it can check the cache.",
            human_summary=rescue_human_summary("empty_input"),
            guidance="",
            automation_policy=automation_policy,
            evidence={"success_count": 0, "failure_count": 0, "uses": 0, "source": "none"},
            value_receipt=_value_receipt(
                matched=False,
                problem_class="unknown",
                confidence="unknown",
                evidence={"source": "none"},
            ),
            fallback_states=_visible_fallback_states(
                status="empty_input",
                matched=False,
                evidence={"source": "none"},
            ),
        )

    problem_class = classify_error(text) or "unknown"
    pack = load_pack_by_problem_class(problem_class) if problem_class != "unknown" else None

    if not pack:
        guidance = debug_error(text, show_evidence=show_guidance) if show_guidance else ""
        extras = _conversational_miss_extras(text)
        actions = [
            "capture more context: exact command, full traceback/log, OS/runtime, and last changed file",
            "use normal debugging; do not attribute the next fix to Borg unless a match appears",
        ]
        next_command = "borg rescue '<full traceback or failing command output>'"
        fallback_states = _visible_fallback_states(
            status="no_confident_match", matched=False, evidence=_evidence(None)
        )
        agent_instruction = (
            "NO_MATCH: Borg had no prior memory for this input. "
            "Do not blend weak retrieval into the answer. Ask for more evidence or proceed with ordinary debugging."
        )
        if extras is not None:
            # Likely-conversational miss: convert a silent zero into actionable
            # guidance (issue #9). Still no_confident_match — never fabricate.
            actions = [extras["action"], *actions]
            next_command = extras["next_command"]
            fallback_states = [extras["fallback_state"], *fallback_states]
            agent_instruction = (
                "NO_MATCH (input looks conversational): Borg matches the literal error "
                "signature, not a description. Do NOT fabricate a fix; ask the user to "
                f"paste the exact error text. Suggested retry: {extras['next_command']}"
            )
        return RescueResult(
            success=False,
            status="no_confident_match",
            problem_class="unknown",
            confidence="unknown",
            action=actions,
            stop=["do not force a Python/Django pack onto an unknown or non-Python error"],
            verify=["rerun borg rescue after adding the full failure text"],
            next_command=next_command,
            agent_instruction=agent_instruction,
            human_receipt="Borg had no prior memory for this one.",
            human_summary=rescue_human_summary("no_confident_match"),
            guidance=guidance,
            automation_policy=automation_policy,
            evidence=_evidence(None),
            value_receipt=_value_receipt(
                matched=False,
                problem_class="unknown",
                confidence="unknown",
                evidence=_evidence(None),
            ),
            fallback_states=fallback_states,
        )

    actions = _extract_actions(pack)
    if problem_class == "missing_dependency":
        actions = _specialize_missing_dependency_actions(text, actions)
    stops = _extract_stops(pack)
    verify = _extract_verify(pack)
    if problem_class == "permission_denied":
        script_guidance = _script_permission_guidance(text)
        if script_guidance:
            actions = script_guidance["action"]
            stops = script_guidance["stop"]
            verify = script_guidance["verify"]
    confidence = _confidence_from_evidence(pack)
    ev = _evidence(pack)
    guidance = debug_error(text, show_evidence=show_guidance) if show_guidance else ""

    action_line = actions[0]
    stop_line = stops[0]
    verify_line = verify[0]
    next_command = (
        f"After VERIFY, call borg_record_outcome for {problem_class} with "
        "outcome=<success|failure|partial>, helpful=<true|false>, verified=<true|false>, and verification evidence."
    )
    if ev.get("source") == "seed_pack":
        human_receipt = (
            f"Borg matched local seed guidance for {problem_class} ({confidence}). "
            "The agent now has a next move, STOP items to check, and a verification step; no collective proof is claimed until VERIFY/outcome receipt closes the loop."
        )
    else:
        human_receipt = (
            f"Borg found a rescue path for {problem_class} ({confidence}). "
            "The agent now has a next move, STOP items to check, and a verification step."
        )

    human_summary = rescue_human_summary(
        "matched", problem_class, confidence, ev.get("source", ""),
    )

    return RescueResult(
        success=True,
        status="matched",
        problem_class=problem_class,
        confidence=confidence,
        human_summary=human_summary,
        action=actions,
        stop=stops,
        verify=verify,
        next_command=next_command,
        agent_instruction=(
            f"ACTION: {action_line}\n"
            f"STOP: avoid {stop_line}\n"
            f"VERIFY: {verify_line}\n"
            f"SHOW HUMAN: {RELAY_INSTRUCTION}\n"
            f'human_summary: "{human_summary}"'
        ),
        human_receipt=human_receipt,
        guidance=guidance,
        automation_policy=automation_policy,
        evidence=ev,
        value_receipt=_value_receipt(
            matched=True,
            problem_class=problem_class,
            confidence=confidence,
            evidence=ev,
            stop=stops,
        ),
        fallback_states=_visible_fallback_states(
            status="matched",
            matched=True,
            evidence=ev,
        ),
    )


def render_rescue_text(result: RescueResult) -> str:
    """Render a RescueResult into concise CLI text."""
    lines: List[str] = []
    # Firing visibility: the human-vocabulary moment-line comes FIRST.
    if result.human_summary:
        lines.append(result.human_summary)
    lines.append("BORG RESCUE")
    lines.append("=" * 60)
    lines.append(f"status: {result.status}")
    lines.append(f"match: {result.problem_class} [{result.confidence}]")
    lines.append("")
    lines.append("ACTION")
    for item in result.action:
        lines.append(f"  - {item}")
    lines.append("")
    lines.append("STOP")
    for item in result.stop:
        lines.append(f"  - {item}")
    lines.append("")
    lines.append("VERIFY")
    for item in result.verify:
        lines.append(f"  - {item}")
    lines.append("")
    lines.append("AGENT INSTRUCTION")
    lines.append(result.agent_instruction)
    lines.append("")
    lines.append("HUMAN RECEIPT")
    lines.append(result.human_receipt)
    lines.append("")
    lines.append("VALUE RECEIPT")
    lines.append("measured savings: not yet measured")
    lines.append(f"measurement status: {result.value_receipt.get('measurement_status', 'unknown')}")
    if result.value_receipt.get("dead_end_avoided_candidate"):
        lines.append(f"dead-end candidate: {result.value_receipt['dead_end_avoided_candidate']}")
    if result.fallback_states:
        lines.append("")
        lines.append("FALLBACK STATES")
        for state in result.fallback_states:
            code = state.get("code", "UNKNOWN")
            message = state.get("message", "")
            next_step = state.get("next")
            lines.append(f"  - {code}: {message}")
            if next_step:
                lines.append(f"    next: {next_step}")
    if result.guidance:
        lines.append("")
        lines.append("FULL GUIDANCE")
        lines.append(result.guidance)
    return "\n".join(lines)
