"""Optional orchestrator routing.

Inert unless two or more orchestrators are configured: with zero or one,
``route`` returns None without calling Jev, without writing a log and without
raising. With two or more, one Jev Choice question picks an orchestrator and
the recommendation is appended to a JSON-lines routing log.

Jev returns a choice, a confidence and per-option probabilities, not reasons.
The logged rationale is assembled from those numbers plus the configured role
notes of the chosen orchestrator; it is not prose written by Jev.
"""

import datetime
import json
from typing import Optional

from .jev_client import JevError, JevUnavailable


class RoutingConfigError(Exception):
    pass


def active_orchestrators(routing_cfg: Optional[dict]):
    orch = (routing_cfg or {}).get("orchestrators") or []
    if not isinstance(orch, list) or len(orch) < 2:
        return None
    names = []
    for i, o in enumerate(orch):
        if not isinstance(o, dict) or not str(o.get("name") or "").strip():
            raise RoutingConfigError(f"routing.orchestrators[{i}] needs a non-empty 'name'")
        if not str(o.get("notes") or "").strip():
            raise RoutingConfigError(f"routing.orchestrators[{i}] needs non-empty 'notes'")
        names.append(o["name"])
    if len(set(names)) != len(names):
        raise RoutingConfigError("routing.orchestrators names must be unique")
    return orch


def build_question(orchestrators):
    return {
        "route": {
            "type": "choice",
            "instructions": "Which orchestrator is the best fit to run this task?",
            "criteria": {o["name"]: o["notes"] for o in orchestrators},
        }
    }


def route(task_label, task_text, summary, routing_cfg, client, log_path,
          unavailable_reason=None, now=None):
    orchestrators = active_orchestrators(routing_cfg)
    if orchestrators is None:
        return None
    result = {"status": "skipped", "recommendation": None, "confidence": None,
              "probabilities": None, "rationale": None, "log_path": None,
              "candidates": [o["name"] for o in orchestrators], "reason": None}
    if client is None:
        result["reason"] = unavailable_reason or "Jev client not configured"
        return result
    state = "TASK:\n" + task_text.strip() + "\n\n" + summary
    try:
        ans = client.ask(state, build_question(orchestrators))["route"]
        choice = ans["choice"]
    except (JevError, JevUnavailable) as exc:
        result["reason"] = f"Jev call failed: {exc}"
        return result
    except (KeyError, TypeError):
        result["reason"] = "Jev response had no usable route choice"
        return result
    by_name = {o["name"]: o for o in orchestrators}
    if not isinstance(choice, str) or choice not in by_name:
        result["reason"] = "Jev returned a choice that is not a configured orchestrator"
        return result
    conf = ans.get("confidence")
    probs = ans.get("probabilities")
    conf_txt = f"{conf:.2f}" if isinstance(conf, (int, float)) else "n/a"
    rationale = (f"Jev Choice selected '{choice}' with confidence {conf_txt} over "
                 f"{len(orchestrators)} candidates. Configured role notes for "
                 f"'{choice}': {by_name[choice]['notes']}")
    stamp = (now or datetime.datetime.now(datetime.timezone.utc)).isoformat(timespec="seconds")
    entry = {"timestamp": stamp, "task": task_label, "model": getattr(client, "model", None),
             "client": getattr(client, "kind", None), "recommendation": choice,
             "confidence": conf, "probabilities": probs, "rationale": rationale}
    try:
        with open(log_path["resolved"], "a", encoding="utf-8") as fh:
            fh.write(json.dumps(entry, sort_keys=True) + "\n")
    except OSError as exc:
        result["reason"] = f"routing log not writable ({type(exc).__name__}): {log_path['label']}"
        return result
    result.update(status="recommended", recommendation=choice, confidence=conf,
                  probabilities=probs, rationale=rationale, log_path=log_path["label"])
    return result
