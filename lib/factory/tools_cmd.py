"""doctor and sync-tools subcommands: portable MCP & skill manifests across harnesses."""
from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import sys
from pathlib import Path

try:
    import tomllib
except ImportError:  # Python 3.10
    tomllib = None  # type: ignore[assignment]

from .common import Draft202012Validator, FINDINGS, FactoryError, OK, SCHEMA_DIR, USAGE, VERSION, best_match, read_yaml, yaml
from .validate import json_path

# --------------------------------------------------------------------------
# Portable agent tools: doctor & sync-tools
# --------------------------------------------------------------------------

MCPS_NAMES = ("factory/mcps.yml", "factory/mcps.json", "mcps.yml", "mcps.json")
TOOL_SYNC_TARGETS = ("claude", "codex", "cursor", "antigravity", "t3")
_SECRET_VALUE_RE = re.compile(r"^(?:sk-|ghp_|gho_|xoxb-|AIza|figd_)", re.I)


def _resolve_mcps_manifest(path_arg: str | None, root: Path) -> Path:
    if path_arg:
        p = Path(path_arg)
        if not p.is_file():
            raise FactoryError(f"manifest not found: {p}", USAGE)
        return p
    for rel in MCPS_NAMES:
        cand = root / rel
        if cand.is_file():
            return cand
    raise FactoryError(
        f"no MCP manifest found under {root} (tried {', '.join(MCPS_NAMES)})",
        USAGE,
    )


def _load_mcps_manifest(path: Path) -> dict:
    try:
        raw = path.read_text(encoding="utf-8")
        data = yaml.safe_load(raw)
    except Exception as exc:
        raise FactoryError(f"{path}: failed to read/parse manifest: {exc}", USAGE)
    if not isinstance(data, dict):
        raise FactoryError(f"{path}: manifest root must be a mapping", USAGE)
    ver = data.get("version")
    if ver != 1:
        raise FactoryError(
            f"{path}: unsupported mcps manifest version {ver!r} (supported: 1)",
            VERSION if isinstance(ver, int) and not isinstance(ver, bool) else USAGE,
        )
    schema = json.loads((SCHEMA_DIR / "mcps.v1.schema.json").read_text(encoding="utf-8"))
    validator = Draft202012Validator(schema)
    err = best_match(validator.iter_errors(data))
    if err is not None:
        loc = ".".join(str(p) for p in err.absolute_path) or "<root>"
        raise FactoryError(f"{path}: {loc}: {err.message}", USAGE)
    seen_ids: set[str] = set()
    for idx, entry in enumerate(data["mcps"]):
        mid = entry["id"]
        if mid in seen_ids:
            raise FactoryError(f"{path}: duplicate mcp id {mid!r}", USAGE)
        seen_ids.add(mid)
        for field in ("env", "headers"):
            mapping = entry.get(field) or {}
            for k, v in mapping.items():
                if isinstance(v, str) and _SECRET_VALUE_RE.match(v.strip()):
                    raise FactoryError(
                        f"{path}: mcps[{idx}].{field}.{k} looks like a hardcoded secret; use ${{ENV_VAR}} instead",
                        USAGE,
                    )
    return data


def _parse_codex_toml_servers(txt: str) -> set[str]:
    if not txt.strip():
        return set()
    if tomllib is not None:
        try:
            parsed = tomllib.loads(txt)
            servers = parsed.get("mcp_servers")
            if isinstance(servers, dict):
                return {str(k) for k in servers.keys()}
        except Exception:
            pass
    return set(re.findall(r'^\[mcp_servers\.["\']?([A-Za-z0-9_-]+)["\']?\]', txt, flags=re.M))


def _read_json_mcp_names(paths: tuple[Path, ...]) -> set[str]:
    names: set[str] = set()
    for p in paths:
        if not p.is_file():
            continue
        try:
            d = json.loads(p.read_text(encoding="utf-8"))
            servers = d.get("mcpServers") or {}
            if isinstance(servers, dict):
                names.update(servers.keys())
        except Exception:
            continue
    return names


def _read_codex_mcp_names(repo_root: Path, home: Path) -> set[str]:
    names: set[str] = set()
    for p in (repo_root / ".codex/config.toml", home / ".codex/config.toml"):
        if p.is_file():
            names.update(_parse_codex_toml_servers(p.read_text(encoding="utf-8", errors="replace")))
    return names


def _mcp_configured(mcp_id: str, configured: set[str]) -> bool:
    return mcp_id in configured or any(name.startswith(f"{mcp_id}-") for name in configured)


def _filter_mcps_by_platform(entries: list[dict], platform: str) -> list[dict]:
    return [e for e in entries if not e.get("platforms") or platform in e["platforms"]]


def _format_json_mcp(entry: dict) -> dict:
    if entry["transport"] == "stdio":
        out: dict = {"type": "stdio", "command": entry["command"], "args": list(entry.get("args") or [])}
        if entry.get("env"):
            out["env"] = dict(entry["env"])
        return out
    out = {"type": entry["transport"], "url": entry["url"]}
    if entry.get("headers"):
        out["headers"] = dict(entry["headers"])
    return out


def _format_codex_toml_block(entry: dict) -> str:
    lines = [f"[mcp_servers.{entry['id']}]"]
    if entry["transport"] == "stdio":
        lines.append(f'command = {json.dumps(entry["command"])}')
        args = list(entry.get("args") or [])
        lines.append("args = [" + ", ".join(json.dumps(a) for a in args) + "]")
    else:
        lines.append(f'url = {json.dumps(entry["url"])}')
    return "\n".join(lines) + "\n"


def _merge_codex_toml(existing: str, entries: list[dict]) -> str:
    present = _parse_codex_toml_servers(existing)
    blocks = [_format_codex_toml_block(e) for e in entries if e["id"] not in present]
    if not blocks:
        return existing
    sep = "" if (not existing or existing.endswith("\n\n")) else ("\n" if existing.endswith("\n") else "\n\n")
    return existing + sep + "\n".join(blocks)


def _merge_json_mcp_file(existing_text: str, entries: list[dict]) -> str:
    data = json.loads(existing_text) if existing_text.strip() else {}
    servers = data.setdefault("mcpServers", {})
    for entry in entries:
        if not _mcp_configured(entry["id"], set(servers.keys())):
            servers[entry["id"]] = _format_json_mcp(entry)
    return json.dumps(data, indent=2) + "\n"


def _format_t3_mcp_payload(entry: dict) -> dict:
    server: dict = {"enabled": True}
    if entry["transport"] == "stdio":
        server["command"] = entry["command"]
        if entry.get("args"):
            server["args"] = list(entry["args"])
        if entry.get("env"):
            server["env"] = dict(entry["env"])
    else:
        server["url"] = entry["url"]
        if entry.get("headers"):
            server["headers"] = dict(entry["headers"])
    return {"name": entry["id"], "server": server}


def cmd_doctor(args: argparse.Namespace) -> int:
    root = Path(args.root).resolve() if args.root else Path.cwd().resolve()
    home = Path(args.home).resolve() if getattr(args, "home", None) else Path.home()
    platform = args.platform or sys.platform
    manifest_path = _resolve_mcps_manifest(args.manifest, root)
    manifest = _load_mcps_manifest(manifest_path)

    claude_names = _read_json_mcp_names((root / ".mcp.json", home / ".claude.json"))
    codex_names = _read_codex_mcp_names(root, home)
    cursor_names = _read_json_mcp_names((root / ".cursor/mcp.json", home / ".cursor/mcp.json"))
    antigravity_names = _read_json_mcp_names(
        (root / ".agents/mcp_config.json", home / ".gemini/config/mcp_config.json")
    )

    skills_cfg = manifest.get("skills") or {}
    canonical_dir = root / skills_cfg.get("canonical_dir", ".agents/skills")
    skills_count = len(list(canonical_dir.glob("*/SKILL.md"))) if canonical_dir.is_dir() else 0
    factory_skill_ok = (canonical_dir / "factory" / "SKILL.md").is_file()
    compat_symlinks: dict[str, str] = {}
    findings: list[str] = []
    for rel in skills_cfg.get("compat_symlinks") or []:
        p = root / rel
        ok = p.is_symlink() or p.is_dir()
        compat_symlinks[rel] = "ok" if ok else "missing"
        if not ok:
            findings.append(f"missing skill compat path: {rel}")

    t3_agy_links: dict[str, str] = {}
    t3_agy_root = home / ".t3/userdata/providers/antigravity"
    gemini_cfg = home / ".gemini/config"
    if t3_agy_root.is_dir() and gemini_cfg.is_dir():
        for inst_dir in sorted(p for p in t3_agy_root.iterdir() if p.is_dir()):
            cfg_dir = inst_dir / "config"
            if not cfg_dir.is_dir():
                continue
            for name in ("rules", "skills.json"):
                src = gemini_cfg / name
                if not src.exists():
                    continue
                dst = cfg_dir / name
                ok = dst.is_symlink() or dst.exists()
                key = f"{inst_dir.name}/config/{name}"
                t3_agy_links[key] = "ok" if ok else "missing"
                if not ok:
                    findings.append(
                        f"T3 Antigravity config missing {name}: {dst} (run `factory sync-tools --target antigravity --scope user --write`)"
                    )

    mcp_rows: list[dict] = []
    for entry in _filter_mcps_by_platform(manifest["mcps"], platform):
        mid = entry["id"]
        binary_ok = True if entry["transport"] != "stdio" else (shutil.which(entry["command"]) is not None)
        c_ok = _mcp_configured(mid, claude_names)
        x_ok = _mcp_configured(mid, codex_names)
        u_ok = _mcp_configured(mid, cursor_names)
        a_ok = _mcp_configured(mid, antigravity_names)
        req = bool(entry.get("required", False))
        if req and (not binary_ok or not (c_ok or x_ok or u_ok or a_ok)):
            findings.append(f"required MCP {mid!r} is missing binary or not configured in any harness")
        mcp_rows.append(
            {
                "id": mid,
                "transport": entry["transport"],
                "required": req,
                "binary_ok": binary_ok,
                "claude": c_ok,
                "codex": x_ok,
                "cursor": u_ok,
                "antigravity": a_ok,
                "fallback": entry.get("fallback", ""),
            }
        )

    report = {
        "manifest": str(manifest_path),
        "platform": platform,
        "skills_count": skills_count,
        "factory_skill": factory_skill_ok,
        "compat_symlinks": compat_symlinks,
        "t3_antigravity_links": t3_agy_links,
        "mcps": mcp_rows,
        "findings": findings,
    }
    if args.json:
        print(json.dumps(report, indent=2))
    else:
        print(f"Skills ({skills_count} in {skills_cfg.get('canonical_dir', '.agents/skills')}, factory={'ok' if factory_skill_ok else 'absent'}): {compat_symlinks}")
        if t3_agy_links:
            print(f"T3 Antigravity links: {t3_agy_links}")
        print(f"\n{'MCP':12s} {'Transport':9s} {'Bin':5s} {'Claude':7s} {'Codex':6s} {'Cursor':7s} {'Agy':5s} Fallback")
        for row in mcp_rows:
            print(
                f"{row['id']:12s} {row['transport']:9s} {'ok' if row['binary_ok'] else 'miss':5s} "
                f"{'yes' if row['claude'] else 'no':7s} "
                f"{'yes' if row['codex'] else 'no':6s} "
                f"{'yes' if row['cursor'] else 'no':7s} "
                f"{'yes' if row['antigravity'] else 'no':5s} "
                f"{row['fallback']}"
            )
    return FINDINGS if findings else OK


def cmd_sync_tools(args: argparse.Namespace) -> int:
    root = Path(args.root).resolve() if args.root else Path.cwd().resolve()
    home = Path(args.home).resolve() if getattr(args, "home", None) else Path.home()
    platform = args.platform or sys.platform
    targets = [t.strip().lower() for t in args.target.split(",") if t.strip()]
    invalid = [t for t in targets if t not in TOOL_SYNC_TARGETS]
    if not targets or invalid:
        raise FactoryError(
            f"unsupported target(s): {invalid or args.target!r} (valid: {', '.join(TOOL_SYNC_TARGETS)})",
            USAGE,
        )
    manifest_path = _resolve_mcps_manifest(args.manifest, root)
    manifest = _load_mcps_manifest(manifest_path)
    entries = _filter_mcps_by_platform(manifest["mcps"], platform)

    for target in targets:
        if target == "t3":
            payloads = [_format_t3_mcp_payload(e) for e in entries]
            print(json.dumps(payloads, indent=2))
            continue
        if target == "claude":
            dest = (home / ".claude.json") if args.scope == "user" else (root / ".mcp.json")
            existing = dest.read_text(encoding="utf-8") if dest.is_file() else ""
            updated = _merge_json_mcp_file(existing, entries)
        elif target == "cursor":
            dest = (home / ".cursor/mcp.json") if args.scope == "user" else (root / ".cursor/mcp.json")
            existing = dest.read_text(encoding="utf-8") if dest.is_file() else ""
            updated = _merge_json_mcp_file(existing, entries)
        elif target == "antigravity":
            dest = (home / ".gemini/config/mcp_config.json") if args.scope == "user" else (root / ".agents/mcp_config.json")
            existing = dest.read_text(encoding="utf-8") if dest.is_file() else ""
            updated = _merge_json_mcp_file(existing, entries)
        else:
            dest = (home / ".codex/config.toml") if args.scope == "user" else (root / ".codex/config.toml")
            existing = dest.read_text(encoding="utf-8") if dest.is_file() else ""
            updated = _merge_codex_toml(existing, entries)

        changed = updated != existing
        if args.write and changed:
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_text(updated, encoding="utf-8")
        status = "WRITTEN" if (args.write and changed) else ("WOULD WRITE (dry-run)" if changed else "UNCHANGED")
        print(f"[{target}] {status}: {dest}")

        if target == "antigravity" and args.scope == "user":
            t3_agy_root = home / ".t3/userdata/providers/antigravity"
            gemini_cfg = home / ".gemini/config"
            if t3_agy_root.is_dir() and gemini_cfg.is_dir():
                for inst_dir in sorted(p for p in t3_agy_root.iterdir() if p.is_dir()):
                    cfg_dir = inst_dir / "config"
                    if not cfg_dir.is_dir():
                        continue
                    for name in ("rules", "skills.json"):
                        src = gemini_cfg / name
                        if not src.exists():
                            continue
                        dst = cfg_dir / name
                        if dst.is_symlink() or dst.exists():
                            continue
                        if args.write:
                            dst.symlink_to(src)
                            print(f"[antigravity] LINKED: {dst} -> {src}")
                        else:
                            print(f"[antigravity] WOULD LINK (dry-run): {dst} -> {src}")
    return OK


