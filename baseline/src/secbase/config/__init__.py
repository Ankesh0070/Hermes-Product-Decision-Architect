"""Configuration: one JSON file per project describes everything that is specific to it; the engine stays the same.

    cfg = load_config("secbase.config.json")          # ConfigError (with every issue) if anything is wrong
    guard = secbase.guard.Guard(cfg, ...)             # the engine, built from the file

See docs/CONFIG.md for every setting, the secure defaults and the override catalogue.
"""
from .model import Config, ConfigError, Limits, Override, Route, ToolSpec, load_config, parse_config, read_json
from .overrides import CATALOGUE as OVERRIDE_CATALOGUE
from .presets import PRESETS, preset
from .validate import Issue, validate_config

__all__ = ["Config", "ConfigError", "Issue", "Limits", "OVERRIDE_CATALOGUE", "Override", "PRESETS", "Route", "ToolSpec",
           "load_config", "parse_config", "preset", "read_json", "validate_config"]
