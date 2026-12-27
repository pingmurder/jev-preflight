# Examples

All three cases use the same invented task (a toy per-region order rollup).
Run them from the repository root. The Jev answers are replayed from the
`jev-answers.json` stub files, so no network call or API key is needed. **The
Jev numbers in these files and in the expected outputs are invented for the
demo. They were not produced by a live Jev call.**

| Case | Command | Expected |
|---|---|---|
| PASS | `python3 -m jev_preflight check examples/pass/task.md --jev-replay examples/pass/jev-answers.json` | `expected-report.txt` / `.json`, exit 0 |
| FLAG (missing input) | `python3 -m jev_preflight check examples/flag/task.md --jev-replay examples/flag/jev-answers.json` | `config/regions.json` is declared but absent; exit 1 |
| Advisory only | `python3 -m jev_preflight check examples/pass/task.md --jev-replay examples/flag/jev-answers.json` | all inputs present, but the replayed Jev score is low; advisory FLAG, exit 3 |
| Routing (two orchestrators) | `python3 -m jev_preflight check examples/pass/task.md --config examples/routing/config.json --jev-replay examples/routing/jev-answers.json --routing-log routing-log.jsonl` | recommends `data-runner`; one line appended to the log; see `sample-routing-log.jsonl` |

- `pass/task.md` is the sample task manifest. It shows the `INPUTS v1`,
  `REQUIRES v1` and `OUTPUTS v1` blocks inside a task description.
- In `flag/`, the region config was deliberately left out of the example
  directory, so the manifest declares a file that does not exist.
- `routing/config.json` configures two dummy orchestrators. Delete one and
  re-run: routing goes inert, with no routing call and no log line.
