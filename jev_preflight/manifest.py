"""Parse the INPUTS v1 manifest format (plus optional REQUIRES / OUTPUTS blocks).

Grammar (one block per file; blank lines and lines starting with '#' inside a
block are ignored):

    INPUTS v1
    - <path> md5=<32 hex> [as=<alias>]
    - <path> sha256=<64 hex> [as=<alias>]
    END INPUTS

    REQUIRES v1          (optional: names the work depends on)
    - <name>
    END REQUIRES

    OUTPUTS v1           (optional: names the work will write)
    - <name>
    END OUTPUTS

A block may sit inside a larger document (for example a task description),
so a task file can carry its own manifest.
"""

import os
import re
from dataclasses import dataclass, field
from typing import Dict, List, Optional

_HASH_LEN = {"md5": 32, "sha256": 64}

_ENTRY_RE = re.compile(
    r"^-\s+(?P<path>\S+)\s+(?P<algo>md5|sha256)=(?P<digest>[0-9a-fA-F]+)"
    r"(?:\s+as=(?P<alias>\S+))?\s*$"
)
_NAME_RE = re.compile(r"^-\s+(?P<name>\S+)\s*$")


class ManifestError(Exception):
    """Raised for a manifest that cannot be parsed at all."""


@dataclass
class Entry:
    path: str          # exactly as declared
    algo: str          # "md5" or "sha256"
    digest: str        # lowercase hex
    alias: Optional[str] = None
    line: int = 0

    @property
    def name(self) -> str:
        """Effective name: the alias if given, else the basename."""
        return self.alias or os.path.basename(self.path.rstrip("/"))


@dataclass
class Manifest:
    entries: List[Entry] = field(default_factory=list)
    requires: List[str] = field(default_factory=list)
    outputs: List[str] = field(default_factory=list)
    problems: List[str] = field(default_factory=list)  # malformed lines
    found: bool = False                                # INPUTS block present
    block_spans: List[tuple] = field(default_factory=list)  # (start, end) line idx


def _find_block(lines, opener, closer):
    """Return (start_idx, end_idx) of the first block, or None."""
    for i, raw in enumerate(lines):
        if raw.strip() == opener:
            for j in range(i + 1, len(lines)):
                if lines[j].strip() == closer:
                    return i, j
            return i, None
    return None


def parse(text: str) -> Manifest:
    lines = text.splitlines()
    m = Manifest()

    span = _find_block(lines, "INPUTS v1", "END INPUTS")
    if span is not None:
        start, end = span
        if end is None:
            m.problems.append(f"line {start + 1}: 'INPUTS v1' has no matching 'END INPUTS'")
            end = len(lines)
        else:
            m.block_spans.append((start, end))
        m.found = True
        for idx in range(start + 1, end):
            raw = lines[idx].strip()
            if not raw or raw.startswith("#"):
                continue
            mt = _ENTRY_RE.match(raw)
            if not mt:
                m.problems.append(f"line {idx + 1}: not a valid INPUTS entry: {raw!r}")
                continue
            algo = mt.group("algo")
            digest = mt.group("digest").lower()
            if len(digest) != _HASH_LEN[algo]:
                m.problems.append(
                    f"line {idx + 1}: {algo} digest must be {_HASH_LEN[algo]} hex characters"
                )
                continue
            m.entries.append(Entry(mt.group("path"), algo, digest, mt.group("alias"), idx + 1))

    for opener, closer, target in (
        ("REQUIRES v1", "END REQUIRES", m.requires),
        ("OUTPUTS v1", "END OUTPUTS", m.outputs),
    ):
        span = _find_block(lines, opener, closer)
        if span is None:
            continue
        start, end = span
        if end is None:
            m.problems.append(f"line {start + 1}: '{opener}' has no matching '{closer}'")
            end = len(lines)
        else:
            m.block_spans.append((start, end))
        for idx in range(start + 1, end):
            raw = lines[idx].strip()
            if not raw or raw.startswith("#"):
                continue
            mt = _NAME_RE.match(raw)
            if not mt:
                m.problems.append(f"line {idx + 1}: not a valid {opener.split()[0]} entry: {raw!r}")
                continue
            target.append(mt.group("name"))
    return m


def text_outside_blocks(text: str, manifest: Manifest) -> str:
    """The document text with manifest blocks removed (used for reference scanning)."""
    lines = text.splitlines()
    skip = set()
    for start, end in manifest.block_spans:
        skip.update(range(start, end + 1))
    return "\n".join(l for i, l in enumerate(lines) if i not in skip)


def duplicate_names(entries: List[Entry]) -> Dict[str, List[Entry]]:
    seen: Dict[str, List[Entry]] = {}
    for e in entries:
        seen.setdefault(e.name, []).append(e)
    return {k: v for k, v in seen.items() if len(v) > 1}
