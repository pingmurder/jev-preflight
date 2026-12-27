"""Load and merge the user config (JSON). Every key is optional."""

import copy
import json
import os

DEFAULTS = {
    "manifest": {
        # "inputs-v1" is the only bundled format. The manifest block is read
        # from the task file unless --manifest names a separate file.
        "format": "inputs-v1",
        # Base directory for relative manifest paths. null = the directory of
        # the file that holds the manifest. A relative value is resolved
        # against the config file's directory.
        "base_dir": None,
    },
    "completeness": {
        # Bare words and backtick-quoted tokens ending in one of these
        # extensions count as file references. A backtick-quoted token that
        # contains '/' and ends in any extension also counts.
        "reference_extensions": [
            "py", "js", "ts", "go", "rs", "java", "sh", "sql", "ipynb",
            "json", "jsonl", "yaml", "yml", "toml", "csv", "tsv", "parquet",
            "txt", "md", "cfg", "ini", "lock",
        ],
        # Glob patterns for references that should never be flagged.
        "ignore_references": [],
    },
    "jev": {
        "enabled": True,
        # The full request URL (POSTed to as-is; no path is appended).
        "endpoint": "https://api.typesafe.ai/v1/systemone",
        "model": "jev-1.16.0",
        "api_key_env": "TYPESAFE_API_KEY",
        # .env file the key is read from. null = the .env shipped at the
        # jev-preflight root (it holds a placeholder until you replace it).
        # A relative value is resolved against the config file's directory.
        "env_file": None,
        "timeout_seconds": 30,
        "inputs_complete_threshold": 0.5,
    },
    "routing": {
        "log_path": "jev-preflight-routing.jsonl",
        "orchestrators": [],
    },
}


class ConfigError(Exception):
    pass


def _merge(base, over):
    for k, v in over.items():
        if isinstance(v, dict) and isinstance(base.get(k), dict):
            _merge(base[k], v)
        else:
            base[k] = v
    return base


def load(path=None):
    """Return (config_dict, config_dir). config_dir is None without a file."""
    cfg = copy.deepcopy(DEFAULTS)
    if not path:
        return cfg, None
    try:
        with open(path, "r", encoding="utf-8") as fh:
            user = json.load(fh)
    except OSError as exc:
        raise ConfigError(f"cannot read config: {type(exc).__name__}") from None
    except ValueError as exc:
        raise ConfigError(f"config is not valid JSON: {exc}") from None
    if not isinstance(user, dict):
        raise ConfigError("config must be a JSON object")
    _merge(cfg, user)
    if cfg["manifest"].get("format") != "inputs-v1":
        raise ConfigError("manifest.format must be 'inputs-v1'")
    thr = cfg["jev"].get("inputs_complete_threshold")
    if not isinstance(thr, (int, float)) or not 0 <= thr <= 1:
        raise ConfigError("jev.inputs_complete_threshold must be a number in [0, 1]")
    return cfg, os.path.dirname(os.path.abspath(path))


def resolve_relative(value, config_dir):
    if value is None or os.path.isabs(value) or config_dir is None:
        return value
    return os.path.join(config_dir, value)
