---
name: jev-preflight
description: Preflight-check the declared inputs of an orchestrated agent task before it runs - files exist and are readable, declared hashes match, the input set is complete against the task's own declarations - plus an advisory Jev second look and optional routing across two or more orchestrators. Use before handing a task with a file manifest to an agent or orchestrator.
---

# jev-preflight

Catch under-declared or stale task inputs before a run starts, not hours into it.

## When to use

- You are about to hand a task to an agent or orchestrator, and the task declares
  its input files in a manifest (the bundled `INPUTS v1` format, or your own
  convention converted to it).
- You want a fast, mechanical answer to "is everything this task needs actually
  here, unchanged, and declared?", plus an independent second opinion from Jev.
- Optionally: you run two or more orchestrators and want a logged recommendation
  for which one should take the task.

Do not use it to judge the quality of the work, to grade outputs, or as a
security control. It checks inputs only.

## Workflow

1. Make sure the task file carries an `INPUTS v1` block, or have a separate
   manifest file. To build one from the files you intend to declare:
   `python3 -m jev_preflight gen --base-dir <task dir> <rel path> [<rel path>::<alias> ...]`
2. Optionally add a `REQUIRES v1` block (names the work cannot run without) and
   an `OUTPUTS v1` block (names the task will write, so mentions of them in the
   task text are not treated as missing inputs).
3. Run the check:
   `python3 -m jev_preflight check <task file> [--config <config.json>] [--format json] [--json-out <file>] [--advisory-exit-zero]`
4. Read the verdict:
   - `PASS`: proceed.
   - `FLAG` with `flag_sources` containing `deterministic` (exit code 1): fix the
     listed findings (missing file, hash mismatch, missing required input, ...)
     and re-run. Do not start the run on a deterministic FLAG.
   - `FLAG` with only `advisory` (exit code 3): the task text mentions a file
     that is not declared (`REFERENCED_UNDECLARED`), or Jev thinks the input set
     looks incomplete (`JEV_INPUTS_INCOMPLETE`). Re-derive the inputs from the
     task's source of record, fix any gap you find, re-run once, then proceed at
     the operator's call. Advisory flags never block a run.
5. If routing is configured (2+ orchestrators), the report and the routing log
   carry a recommended orchestrator with Jev's confidence. It is a
   recommendation; the operator or orchestrator decides.

## Config

- API key: replace the placeholder in the shipped `.env` at the skill root
  (`TYPESAFE_API_KEY=...`) with your own key from <https://console.typesafe.ai/keys>.
  An already-set `TYPESAFE_API_KEY` environment variable wins over the file;
  `--env-file` or `jev.env_file` points at a different file. Never commit or
  share a real key. Without a key (or with the placeholder still in place) the
  deterministic checks still run and the second look is reported as `skipped`.
- Config file: JSON, every key optional. See `config.example.json` and the
  README for each field: manifest base directory, reference-scan settings,
  Jev endpoint / model pin (`jev-1.16.0` by default) / threshold, and
  `routing.orchestrators` (each `{"name": ..., "notes": ...}`).
- Routing is inert with 0 or 1 orchestrators: no Jev routing call, no log, no
  error.

## Exit codes

`0` PASS - `1` deterministic FLAG (fails) - `2` usage, config or internal
error - `3` advisory-only FLAG (does not fail). With `--advisory-exit-zero`
an advisory-only FLAG exits `0` instead of `3`; the report (verdict, findings,
and its recorded `exit_code` of 3) is unchanged.
