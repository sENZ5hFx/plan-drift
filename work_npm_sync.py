"""Repair a stale npm lock without asking the user for a patch or version.

Design: plans/do-work-adapters.plan.md. Never executes package lifecycle scripts.
"""
import json
import re
from urllib.parse import urlsplit

SECTIONS = ("dependencies", "devDependencies", "optionalDependencies", "peerDependencies")
RANGE = re.compile(r"[0-9xXv.<>=~^*| +\-a-zA-Z]{1,160}\Z")
REGISTRY = "registry.npmjs.org"


def git_npm_env(env, work, cache):
    return {**env, "NPM_CONFIG_CACHE": str(cache.resolve(strict=True)),
            "NPM_CONFIG_USERCONFIG": str(work.parent / "npm-sync-user.conf"),
            "NPM_CONFIG_GLOBALCONFIG": str(work.parent / "npm-sync-global.conf"),
            "GIT_ALLOW_PROTOCOL": "", "NPM_CONFIG_OFFLINE": "true",
            "NPM_CONFIG_IGNORE_SCRIPTS": "true", "NPM_CONFIG_BIN_LINKS": "false"}


def npm_args(command, *flags):
    return ["npm", command, "--offline", "--ignore-scripts", "--no-audit", "--no-fund",
            "--no-update-notifier", f"--registry=https://{REGISTRY}/", *flags]


def load(path, refuse):
    if path.is_symlink() or not path.is_file() or path.stat().st_size > 8 * 1024 * 1024:
        raise refuse(f"expected a bounded, regular {path.name}")
    data = path.read_bytes()
    value = json.loads(data)
    if not isinstance(value, dict):
        raise refuse(f"expected an object in {path.name}")
    return data, value


def manifest_sections(obj, refuse):
    fields = {}
    for key in SECTIONS:
        section = obj.get(key, {})
        if not isinstance(section, dict) or any(
            not isinstance(value, str) or not RANGE.fullmatch(value) for value in section.values()
        ):
            raise refuse("only registry version declarations are supported")
        fields[key] = section
    return fields


def lock_sections(lock, refuse):
    packages = lock.get("packages")
    if lock.get("lockfileVersion") not in (2, 3) or not isinstance(packages, dict):
        raise refuse("npm-sync expects an existing v2 or v3 lockfile")
    if not isinstance(packages.get(""), dict):
        raise refuse("lockfile has no valid root package record")
    for key, entry in packages.items():
        if not isinstance(entry, dict) or entry.get("link") or (key and not key.startswith("node_modules/")):
            raise refuse("linked or workspace packages need a separate repair")
        if "resolved" in entry:
            raw_url = entry["resolved"]
            u = urlsplit(raw_url) if isinstance(raw_url, str) else None
            if not u or u.scheme != "https" or u.netloc != REGISTRY or u.query or u.fragment:
                raise refuse("lockfile references a source outside the supported npm registry")
        if key:
            manifest_sections(entry, refuse)
    return manifest_sections(packages[""], refuse)


def sync(args, work, env, invoke, refuse):
    if any((work / name).exists() or (work / name).is_symlink()
           for name in (".npmrc", "npm-shrinkwrap.json", "node_modules")):
        raise refuse("project npm config, shrinkwrap or tracked node_modules need a separate repair")
    manifest, lock = work / "package.json", work / "package-lock.json"
    before, declared = load(manifest, refuse)
    original, old = load(lock, refuse)
    if declared.get("workspaces") or declared.get("overrides") or declared.get("bundleDependencies") or declared.get("bundledDependencies"):
        raise refuse("workspaces, overrides and bundled dependencies need a separate repair")
    wanted = manifest_sections(declared, refuse)
    actual = lock_sections(old, refuse)
    changes = sorted(section + ":" + name for section in SECTIONS
                     for name in wanted[section].keys() | actual[section].keys()
                     if wanted[section].get(name) != actual[section].get(name))
    npm_env = git_npm_env(env, work, args.npm_cache)
    if changes:
        invoke(npm_args("install", "--package-lock-only", "--package-lock"), work, npm_env, seconds=180)
    repaired, new = load(lock, refuse)
    if manifest.read_bytes() != before or lock_sections(new, refuse) != wanted:
        raise refuse("npm did not preserve the manifest and synchronize the lock")
    invoke(npm_args("ci"), work, npm_env, seconds=180)
    if lock.read_bytes() != repaired or manifest.read_bytes() != before:
        raise refuse("frozen install unexpectedly changed declared dependencies")
    changed = original != repaired
    if changed:
        invoke(["git", "add", "--", "package-lock.json"], work, env)
    return {"manager": "npm", "changed": changed, "mismatch_keys": changes,
            "frozen_install": "passed", "lifecycle_scripts": "disabled",
            "resolution": "offline", "application_tests": "not_run"}
