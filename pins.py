#!/usr/bin/env python3
"""Check that every agentseam pin in the train equals the one the engine commit requires (M-2).

  python pins.py --engine <40-hex chock commit> [--catalog <ref>] [--site <ref>] [--plugins <ref>]

The engine's pin is the one `agentseam==X` in chock's `pyproject.toml` at --engine (one `==` pin, no direct
reference: the rules `plugins.py publish` applies). Every other pin is compared with X, one line per file:

    <repo> <path> <version found> OK | DIFFERS | FAILED (<why>)

  chock-catalog   requirements/framework.in, requirements/framework.txt
  the five plugin repos (check.PLUGINS)   .github/requirements/framework.txt
  chock-site      requirements-build.in, requirements-build.txt, requirements-dev.in, requirements-dev.txt,
                  and `agentseam_version` in data/agentseam-source/source.json

Each ref defaults to that repo's `main`. A file that is missing, or pins nothing or more than one version,
is a FAILED line that names the file. Nothing here edits a repo: it reads over the GitHub API with check.GitHub
(GITHUB_TOKEN is used when set, and never printed).

`plugins.py publish` uses the same engine rule and the same requirements reader for its preflight.
Exit codes: 0 every line OK, 1 a mismatch or failure (each named), 2 usage error.
"""

from __future__ import annotations

import argparse
import base64
import json
import os
import re
import sys
import tomllib
import urllib.parse
from collections.abc import Callable
from dataclasses import dataclass

import check

BRANCH = "main"
PLUGIN_LOCK = ".github/requirements/framework.txt"
CATALOG_FILES = ("requirements/framework.in", "requirements/framework.txt")
SITE_FILES = ("requirements-build.in", "requirements-build.txt", "requirements-dev.in", "requirements-dev.txt")
SITE_SOURCE = check.SITE_AGENTSEAM_FILE
SITE_SOURCE_KEY = "agentseam_version"
REQUIREMENT_AGENTSEAM = re.compile(
    r"^\s*agentseam\s*(?:\[[^\]]*\])?\s*==\s*([0-9A-Za-z.+!*-]+)", re.IGNORECASE | re.MULTILINE
)


class Refused(Exception):
    """The command stops: nothing it printed after this point is true."""


def read_file(gh: check.GitHub, repo: str, path: str, ref: str) -> str | None:
    """The text of <path> in <repo> at <ref>, or None when it is not there."""
    query = urllib.parse.urlencode({"ref": ref})
    try:
        data = gh.get(f"/repos/{check.OWNER}/{repo}/contents/{path}?{query}")
    except check.GitHubError as exc:
        raise Refused(f"{repo}: GitHub API error: {exc}") from None
    if not isinstance(data, dict) or data.get("encoding") != "base64":
        return None
    return base64.b64decode(data.get("content", "")).decode("utf-8", "replace")


def requirement_versions(text: str) -> list[str]:
    """The distinct versions a requirements file pins agentseam to with `==`, sorted."""
    return sorted(set(REQUIREMENT_AGENTSEAM.findall(text)))


def engine_agentseam(gh: check.GitHub, engine: str) -> str:
    """The agentseam version the engine commit's pyproject.toml pins with `==`."""
    text = read_file(gh, check.ENGINE, "pyproject.toml", engine)
    if text is None:
        raise Refused(f"{check.ENGINE}: no pyproject.toml at {engine}")
    try:
        project = tomllib.loads(text)["project"]
    except (tomllib.TOMLDecodeError, KeyError, TypeError):
        raise Refused(f"{check.ENGINE}: pyproject.toml at {engine} has no [project] table") from None
    deps: list[object] = list(project.get("dependencies") or [])
    for group in (project.get("optional-dependencies") or {}).values():
        deps.extend(group or [])
    pins: set[str] = set()
    for dep in deps:
        if not isinstance(dep, str) or check.canonical_name(dep) != check.AGENTSEAM:
            continue
        if check.DIRECT_REF.match(dep):
            raise Refused(
                f"{check.ENGINE} {engine[:12]} requires {dep!r}, a direct reference: "
                "release-week check 3 refuses it, and PyPI rejects it; pin agentseam==<version> first"
            )
        m = check.AGENTSEAM_PIN.match(dep)
        if m is None:
            raise Refused(f"{check.ENGINE} {engine[:12]} requires {dep!r}, which is not agentseam==<version>")
        pins.add(m.group(1))
    if len(pins) != 1:
        raise Refused(f"{check.ENGINE} {engine[:12]} pins agentseam to {sorted(pins) or 'nothing'}, not one version")
    return pins.pop()


@dataclass(frozen=True)
class Line:
    repo: str
    path: str
    found: str  # the version, or why none could be read
    status: str  # OK, DIFFERS or FAILED

    def __str__(self) -> str:
        if self.status == "FAILED":
            return f"{self.repo} {self.path} FAILED ({self.found})"
        return f"{self.repo} {self.path} {self.found} {self.status}"


def compare(repo: str, path: str, versions: list[str], want: str) -> Line:
    if not versions:
        return Line(repo, path, "pins no agentseam==<version>", "FAILED")
    if len(versions) > 1:
        return Line(repo, path, f"pins more than one version: {', '.join(versions)}", "FAILED")
    return Line(repo, path, versions[0], "OK" if versions[0] == want else "DIFFERS")


def site_source_versions(text: str) -> list[str]:
    try:
        data = json.loads(text)
    except json.JSONDecodeError:
        return []
    value = data.get(SITE_SOURCE_KEY) if isinstance(data, dict) else None
    return [value] if isinstance(value, str) and value else []


def check_pins(gh: check.GitHub, engine: str, catalog: str, site: str, plugins: str) -> tuple[str, list[Line]]:
    """The engine's agentseam version, and one Line per pinned file in the train."""
    want = engine_agentseam(gh, engine)
    targets: list[tuple[str, str, str, Callable[[str], list[str]]]] = []
    targets += [(check.CATALOG, path, catalog, requirement_versions) for path in CATALOG_FILES]
    targets += [(repo, PLUGIN_LOCK, plugins, requirement_versions) for repo in check.PLUGINS]
    targets += [(check.SITE, path, site, requirement_versions) for path in SITE_FILES]
    targets.append((check.SITE, SITE_SOURCE, site, site_source_versions))
    lines = []
    for repo, path, ref, reader in targets:
        text = read_file(gh, repo, path, ref)
        if text is None:
            lines.append(Line(repo, path, f"no such file at {ref}", "FAILED"))
            continue
        label = path if reader is requirement_versions else f"{path}:{SITE_SOURCE_KEY}"
        lines.append(compare(repo, label, reader(text), want))
    return want, lines


def main(argv: list[str] | None = None, gh: check.GitHub | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--engine", required=True, metavar="SHA", help="chock commit whose agentseam pin is the truth")
    parser.add_argument("--catalog", default=BRANCH, metavar="REF", help="chock-catalog ref (default main)")
    parser.add_argument("--site", default=BRANCH, metavar="REF", help="chock-site ref (default main)")
    parser.add_argument("--plugins", default=BRANCH, metavar="REF", help="ref of the five plugin repos (default main)")
    args = parser.parse_args(argv)
    if not check.SHA.fullmatch(args.engine):
        parser.error(f"--engine must be a full 40-character lowercase commit sha, got {args.engine!r}")
    gh = gh or check.GitHub(token=os.environ.get("GITHUB_TOKEN") or None)
    try:
        want, lines = check_pins(gh, args.engine, args.catalog, args.site, args.plugins)
    except Refused as exc:
        print(f"REFUSED: {exc}")
        return 1
    print(f"engine {args.engine} pins agentseam=={want}")
    for line in lines:
        print(line)
    bad = [line for line in lines if line.status != "OK"]
    if bad:
        print(f"MISMATCH: {len(bad)} of {len(lines)} pins are not agentseam=={want}:")
        for line in bad:
            print(f"  {line.repo} {line.path}: {line.found if line.status == 'FAILED' else line.found + ' differs'}")
        return 1
    print(f"OK: all {len(lines)} pins are agentseam=={want}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
