"""Build a startup settings guard from a committed example. See plans/do-work-adapters.plan.md."""

import re
from pathlib import Path

_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]{0,127}")
_PATH = re.compile(r"[A-Za-z0-9_.@+/-]{1,240}")
_TREE = re.compile(rb"(100644|100755) blob [0-9a-f]{40,64} +([0-9]+)\t\.env\.example\0")
_MAX_EXAMPLE = 64 * 1024
_MAX_NAMES = 256


def settings(source, refuse):
    """Interpret every distinct assignment key as required, ignoring values."""
    if len(source) > _MAX_EXAMPLE:
        raise refuse("committed .env.example exceeds 64 KiB")
    try:
        lines = source.decode("utf-8").split("\n")
    except UnicodeDecodeError:
        raise refuse("committed .env.example must be UTF-8") from None
    seen = set()
    names = []
    for number, raw in enumerate(lines, 1):
        line = raw.removesuffix("\r").strip(" \t")
        if "\0" in line or "\r" in line:
            raise refuse(f"invalid .env.example declaration on line {number}")
        if not line or line.startswith("#"):
            continue
        name, separator, _ = line.partition("=")
        name = name.strip(" \t")
        if not separator or not _NAME.fullmatch(name):
            raise refuse(f"expected NAME=value in .env.example on line {number}")
        if name in seen:
            raise refuse(f"duplicate .env.example declaration on line {number}")
        names.append(name)
        seen.add(name)
        if len(names) > _MAX_NAMES:
            raise refuse("committed .env.example has more than 256 settings")
    if not names:
        raise refuse("committed .env.example declares no required settings")
    return tuple(names)


def output_path(work, name, refuse):
    if not isinstance(name, str) or not _PATH.fullmatch(name):
        raise refuse("env-guard output must be a plain relative Python path")
    relative = Path(name)
    if (
        relative.is_absolute()
        or relative.as_posix() != name
        or any(part.casefold() in {".", "..", ".git"} for part in relative.parts)
        or relative.suffix != ".py"
    ):
        raise refuse("env-guard output must be a canonical .py path inside the repository")
    path = work / relative
    if any((work / part).is_symlink() for part in (relative, *relative.parents)):
        raise refuse("env-guard does not follow symlinks")
    if not path.parent.is_dir() or not path.parent.resolve().is_relative_to(work.resolve()):
        raise refuse("env-guard output must have an existing directory inside the repository")
    if path.exists():
        raise refuse("env-guard writes only a new Python file")
    return path


def module_source(names):
    joined = "".join(f"    {name!r},\n" for name in names)
    return (
        '"""Validate required startup settings without reading or displaying secrets."""\n\n'
        "from collections.abc import Mapping\n\n"
        "REQUIRED_SETTINGS = (\n"
        + joined
        + ")\n\n\n"
        "def missing_settings(values: Mapping[str, str | None]) -> tuple[str, ...]:\n"
        '    """Return required names with missing, blank, or non-string values."""\n'
        "    missing = []\n"
        "    for name in REQUIRED_SETTINGS:\n"
        "        value = values.get(name)\n"
        "        if not isinstance(value, str) or not value.strip():\n"
        "            missing.append(name)\n"
        "    return tuple(missing)\n\n\n"
        "def require_settings(values: Mapping[str, str | None]) -> None:\n"
        '    """Stop startup when required settings are absent, without exposing values."""\n'
        "    missing = missing_settings(values)\n"
        "    if missing:\n"
        '        raise ValueError("Missing required settings: " + ", ".join(missing))\n'
    )


def verify_generated(source, names, refuse):
    """Only execute our template, never imports or code from the target checkout."""
    namespace = {}
    exec(compile(source, "<generated-env-guard>", "exec"), namespace)
    complete = dict.fromkeys(names, "fixture-present")
    missing = dict(complete)
    missing[names[0]] = " \t"
    if namespace["missing_settings"](complete) != () or namespace["missing_settings"](missing) != names[:1]:
        raise refuse("generated env-guard failed missing-settings behavior check")
    if namespace["require_settings"](complete) is not None:
        raise refuse("generated env-guard did not accept the complete fixture")
    try:
        namespace["require_settings"](missing)
    except ValueError as error:
        if str(error) != f"Missing required settings: {names[0]}":
            raise refuse("generated env-guard reported an unexpected validation message") from None
    else:
        raise refuse("generated env-guard did not reject a blank required setting")


def generate(args, work, env, invoke, refuse):
    path = output_path(work, args.file, refuse)
    tree = invoke(["git", "ls-tree", "-lz", "HEAD", "--", ".env.example"], work, env)
    node = _TREE.fullmatch(tree)
    if not node:
        raise refuse("env-guard requires a committed regular .env.example")
    if int(node[2]) > _MAX_EXAMPLE:
        raise refuse("committed .env.example exceeds 64 KiB")
    example = invoke(["git", "show", "HEAD:.env.example"], work, env)
    names = settings(example, refuse)
    source = module_source(names)
    verify_generated(source, names, refuse)
    try:
        with path.open("x", encoding="utf-8", newline="\n") as f:
            f.write(source)
    except FileExistsError:
        raise refuse("env-guard writes only a new Python file") from None
    invoke(["git", "add", "--", args.file], work, env)
    return {"adapter": "env-guard", "source": ".env.example", "file": args.file,
            "required_settings": len(names),
            "generator_checks": ["python-syntax", "complete-fixture", "missing-setting-fixture"]}
