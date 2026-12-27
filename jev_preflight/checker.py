"""Deterministic preflight checks plus the advisory Jev second look.

Verdicts are PASS or FLAG. A finding is either:
  deterministic - existence, readability, hash, manifest grammar, duplicate
                  names, required-but-undeclared. Any one of these makes the
                  check fail (exit code 1).
  advisory      - the task text references a file that is not declared
                  (heuristic scan), or the Jev second look scored
                  inputs_complete below the configured threshold. Reported for
                  the user or agent running the preflight; never fails the
                  check. Advisory findings alone give exit code 3.
"""

import fnmatch
import hashlib
import os
import re
from typing import List, Optional

from . import __version__
from . import manifest as mf
from .jev_client import JevError, JevUnavailable

DETERMINISTIC = "deterministic"
ADVISORY = "advisory"

EXIT_PASS = 0       # no findings
EXIT_FLAG = 1       # at least one deterministic finding
EXIT_ADVISORY = 3   # advisory findings only; does not fail the check

INPUTS_COMPLETE_QUESTION = {
    "inputs_complete": {
        "type": "noul",
        "instructions": (
            "Every file this task needs is in its declared input list. That "
            "includes code the task runs or imports, data it reads, and any "
            "configuration or environment files it depends on. Treat a file "
            "the task text relies on but does not declare as missing."
        ),
    }
}

_BACKTICK_RE = re.compile(r"`([^`\s]+)`")
_WORD_RE = re.compile(r"(?<![\w/.-])([\w][\w./-]*\.([A-Za-z][A-Za-z0-9]{0,7}))(?![\w])")
_EXT_RE = re.compile(r"\.[A-Za-z][A-Za-z0-9]{0,7}$")


def _finding(kind, code, message, name=None):
    f = {"kind": kind, "code": code, "message": message}
    if name is not None:
        f["input"] = name
    return f


def _digest(path, algo):
    h = hashlib.new(algo)
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 16), b""):
            h.update(chunk)
    return h.hexdigest()


def find_references(text: str, extensions: List[str]) -> List[str]:
    """File-like tokens in free text: backtick tokens that contain '/' and end in
    an extension, backtick tokens or bare words ending in one of
    ``extensions``. URLs are ignored."""
    exts = {e.lower().lstrip(".") for e in extensions}
    refs = []
    for tok in _BACKTICK_RE.findall(text):
        tok = tok.strip(".,;:()[]{}'\"")
        if "://" in tok:
            continue
        ext = _EXT_RE.search(tok)
        if not ext:
            continue
        # Without a '/', only listed extensions count (so `df.groupby` or
        # `jev.model` are not mistaken for files).
        if "/" not in tok and ext.group(0)[1:].lower() not in exts:
            continue
        refs.append(tok)
    for line in text.splitlines():
        if "://" in line:
            line = re.sub(r"\S+://\S+", " ", line)
        line = _BACKTICK_RE.sub(" ", line)
        for tok, ext in _WORD_RE.findall(line):
            if ext.lower() in exts:
                refs.append(tok.rstrip("."))
    out, seen = [], set()
    for r in refs:
        if r not in seen:
            seen.add(r)
            out.append(r)
    return out


def _covered(ref, known_paths, known_names):
    norm = ref[2:] if ref.startswith("./") else ref
    return (norm in known_paths or norm in known_names
            or os.path.basename(norm) in known_names)


def run_deterministic(task_text: str, manifest_text: str, base_dir: str,
                      completeness_cfg: dict, separate_manifest: bool = False):
    """Return (inputs_report, findings, manifest). The findings are mostly
    deterministic; REFERENCED_UNDECLARED findings are advisory."""
    m = mf.parse(manifest_text)
    findings = []
    inputs = []

    if not m.found:
        findings.append(_finding(DETERMINISTIC, "MANIFEST_MISSING",
                                 "no 'INPUTS v1' ... 'END INPUTS' block found"))
        return inputs, findings, m
    for p in m.problems:
        findings.append(_finding(DETERMINISTIC, "MANIFEST_MALFORMED", p))
    if not m.entries:
        findings.append(_finding(DETERMINISTIC, "MANIFEST_EMPTY",
                                 "INPUTS block declares no inputs"))

    for name, group in sorted(mf.duplicate_names(m.entries).items()):
        paths = ", ".join(e.path for e in group)
        findings.append(_finding(DETERMINISTIC, "DUPLICATE_NAME",
                                 f"effective name '{name}' is declared more than once "
                                 f"({paths}); add as=<alias> to disambiguate", name))

    for e in m.entries:
        resolved = e.path if os.path.isabs(e.path) else os.path.join(base_dir, e.path)
        row = {"name": e.name, "path": e.path, "algo": e.algo, "status": "ok"}
        if not os.path.exists(resolved):
            row["status"] = "missing"
            findings.append(_finding(DETERMINISTIC, "MISSING_FILE",
                                     f"declared input does not exist: {e.path}", e.name))
        elif not os.path.isfile(resolved):
            row["status"] = "not_a_file"
            findings.append(_finding(DETERMINISTIC, "NOT_A_FILE",
                                     f"declared input is not a regular file: {e.path}", e.name))
        else:
            try:
                live = _digest(resolved, e.algo)
            except OSError as exc:
                row["status"] = "unreadable"
                findings.append(_finding(DETERMINISTIC, "UNREADABLE",
                                         f"declared input cannot be read ({type(exc).__name__}): "
                                         f"{e.path}", e.name))
            else:
                if live != e.digest:
                    row["status"] = "hash_mismatch"
                    findings.append(_finding(DETERMINISTIC, "HASH_MISMATCH",
                                             f"{e.algo} mismatch for {e.path}: declared "
                                             f"{e.digest}, actual {live}", e.name))
        inputs.append(row)

    known_paths = {e.path[2:] if e.path.startswith("./") else e.path for e in m.entries}
    known_names = {e.name for e in m.entries} | {os.path.basename(e.path) for e in m.entries}

    for req in m.requires:
        if not _covered(req, known_paths, known_names):
            findings.append(_finding(DETERMINISTIC, "REQUIRED_UNDECLARED",
                                     f"REQUIRES names '{req}' but no declared input matches it",
                                     req))

    ignore = list(completeness_cfg.get("ignore_references") or [])
    outputs = set(m.outputs) | {os.path.basename(o) for o in m.outputs}
    scan_text = task_text if separate_manifest else mf.text_outside_blocks(task_text, m)
    for ref in find_references(scan_text, completeness_cfg.get("reference_extensions") or []):
        if _covered(ref, known_paths, known_names):
            continue
        if ref in outputs or os.path.basename(ref) in outputs:
            continue
        if any(fnmatch.fnmatch(ref, g) or fnmatch.fnmatch(os.path.basename(ref), g)
               for g in ignore):
            continue
        findings.append(_finding(ADVISORY, "REFERENCED_UNDECLARED",
                                 f"task text references '{ref}' but it is not a declared "
                                 f"input (declare it, list it under OUTPUTS, or ignore it "
                                 f"in config; advisory, does not fail the check)", ref))
    return inputs, findings, m


def input_summary(m: "mf.Manifest") -> str:
    lines = ["Declared inputs:"]
    lines += [f"- {e.name} ({e.path})" for e in m.entries] or ["- (none)"]
    if m.requires:
        lines.append("Declared requirements: " + ", ".join(m.requires))
    if m.outputs:
        lines.append("Declared outputs: " + ", ".join(m.outputs))
    return "\n".join(lines)


def second_look(client, task_text: str, m, jev_cfg: dict, unavailable_reason: Optional[str]):
    """Run the advisory Jev judgment. Never raises; returns (section, findings)."""
    thr = float(jev_cfg.get("inputs_complete_threshold", 0.5))
    section = {"status": "skipped", "verdict": None, "model": jev_cfg.get("model"),
               "threshold": thr, "inputs_complete": None, "confidence": None,
               "client": getattr(client, "kind", None), "reason": None}
    if client is None:
        section["reason"] = unavailable_reason or "Jev client not configured"
        if unavailable_reason == "disabled":
            section["status"] = "disabled"
        return section, []
    section["model"] = getattr(client, "model", section["model"])
    state = "TASK:\n" + task_text.strip() + "\n\n" + input_summary(m)
    try:
        answers = client.ask(state, INPUTS_COMPLETE_QUESTION)
        ans = answers["inputs_complete"]
        value = float(ans["noul"])
    except (JevError, JevUnavailable) as exc:
        section["reason"] = f"Jev call failed: {exc}"
        return section, []
    except (KeyError, TypeError, ValueError):
        section["reason"] = "Jev response had no usable inputs_complete value"
        return section, []
    section.update(status="ran", inputs_complete=value, confidence=ans.get("confidence"))
    if value < thr:
        section["verdict"] = "FLAG"
        return section, [_finding(ADVISORY, "JEV_INPUTS_INCOMPLETE",
                                  f"Jev second look: inputs_complete={value:.2f} is below "
                                  f"threshold {thr:.2f}; re-check the declared inputs "
                                  f"against the task (advisory, does not fail the check)")]
    section["verdict"] = "PASS"
    return section, []


def build_report(task_label, inputs, check_findings, jev_section, adv_findings, routing):
    """``check_findings`` come from run_deterministic (any kind); ``adv_findings``
    from the second look. Only deterministic findings fail the check."""
    findings = list(check_findings) + list(adv_findings)
    det_findings = [f for f in findings if f["kind"] == DETERMINISTIC]
    adv_all = [f for f in findings if f["kind"] == ADVISORY]
    det_verdict = "FLAG" if det_findings else "PASS"
    sources = []
    if det_findings:
        sources.append(DETERMINISTIC)
    if adv_all:
        sources.append(ADVISORY)
    if det_findings:
        exit_code = EXIT_FLAG
    elif adv_all:
        exit_code = EXIT_ADVISORY
    else:
        exit_code = EXIT_PASS
    return {
        "tool": "jev-preflight",
        "version": __version__,
        "task": task_label,
        "verdict": "FLAG" if sources else "PASS",
        "flag_sources": sources,
        "deterministic_verdict": det_verdict,
        "inputs": inputs,
        "findings": det_findings + adv_all,
        "second_look": jev_section,
        "routing": routing,
        "exit_code": exit_code,
    }


def render_text(r: dict) -> str:
    out = [f"jev-preflight {r['version']}  task: {r['task']}"]
    sl = r["second_look"]
    sl_word = sl["verdict"] if sl["status"] == "ran" else sl["status"]
    out.append(f"VERDICT: {r['verdict']}  (deterministic: {r['deterministic_verdict']}; "
               f"second look: {sl_word})")
    out.append(f"Inputs ({len(r['inputs'])} declared):")
    for i in r["inputs"]:
        out.append(f"  {i['status']:<14} {i['path']}" +
                   (f"  as={i['name']}" if i["name"] != os.path.basename(i["path"]) else ""))
    if r["findings"]:
        out.append("Findings:")
        for f in r["findings"]:
            out.append(f"  [{f['kind']}] {f['code']}: {f['message']}")
    else:
        out.append("Findings: none")
    if sl["status"] == "ran":
        out.append(f"Second look: model {sl['model']} ({sl['client']}) inputs_complete="
                   f"{sl['inputs_complete']:.2f} threshold={sl['threshold']:.2f} -> {sl['verdict']}"
                   + (" (advisory)" if sl["verdict"] == "FLAG" else ""))
    else:
        out.append(f"Second look: {sl['status']} ({sl['reason']})")
    rt = r["routing"]
    if rt is None:
        out.append("Routing: inert (fewer than 2 orchestrators configured)")
    elif rt.get("status") == "recommended":
        out.append(f"Routing: recommend '{rt['recommendation']}' "
                   f"(confidence {rt['confidence']}); logged to {rt['log_path']}")
    else:
        out.append(f"Routing: {rt.get('status')} ({rt.get('reason')})")
    out.append(f"Exit code: {r['exit_code']}")
    return "\n".join(out) + "\n"
