# jev-preflight

A preflight checker for the inputs of orchestrated agent tasks, packaged as an
agent skill (`SKILL.md`). Before a run starts it checks that every input the
task declares exists, is readable and matches its declared hash, and that the
declared set is complete against the task's own declarations. It also asks
Jev (a TypeSafe model for typed judgments) for an independent second look. An optional
module recommends which of your orchestrators should take the task.

- **Deterministic checks decide pass/fail.** Missing files, hash mismatches,
  malformed manifests, duplicate names and missing required inputs fail the
  check (exit code 1).
- **Advisory flags never veto.** A file the task text mentions but does not
  declare, and a low Jev score, are reported as advisory FLAGs for whoever runs
  the preflight. They get their own exit code (3) and never fail the check;
  `--advisory-exit-zero` makes them exit 0 instead.
- **Errors never pose as a FLAG.** Usage, config, output-write and internal
  errors exit 2.
- **Routing is opt-in.** With fewer than two orchestrators configured it does nothing.
- **Bring your own key.** The repo ships a `.env` holding a placeholder, not a
  key. Replace the placeholder with your own key; nothing fetches one for you.

## Install

Python 3 and the standard library only. There are no third-party dependencies.
Tested on Python 3.10.

```bash
git clone https://github.com/pingmurder/jev-preflight
cd jev-preflight
python3 -m jev_preflight --version
python3 -m unittest discover -s tests -t .     # offline, Jev stubbed
```

To use it as an agent skill, copy or clone the directory into your harness's
skills folder. `SKILL.md` is the entry point.

## Quick start

```bash
# Build a manifest block for the files a task will use (paths relative to the task dir)
python3 -m jev_preflight gen --base-dir examples/pass data/orders.csv scripts/rollup.py config/regions.json

# Check a task (the INPUTS block can live inside the task file)
python3 -m jev_preflight check examples/pass/task.md --no-jev
python3 -m jev_preflight check examples/flag/task.md --no-jev          # exit code 1
```

## Manifest format (`INPUTS v1`)

The manifest is a plain-text block, either inside the task description or in a
separate file passed with `--manifest`:

```text
INPUTS v1
- data/orders.csv md5=<32 hex chars>
- scripts/rollup.py sha256=<64 hex chars>
- vendor/v2/rollup.py md5=<32 hex chars> as=rollup-v2.py
END INPUTS
```

- One entry per line: `- <path> md5=<hex>` or `- <path> sha256=<hex>`, with an
  optional `as=<alias>`. Paths contain no spaces.
- Relative paths resolve against the directory of the file that holds the
  block. Override this with `--base-dir` or `manifest.base_dir` in config (a
  relative `base_dir` resolves against the config file's directory). Absolute
  paths are accepted. Reports always echo paths exactly as declared.
- Each entry has an **effective name**: its alias if given, otherwise its
  basename. Effective names must be unique. Two `rollup.py` files without
  aliases are a FLAG, because tools that stage inputs flat by name would
  silently overwrite one with the other.
- Blank lines and `#` comment lines inside the block are ignored. Any other
  line that does not match the grammar is a FLAG (`MANIFEST_MALFORMED`).

Two optional blocks carry the task's own completeness declarations:

```text
REQUIRES v1          names the work cannot run without (code it imports,
- rollup.py          runtime or config files). Each must match a declared
- regions.json       input by path, effective name or basename.
END REQUIRES

OUTPUTS v1           names the task writes. Mentions of these in the task
- rollup-report.csv  text are not treated as missing inputs.
END OUTPUTS
```

## What FLAGs, and exit codes

The verdict vocabulary is **PASS** or **FLAG**. The JSON verdict says where
each flag came from.

| Code | Kind | Condition |
|---|---|---|
| `MANIFEST_MISSING` | deterministic | no `INPUTS v1` ... `END INPUTS` block |
| `MANIFEST_MALFORMED` | deterministic | a line in a block does not match the grammar, or a block is unterminated |
| `MANIFEST_EMPTY` | deterministic | the INPUTS block declares nothing |
| `DUPLICATE_NAME` | deterministic | two entries share an effective name |
| `MISSING_FILE` / `NOT_A_FILE` / `UNREADABLE` | deterministic | the declared path is absent, a directory, or cannot be read |
| `HASH_MISMATCH` | deterministic | the file's digest differs from the declared one |
| `REQUIRED_UNDECLARED` | deterministic | a `REQUIRES` name matches no declared input |
| `REFERENCED_UNDECLARED` | advisory | the task text names a file that is not declared, not an output, and not ignored |
| `JEV_INPUTS_INCOMPLETE` | advisory | the Jev second look scored `inputs_complete` below the threshold |

Deterministic findings fail the check. Advisory findings are reported for the
user or agent running the preflight to look at; they never fail the check.

Reference scanning (heuristic): outside the manifest blocks, a backtick-quoted
path containing `/` and ending in an extension (`` `scripts/rollup.py` ``) counts
as a reference. So does any backtick-quoted token or bare word ending in one of
`completeness.reference_extensions`. Dotted identifiers such as `` `df.groupby` ``
are not references.
URLs are skipped. To silence a false positive, declare the file, list it under
`OUTPUTS`, or add a glob to `completeness.ignore_references`.

| Exit code | Meaning |
|---|---|
| `0` | PASS: no findings |
| `1` | FLAG with at least one deterministic finding (the check fails) |
| `2` | usage, config or internal error (unreadable task file, invalid config, `--json-out` not writable) |
| `3` | FLAG whose only source is `advisory` (the check does not fail; look at the findings, then proceed at your call) |

Exit code 3 is non-zero, so a shell or CI step that treats any non-zero code as
failure will stop on it. If advisory flags should not stop your pipeline, pass
`--advisory-exit-zero` (an advisory-only FLAG then exits `0`), or test for `1`
and `2` explicitly. The flag changes only the process exit code. The report
is the same with or without it: the verdict is still `FLAG`, and the report's
`exit_code` field and the text report's `Exit code:` line still say `3`. Exit
codes `0`, `1` and `2` are unchanged by the flag. Without the flag, the
process exits `3` as before.

If the second look cannot run (no key, the `.env` placeholder still in place,
network error, unusable response) it is reported as `skipped` with a reason.
That is not a FLAG and does not change the exit code. `--no-jev`, or
`jev.enabled: false`, reports it as `disabled`.

### JSON verdict

`--format json` prints it, and `--json-out FILE` writes it as well:

```json
{
  "tool": "jev-preflight",
  "version": "0.1.0",
  "task": "examples/flag/task.md",
  "verdict": "FLAG",
  "flag_sources": ["deterministic", "advisory"],
  "deterministic_verdict": "FLAG",
  "inputs": [{"name": "regions.json", "path": "config/regions.json", "algo": "md5", "status": "missing"}],
  "findings": [{"kind": "deterministic", "code": "MISSING_FILE", "input": "regions.json", "message": "..."}],
  "second_look": {"status": "ran", "verdict": "FLAG", "model": "jev-1.16.0", "inputs_complete": 0.21,
                  "threshold": 0.5, "confidence": null, "client": "replay", "reason": null},
  "routing": null,
  "exit_code": 1
}
```

(Trimmed. The full sample is in `examples/flag/expected-report.json`.)

## The Jev second look

The checker sends Jev one `noul` (truth-value) question, `inputs_complete`,
over the task text plus a summary of the declared inputs. If the value is below
`jev.inputs_complete_threshold` (default `0.5`), the report carries an advisory
FLAG. Suggested handling: re-derive the input list from the task's source of
record, fix any gap, re-run once, then proceed at your own call. A flag that
survives a careful re-derivation is not a reason to block the run.

Jev's score is a cheap prompt to look again. It does not prove anything about
completeness. Expect false flags, especially on tasks whose real inputs are
covered by broad grants (for example "read anything under this checkout")
rather than by file lists. The deterministic checks are the part you can rely
on.

## API key (bring your own)

Get your own key from the TypeSafe console: <https://console.typesafe.ai/keys>
(linked from TypeSafe's Quick Start, <https://docs.typesafe.ai/introduction/quickstart>).

The repo ships a `.env` at its root with a placeholder:

```text
TYPESAFE_API_KEY=replace-with-your-typesafe-api-key
```

Replace the placeholder with your key. The tool reads the key from that file
by default. While the placeholder is still there, no key is configured: the
deterministic checks run and the second look is reported as `skipped`.

- **Do not commit your real key.** The shipped `.env` is tracked by git (so it
  arrives with the clone), which means git will show your edit as a change.
  Run `git update-index --skip-worktree .env` after editing it, or leave the
  placeholder in place and use one of the options below.
- An environment variable that is already set wins over the file:
  `export TYPESAFE_API_KEY=...` (a placeholder value there also counts as no key).
- To read a different file, pass `--env-file path/to/file` or set
  `jev.env_file` (a relative `jev.env_file` resolves against the config file's
  directory). Other `.env` / `*.env` files stay ignored by `.gitignore`.
- Only the configured variable (`jev.api_key_env`) is read from the file, and
  the process environment is not modified.

The key is sent only to the configured `jev.endpoint`, which must be `https`.
It is never printed or logged. The shipped `.env` holds only the placeholder,
and the tests never use a real key or the network.

## Configuration

JSON, passed with `--config`. Every key is optional. Defaults are shown in
`config.example.json`.

| Key | Default | Meaning |
|---|---|---|
| `manifest.format` | `"inputs-v1"` | the only bundled format; convert other conventions to it |
| `manifest.base_dir` | `null` | base for relative paths; `null` = the manifest file's directory |
| `completeness.reference_extensions` | common code/data/config extensions | bare words with these extensions count as file references |
| `completeness.ignore_references` | `[]` | glob patterns that are never flagged as undeclared |
| `jev.enabled` | `true` | `false` disables the second look and routing calls |
| `jev.endpoint` | `"https://api.typesafe.ai/v1/systemone"` | full request URL, POSTed to as-is (no path is appended); must be `https`. See *Wire format* below |
| `jev.model` | `"jev-1.16.0"` | pinned model; change it deliberately, not by alias |
| `jev.api_key_env` | `"TYPESAFE_API_KEY"` | environment variable holding the key |
| `jev.env_file` | `null` | `.env` file the key is read from; `null` = the `.env` at the repo root |
| `jev.timeout_seconds` | `30` | HTTP timeout |
| `jev.inputs_complete_threshold` | `0.5` | advisory FLAG when `inputs_complete` is below this |
| `routing.orchestrators` | `[]` | list of `{"name": ..., "notes": ...}`; routing activates at 2+ |
| `routing.log_path` | `"jev-preflight-routing.jsonl"` | JSON-lines log, relative to the config file (`--routing-log` overrides) |

## Optional routing

If `routing.orchestrators` lists two or more entries, each with a unique
`name` and non-empty `notes` describing its role or capabilities, the checker
also asks Jev one `choice` question: which orchestrator fits this task, given
the task text and input summary? The options are the names, and each option's
criteria are its notes.

- The report shows the recommendation and Jev's confidence. One JSON line is
  appended to the routing log: timestamp, task, model, recommendation,
  confidence, per-option probabilities, and a rationale.
- Jev returns numbers, not reasons. The rationale is assembled by this tool
  from Jev's confidence plus the chosen orchestrator's configured notes.
- It is a recommendation. Nothing is dispatched.
- With zero or one orchestrator configured the module is inert: no Jev
  routing call, no log file, and no error, even if the single entry is
  incomplete.
- With two or more entries, a missing name or notes field, or a duplicate
  name, is a config error (exit code 2).
- If the routing log cannot be written, routing is reported as `skipped` with a
  reason. The check verdict is unaffected.
- Routing runs regardless of the PASS/FLAG verdict. It is independent of the
  checks.

## Wire format (verified against the TypeSafe API reference)

The request and response mapping follows the TypeSafe API reference
(docs.typesafe.ai, verified 2026-09-21). It was checked against that
documentation only: no live call was made to confirm it, and the tests never
touch the network.

```text
POST https://api.typesafe.ai/v1/systemone      (jev.endpoint, used as-is)
Authorization: Bearer <your key>
Content-Type: application/json

{"state": "<task text + input summary>", "model": "jev-1.16.0",
 "questions": {"<id>": {...}, ...}}
```

| Question | Sent | Answer read back |
|---|---|---|
| `noul` (truth value) | `{"type": "noul", "instructions": ...}` | `noul` (0-1). Noul answers carry no `confidence` field |
| `choice` (pick one) | `{"type": "choice", "instructions": ..., "criteria": {"<option>": "<description>", ...}}` (up to 255 options) | `choice`, `confidence`, `probabilities` |
| `score` (rubric) | `{"type": "score", "instructions": ..., "criteria": ["<lowest>", ..., "<highest>"]}` | `score` (index into `criteria` as a float: 0 to `len(criteria) - 1`, anything outside is unusable), `confidence`, `legend`, `probabilities` |

The response is `{"model": ..., "answers": {"<id>": {...}}, "usage": {...}}`.
Only `answers` is read. A response that is not a JSON object, has no `answers`
object, lacks an answer for a question asked, or carries an answer of the wrong
type or with an unusable value makes that call `skipped` with a reason. It is
never a FLAG and never a crash. The second look uses one `noul` question, so
`second_look.confidence` in the JSON verdict is always `null`; the key is kept
so the verdict shape stays stable. Routing uses one `choice` question.

`jev.endpoint` is the full URL, not a base URL: whatever you set is POSTed to
unchanged. The model is pinned (`jev-1.16.0`) rather than an alias such as
`jev-latest`, so results do not shift under you. All of the wire knowledge
lives in `jev_preflight/jev_client.py` (`to_wire_request` and
`from_wire_response`).

## Offline demo (replayed answers)

`--jev-replay FILE` answers Jev questions from a JSON file
(`{"answers": {"<question id>": {...}}}`) and makes no network call. The
examples ship stub answer files. Their numbers are invented for the demo and
were not produced by Jev.

```bash
python3 -m jev_preflight check examples/pass/task.md --jev-replay examples/pass/jev-answers.json
python3 -m jev_preflight check examples/flag/task.md --jev-replay examples/flag/jev-answers.json
python3 -m jev_preflight check examples/pass/task.md --jev-replay examples/flag/jev-answers.json  # advisory only: exit code 3
python3 -m jev_preflight check examples/pass/task.md --jev-replay examples/flag/jev-answers.json \
    --advisory-exit-zero  # same advisory FLAG, exit code 0
python3 -m jev_preflight check examples/pass/task.md --config examples/routing/config.json \
    --jev-replay examples/routing/jev-answers.json --routing-log routing-log.jsonl
```

See `examples/README.md` for what each case shows and its expected output.

## Layout

```text
SKILL.md                 agent-skill entry point
.env                     placeholder API key; replace it with yours, do not commit it
jev_preflight/           checker, manifest parser, Jev client, routing, CLI
tests/                   offline unittest suite (Jev stubbed)
examples/                pass / flag / routing worked examples with expected output
config.example.json      documented default config
```

## License

MIT. See `LICENSE`.
