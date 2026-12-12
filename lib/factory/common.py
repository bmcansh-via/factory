"""Shared constants, errors, YAML/config loading, and small CLI helpers."""
from __future__ import annotations

import json
import os
import re
import sys
from pathlib import Path

try:
    import yaml
    from jsonschema import Draft202012Validator, validators
    from jsonschema.exceptions import best_match
except ImportError as exc:  # pragma: no cover - environment problem
    sys.stderr.write(
        f"factory: missing dependency ({exc.name}). "
        "Run: python3 -m pip install -r requirements.txt\n"
    )
    raise SystemExit(2)

OK, FINDINGS, USAGE, VERSION = 0, 1, 2, 3
SUPPORTED_VERSIONS = (1, 2)
ROOT = Path(__file__).resolve().parent.parent.parent
SCHEMA_DIR = ROOT / "schema"
CONFIG_NAMES = ("factory.yml", "docs/factory.yml", "factory/factory.yml")

class FactoryError(Exception):
    """A failure that maps to an exit code."""

    def __init__(self, message: str, code: int = USAGE):
        super().__init__(message)
        self.code = code


# --------------------------------------------------------------------------
# Loading
# --------------------------------------------------------------------------


def slug(name: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-")


class _UniqueKeyLoader(yaml.SafeLoader):
    """SafeLoader that records repeated mapping keys instead of keeping the last."""

    duplicates: list[str]

    def construct_mapping(self, node, deep=False):
        seen = set()
        for key_node, _ in node.value:
            try:
                key = self.construct_object(key_node, deep=True)
            except Exception:  # unhashable or odd keys: let the base class report them
                continue
            if isinstance(key, (str, int, float, bool)) or key is None:
                if key in seen:
                    self.duplicates.append(
                        f"duplicate key {key!r} (line {key_node.start_mark.line + 1})"
                    )
                seen.add(key)
        return super().construct_mapping(node, deep)


class Doc(dict):
    """A parsed mapping plus the duplicate keys the parser saw."""

    duplicates: list[str]


def read_text_file(path: Path) -> str:
    try:
        return path.read_text(encoding="utf-8")
    except UnicodeDecodeError as exc:
        raise FactoryError(f"cannot read {path}: not valid UTF-8 ({exc.reason})") from exc
    except OSError as exc:
        raise FactoryError(f"cannot read {path}: {exc.strerror}") from exc


def read_yaml(path: Path, duplicates: list[str] | None = None):
    text = read_text_file(path)
    loader = _UniqueKeyLoader(text)
    loader.duplicates = duplicates if duplicates is not None else []
    try:
        return loader.get_single_data()
    except yaml.YAMLError as exc:
        raise FactoryError(f"{path}: not valid YAML: {exc}") from exc
    finally:
        loader.dispose()


def discover_config(start: Path | None = None) -> Path:
    base = start or Path.cwd()
    for name in CONFIG_NAMES:
        candidate = base / name
        if candidate.is_file():
            return candidate
    raise FactoryError(
        f"no factory.yml found in {base} (looked for {', '.join(CONFIG_NAMES)})"
    )


def resolve_config(arg: str | None) -> Path:
    if arg is None:
        return discover_config()
    path = Path(arg)
    if path.is_dir():
        return discover_config(path)
    if not path.is_file():
        raise FactoryError(f"cannot read {path}: no such file")
    return path


def load_roles() -> dict[str, str]:
    data = read_yaml(SCHEMA_DIR / "roles.v1.yml")
    return {r["id"]: r["description"] for r in data["roles"]}


def schema_version(data: dict) -> int:
    """The version to pick a schema by. A missing or null `version` falls through
    to the latest schema, whose `version` rule reports it as a finding."""
    version = data.get("version")
    return SUPPORTED_VERSIONS[-1] if version is None else version


def load_schema(version: int) -> dict:
    path = SCHEMA_DIR / f"factory.v{version}.schema.json"
    if not path.is_file():
        raise FactoryError(f"no schema for version {version}", VERSION)
    return json.loads(path.read_text(encoding="utf-8"))


def load_config(path: Path) -> Doc:
    """Parse a factory.yml and check its version. Does not run the schema."""
    dupes: list[str] = []
    raw = read_yaml(path, dupes)
    if not isinstance(raw, dict):
        raise FactoryError(f"{path}: the top level must be a mapping")
    data = Doc(raw)
    data.duplicates = dupes
    version = data.get("version")
    if version is not None and version not in SUPPORTED_VERSIONS:
        raise FactoryError(
            f"{path}: unsupported version {version!r} "
            f"(this factory reads {', '.join(map(str, SUPPORTED_VERSIONS))})",
            VERSION,
        )
    return data



def pairs(items: list[str] | None, flag: str) -> list[tuple[str, str]]:
    out = []
    for item in items or []:
        key, sep, value = item.partition("=")
        if not sep or not key or not value:
            raise FactoryError(f"{flag} expects ID=VALUE, got {item!r}")
        out.append((key, value))
    return out


def unique_map(items: list[str] | None, flag: str, parse) -> dict:
    out: dict = {}
    for key, value in pairs(items, flag):
        if key in out:
            raise FactoryError(f"{flag} {key}: given twice")
        out[key] = parse(value, f"{flag} {key}")
    return out


