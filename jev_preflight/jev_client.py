"""Thin client for Jev (TypeSafe) structured judgments.

The API key is read from the environment (default variable TYPESAFE_API_KEY)
or, if that is unset, from a .env file: by default the one shipped at the
jev-preflight root, which holds a placeholder until the user replaces it. The
placeholder counts as no key. The key is never logged, printed, or written
anywhere.

WIRE FORMAT: verified against the TypeSafe API reference (docs.typesafe.ai,
verified 2026-09-21). No live call was made to confirm it. The whole HTTP
shape is isolated in ``to_wire_request`` and ``from_wire_response``:

  POST <jev.endpoint>   (the full URL, used as-is; default
                         https://api.typesafe.ai/v1/systemone)
  Authorization: Bearer <key>
  Content-Type: application/json
  body: {"state": "...", "model": "...", "questions": {"<id>": {...}}}

Every question carries ``type`` and ``instructions``. Per type, what is
sent beyond that and what is read back:
  - noul: nothing more. Read back: ``noul`` in 0..1; it has no confidence.
  - choice: ``criteria``, an object mapping each option key to its
    description (up to 255). Read back: ``choice``, ``confidence``,
    ``probabilities``.
  - score: ``criteria``, an ordered list from lowest to highest. Read back:
    ``score`` (an index into ``criteria``, as a float, so 0 to
    len(criteria) - 1 inclusive), ``confidence``, ``legend``,
    ``probabilities``. A score outside that range is rejected.

  response: {"model": "...", "answers": {"<id>": {...}}, "usage": {...}}
"""

import json
import math
import os
import urllib.error
import urllib.parse
import urllib.request
from typing import Callable, Dict, Optional

# The full request URL. It is used as-is; no path is appended.
DEFAULT_ENDPOINT = "https://api.typesafe.ai/v1/systemone"
DEFAULT_MODEL = "jev-1.16.0"
DEFAULT_KEY_ENV = "TYPESAFE_API_KEY"
# The value shipped in the root .env. It counts as "no key configured".
PLACEHOLDER_KEY = "replace-with-your-typesafe-api-key"
# The shipped .env at the jev-preflight root (next to SKILL.md).
DEFAULT_ENV_FILE = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), ".env")


class JevUnavailable(Exception):
    """No usable client (for example, no API key). The second look is skipped."""


class JevError(Exception):
    """A call was attempted and failed. The second look is skipped."""


# ---------------------------------------------------------------------------
# Wire mapping (the ONLY place that knows the HTTP shape)
# ---------------------------------------------------------------------------

MAX_CHOICE_OPTIONS = 255


def _wire_question(qid: str, q: dict) -> dict:
    """One question in the documented wire shape. Only documented fields are
    sent. Raises JevError for a question this client cannot express."""
    if not isinstance(q, dict):
        raise JevError(f"question '{qid}' is not an object")
    qtype = q.get("type")
    instructions = q.get("instructions")
    if not isinstance(instructions, str) or not instructions.strip():
        raise JevError(f"question '{qid}' needs non-empty instructions")
    if qtype == "noul":
        return {"type": "noul", "instructions": instructions}
    criteria = q.get("criteria")
    if qtype == "choice":
        if (not isinstance(criteria, dict) or not criteria
                or len(criteria) > MAX_CHOICE_OPTIONS
                or not all(isinstance(k, str) and isinstance(v, str)
                           for k, v in criteria.items())):
            raise JevError(f"choice question '{qid}' needs 1-{MAX_CHOICE_OPTIONS} "
                           f"criteria (option key -> description)")
        return {"type": "choice", "instructions": instructions, "criteria": dict(criteria)}
    if qtype == "score":
        if (not isinstance(criteria, list) or not criteria
                or not all(isinstance(c, str) for c in criteria)):
            raise JevError(f"score question '{qid}' needs an ordered list of criteria")
        return {"type": "score", "instructions": instructions, "criteria": list(criteria)}
    raise JevError(f"question '{qid}' has unsupported type {qtype!r}")


def to_wire_request(endpoint: str, model: str, state: str, questions: Dict[str, dict],
                    api_key: str):
    """Map a request to (url, headers, body_bytes) for ``POST url``.

    ``endpoint`` is the full request URL and is used as-is. ``questions`` maps a
    question id to a noul, choice or score question in the documented shape:
      {"id": {"type": "noul", "instructions": "..."}}
      {"id": {"type": "choice", "instructions": "...", "criteria": {"key": "description"}}}
      {"id": {"type": "score", "instructions": "...", "criteria": ["low", "...", "high"]}}
    """
    if not isinstance(questions, dict) or not questions:
        raise JevError("at least one question is required")
    wire_questions = {qid: _wire_question(qid, q) for qid, q in questions.items()}
    headers = {
        "Authorization": "Bearer " + api_key,
        "Content-Type": "application/json",
    }
    body = {"state": state, "model": model, "questions": wire_questions}
    return endpoint, headers, json.dumps(body).encode("utf-8")


def _number(value, lo=None, hi=None):
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    value = float(value)
    if not math.isfinite(value) or (lo is not None and value < lo) or (hi is not None and value > hi):
        return None
    return value


def _optional_number(ans: dict, field: str, qid: str, lo=None, hi=None):
    if ans.get(field) is None:
        return None
    value = _number(ans[field], lo, hi)
    if value is None:
        raise JevError(f"answer '{qid}' has an unusable '{field}'")
    return value


def _optional_object(ans: dict, field: str, qid: str):
    value = ans.get(field)
    if value is not None and not isinstance(value, dict):
        raise JevError(f"answer '{qid}' has an unusable '{field}'")
    return value


def _score_max(qid: str, q) -> float:
    """Largest valid score for a score question: the last index of its
    ``criteria`` list. Raises JevError when the criteria are not available,
    so a score is never accepted without an upper bound."""
    criteria = q.get("criteria") if isinstance(q, dict) else None
    if not isinstance(criteria, list) or not criteria:
        raise JevError(f"score question '{qid}' has no criteria list to bound the answer")
    return float(len(criteria) - 1)


def _parse_answer(qid: str, qtype: str, ans, q=None) -> dict:
    if not isinstance(ans, dict):
        raise JevError(f"response has no answer for '{qid}'")
    if ans.get("type") is not None and ans.get("type") != qtype:
        raise JevError(f"answer '{qid}' has type {ans.get('type')!r}, expected {qtype!r}")
    if qtype == "noul":
        value = _number(ans.get("noul"), 0.0, 1.0)
        if value is None:
            raise JevError(f"answer '{qid}' has no usable 'noul' value")
        return {"type": "noul", "noul": value}
    if qtype == "choice":
        choice = ans.get("choice")
        if not isinstance(choice, str) or not choice:
            raise JevError(f"answer '{qid}' has no usable 'choice'")
        return {"type": "choice", "choice": choice,
                "confidence": _optional_number(ans, "confidence", qid, 0.0, 1.0),
                "probabilities": _optional_object(ans, "probabilities", qid)}
    if qtype == "score":
        hi = _score_max(qid, q)
        value = _number(ans.get("score"), 0.0, hi)
        if value is None:
            raise JevError(f"answer '{qid}' has no usable 'score' (expected 0 to {hi:g})")
        return {"type": "score", "score": value,
                "confidence": _optional_number(ans, "confidence", qid, 0.0, 1.0),
                "legend": _optional_object(ans, "legend", qid),
                "probabilities": _optional_object(ans, "probabilities", qid)}
    raise JevError(f"question '{qid}' has unsupported type {qtype!r}")


def from_wire_response(obj, questions: Optional[Dict[str, dict]] = None) -> Dict[str, dict]:
    """Map a response object ``{"model", "answers", "usage"}`` to
    {question_id: answer_dict}. Only ``answers`` is required.

    With ``questions``, every asked question must have a well-formed answer of
    its type; each answer is reduced to its documented fields (a noul answer
    carries only ``noul``). A score must lie between 0 and the last index of
    the question's ``criteria``; a score question without a criteria list
    cannot be bounded and is rejected. Anything else raises JevError, which
    callers report as a skipped second look, never as a FLAG.

    Without ``questions`` the answers are returned as-is, unvalidated (no
    per-type checks, so no score bound either); they are validated when a
    client later parses them against the questions it asked."""
    if not isinstance(obj, dict):
        raise JevError("response is not a JSON object")
    answers = obj.get("answers")
    if not isinstance(answers, dict):
        raise JevError("response has no 'answers' object")
    if questions is None:
        return answers
    return {qid: _parse_answer(qid, (q or {}).get("type") if isinstance(q, dict) else None,
                               answers.get(qid), q)
            for qid, q in questions.items()}


# ---------------------------------------------------------------------------
# Key handling
# ---------------------------------------------------------------------------

def is_placeholder(value: Optional[str]) -> bool:
    return bool(value) and value.strip() == PLACEHOLDER_KEY


def read_env_file_value(path: str, var: str) -> Optional[str]:
    """Read one VAR=value line from a .env file. Nothing else is read into the
    process, and os.environ is not modified."""
    try:
        with open(path, "r", encoding="utf-8") as fh:
            for raw in fh:
                line = raw.strip()
                if not line or line.startswith("#"):
                    continue
                if line.startswith("export "):
                    line = line[len("export "):].lstrip()
                k, sep, v = line.partition("=")
                if sep and k.strip() == var:
                    v = v.strip()
                    if len(v) >= 2 and v[0] == v[-1] and v[0] in "'\"":
                        v = v[1:-1]
                    return v or None
    except OSError:
        return None
    return None


def resolve_api_key(var: str = DEFAULT_KEY_ENV, env_file: Optional[str] = None) -> Optional[str]:
    """Return the configured key, or None. A non-empty environment variable
    wins; otherwise the .env file (``env_file``, or the shipped root .env) is
    read. The shipped placeholder value counts as no key, wherever it is found."""
    val = os.environ.get(var)
    if val and not is_placeholder(val):
        return val
    val = read_env_file_value(env_file or DEFAULT_ENV_FILE, var)
    if val and not is_placeholder(val):
        return val
    return None


# ---------------------------------------------------------------------------
# Clients
# ---------------------------------------------------------------------------

Transport = Callable[[str, Dict[str, str], bytes, float], dict]


def _urllib_transport(url: str, headers: Dict[str, str], body: bytes, timeout: float) -> dict:
    req = urllib.request.Request(url, data=body, headers=headers, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        raise JevError(f"HTTP {exc.code}") from None
    except (urllib.error.URLError, OSError, ValueError) as exc:
        raise JevError(type(exc).__name__) from None


class JevClient:
    """Live client. ``transport`` is injectable so tests never touch the network."""

    kind = "live"

    def __init__(self, api_key: str, endpoint: str = DEFAULT_ENDPOINT,
                 model: str = DEFAULT_MODEL, timeout: float = 30.0,
                 transport: Optional[Transport] = None):
        if not api_key:
            raise JevUnavailable("no API key")
        scheme = urllib.parse.urlparse(endpoint).scheme
        if scheme != "https":
            raise JevUnavailable("endpoint must use https")
        self._api_key = api_key
        self.endpoint = endpoint
        self.model = model
        self.timeout = timeout
        self._transport = transport or _urllib_transport

    def __repr__(self):  # never include the key
        return f"JevClient(endpoint={self.endpoint!r}, model={self.model!r})"

    @classmethod
    def from_config(cls, jev_cfg: dict, env_file: Optional[str] = None,
                    transport: Optional[Transport] = None) -> "JevClient":
        var = jev_cfg.get("api_key_env") or DEFAULT_KEY_ENV
        key = resolve_api_key(var, env_file or jev_cfg.get("env_file"))
        if not key:
            raise JevUnavailable(f"{var} is not set (or still the .env placeholder)")
        return cls(key, jev_cfg.get("endpoint") or DEFAULT_ENDPOINT,
                   jev_cfg.get("model") or DEFAULT_MODEL,
                   float(jev_cfg.get("timeout_seconds") or 30), transport)

    def ask(self, state: str, questions: Dict[str, dict]) -> Dict[str, dict]:
        url, headers, body = to_wire_request(self.endpoint, self.model, state,
                                             questions, self._api_key)
        obj = self._transport(url, headers, body, self.timeout)
        return from_wire_response(obj, questions)


class ReplayClient:
    """Offline client that returns canned answers from a JSON file or dict in
    the response shape {"answers": {"<question id>": {...}}} (``model`` and
    ``usage`` are optional). Answers are parsed exactly like a live response.
    For demos and tests; makes no calls."""

    kind = "replay"

    def __init__(self, answers: Dict[str, dict], model: str = DEFAULT_MODEL):
        self._answers = answers
        self.model = model
        self.calls = []

    @classmethod
    def from_file(cls, path: str, model: str = DEFAULT_MODEL) -> "ReplayClient":
        with open(path, "r", encoding="utf-8") as fh:
            obj = json.load(fh)
        return cls(from_wire_response(obj), model)

    def ask(self, state: str, questions: Dict[str, dict]) -> Dict[str, dict]:
        self.calls.append((state, questions))
        return from_wire_response({"answers": self._answers}, questions)
