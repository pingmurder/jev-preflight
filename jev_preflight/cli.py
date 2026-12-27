"""Command line: python -m jev_preflight {check,gen} ..."""

import argparse
import hashlib
import json
import os
import sys

from . import __version__
from . import checker
from . import config as cfgmod
from . import routing
from .jev_client import JevClient, JevError, JevUnavailable, ReplayClient

EXIT_PASS = checker.EXIT_PASS          # 0: PASS
EXIT_FLAG = checker.EXIT_FLAG          # 1: deterministic FLAG
EXIT_USAGE = 2                         # 2: usage, config or internal error
EXIT_ADVISORY = checker.EXIT_ADVISORY  # 3: advisory-only FLAG (not a failure)


def _read(path):
    with open(path, "r", encoding="utf-8") as fh:
        return fh.read()


def _make_client(args, cfg, cfg_dir=None):
    jev_cfg = cfg["jev"]
    if args.no_jev or not jev_cfg.get("enabled", True):
        return None, "disabled"
    if args.jev_replay:
        try:
            return ReplayClient.from_file(args.jev_replay, jev_cfg.get("model")), None
        except (OSError, ValueError, JevError) as exc:
            return None, f"replay file unusable: {type(exc).__name__}"
    try:
        env_file = args.env_file or cfgmod.resolve_relative(jev_cfg.get("env_file"), cfg_dir)
        return JevClient.from_config(jev_cfg, env_file=env_file), None
    except JevUnavailable as exc:
        return None, str(exc)


def cmd_check(args):
    try:
        cfg, cfg_dir = cfgmod.load(args.config)
    except cfgmod.ConfigError as exc:
        print(f"jev-preflight: config error: {exc}", file=sys.stderr)
        return EXIT_USAGE
    try:
        task_text = _read(args.task)
        manifest_path = args.manifest or args.task
        manifest_text = task_text if manifest_path == args.task else _read(manifest_path)
    except (OSError, UnicodeDecodeError) as exc:
        print(f"jev-preflight: cannot read task/manifest: {type(exc).__name__}", file=sys.stderr)
        return EXIT_USAGE

    base_dir = args.base_dir
    if base_dir is None:
        base_dir = cfgmod.resolve_relative(cfg["manifest"].get("base_dir"), cfg_dir)
    if base_dir is None:
        base_dir = os.path.dirname(os.path.abspath(manifest_path))

    try:
        orch_active = routing.active_orchestrators(cfg.get("routing"))
    except routing.RoutingConfigError as exc:
        print(f"jev-preflight: config error: {exc}", file=sys.stderr)
        return EXIT_USAGE

    inputs, det, m = checker.run_deterministic(
        task_text, manifest_text, base_dir, cfg["completeness"],
        separate_manifest=bool(args.manifest) and args.manifest != args.task)

    client, why = _make_client(args, cfg, cfg_dir)
    jev_section, adv = checker.second_look(client, task_text, m, cfg["jev"], why)

    route_result = None
    if orch_active is not None:
        label = args.routing_log or cfg["routing"].get("log_path") or "jev-preflight-routing.jsonl"
        resolved = label if args.routing_log else cfgmod.resolve_relative(label, cfg_dir)
        route_result = routing.route(args.task, task_text, checker.input_summary(m),
                                     cfg["routing"], client,
                                     {"label": label, "resolved": resolved}, why)

    report = checker.build_report(args.task, inputs, det, jev_section, adv, route_result)
    if args.json_out:
        try:
            with open(args.json_out, "w", encoding="utf-8") as fh:
                json.dump(report, fh, indent=2, sort_keys=True)
                fh.write("\n")
        except OSError as exc:
            print(f"jev-preflight: cannot write --json-out: {type(exc).__name__}", file=sys.stderr)
            return EXIT_USAGE
    if args.format == "json":
        sys.stdout.write(json.dumps(report, indent=2, sort_keys=True) + "\n")
    else:
        sys.stdout.write(checker.render_text(report))
    if args.advisory_exit_zero and report["exit_code"] == EXIT_ADVISORY:
        # Opt-out: an advisory-only FLAG exits 0. The report itself is
        # unchanged (it still records exit_code 3); only the process exit differs.
        return EXIT_PASS
    return report["exit_code"]


def cmd_gen(args):
    """Print an INPUTS v1 block for the given paths (path or path::alias)."""
    from .manifest import Entry, duplicate_names
    entries = []
    for tok in args.paths:
        path, _, alias = tok.partition("::")
        entries.append(Entry(path, args.algo, "", alias or None))
    dupes = duplicate_names(entries)
    if dupes:
        print(f"jev-preflight: duplicate effective names {sorted(dupes)}; "
              f"add ::alias suffixes", file=sys.stderr)
        return EXIT_USAGE
    base = args.base_dir or os.getcwd()
    lines = ["INPUTS v1"]
    for e in entries:
        resolved = e.path if os.path.isabs(e.path) else os.path.join(base, e.path)
        try:
            h = hashlib.new(args.algo)
            with open(resolved, "rb") as fh:
                h.update(fh.read())
        except OSError as exc:
            print(f"jev-preflight: cannot hash {e.path}: {type(exc).__name__}", file=sys.stderr)
            return EXIT_USAGE
        line = f"- {e.path} {args.algo}={h.hexdigest()}"
        if e.alias:
            line += f" as={e.alias}"
        lines.append(line)
    lines.append("END INPUTS")
    print("\n".join(lines))
    return EXIT_PASS


def build_parser():
    p = argparse.ArgumentParser(prog="jev-preflight",
                                description="Preflight-check a task's declared inputs.")
    p.add_argument("--version", action="version", version=f"jev-preflight {__version__}")
    sub = p.add_subparsers(dest="cmd", required=True)

    c = sub.add_parser("check", help="check a task's declared inputs")
    c.add_argument("task", help="task description file (may contain the INPUTS block)")
    c.add_argument("--manifest", help="separate file holding the INPUTS block")
    c.add_argument("--base-dir", help="directory relative manifest paths resolve against "
                                      "(default: the manifest file's directory)")
    c.add_argument("--config", help="JSON config file")
    c.add_argument("--format", choices=["text", "json"], default="text")
    c.add_argument("--json-out", help="also write the JSON verdict to this file")
    c.add_argument("--no-jev", action="store_true", help="skip the Jev second look and routing")
    c.add_argument("--jev-replay", help="offline: answer Jev questions from this JSON file")
    c.add_argument("--env-file", help=".env file to read the API key variable from "
                                         "(default: jev.env_file, else the .env at the jev-preflight root)")
    c.add_argument("--routing-log", help="override routing.log_path")
    c.add_argument("--advisory-exit-zero", action="store_true",
                   help="exit 0 instead of 3 when the only findings are advisory "
                        "(the verdict and findings are unchanged)")
    c.set_defaults(func=cmd_check)

    g = sub.add_parser("gen", help="print an INPUTS v1 block for files")
    g.add_argument("paths", nargs="+", help="path or path::alias")
    g.add_argument("--algo", choices=["md5", "sha256"], default="md5")
    g.add_argument("--base-dir", help="resolve relative paths against this directory")
    g.set_defaults(func=cmd_gen)
    return p


def main(argv=None):
    args = build_parser().parse_args(argv)
    try:
        return args.func(args)
    except Exception as exc:  # never let a crash look like a deterministic FLAG (1)
        print(f"jev-preflight: internal error: {type(exc).__name__}", file=sys.stderr)
        return EXIT_USAGE
