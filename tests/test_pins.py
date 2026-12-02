"""pins.py against a fake GitHub API. Nothing here touches the network."""

from __future__ import annotations

import base64
import json
import urllib.parse

import pytest

import check
import pins
from conftest import sha

ENGINE = sha("engine-commit")
WANT = "0.4.1"
ENGINE_PYPROJECT = f'[project]\nname = "chock"\ndependencies = ["pyyaml>=6", "agentseam=={WANT}"]\n'


def req(version: str) -> str:
    return f"pyyaml==6.0.2 \\\n    --hash=sha256:aa\nagentseam=={version} \\\n    --hash=sha256:bb\n"


def source(version: str | None) -> str:
    return json.dumps({"agentseam_ref": sha("a")} if version is None else {"agentseam_version": version})


# (repo, path) of every file pins.py reads, in the order it prints them.
TARGETS = (
    [(check.CATALOG, p) for p in pins.CATALOG_FILES]
    + [(r, pins.PLUGIN_LOCK) for r in check.PLUGINS]
    + [(check.SITE, p) for p in pins.SITE_FILES]
    + [(check.SITE, pins.SITE_SOURCE)]
)


class Fake(check.GitHub):
    def __init__(self) -> None:
        super().__init__(token=None)
        self.files: dict[tuple[str, str], str] = {(check.ENGINE, "pyproject.toml"): ENGINE_PYPROJECT}
        for repo, path in TARGETS:
            self.files[(repo, path)] = source(WANT) if path == pins.SITE_SOURCE else req(WANT)
        self.reads: list[tuple[str, str, str]] = []  # repo, path, ref
        self.errors: dict[str, str] = {}

    def get(self, path: str):
        for prefix, msg in self.errors.items():
            if path.startswith(prefix):
                raise check.GitHubError(msg)
        repo, _, rest = path[len(f"/repos/{check.OWNER}/") :].partition("/")
        assert rest.startswith("contents/"), path
        file, _, query = rest[len("contents/") :].partition("?")
        ref = urllib.parse.parse_qs(query)["ref"][0]
        self.reads.append((repo, file, ref))
        text = self.files.get((repo, file))
        if text is None:
            return None
        return {"encoding": "base64", "content": base64.b64encode(text.encode()).decode()}

    def send(self, method: str, path: str, body: dict):
        raise AssertionError("pins.py never writes")


def run_pins(gh: Fake, capsys, *extra: str, engine: str = ENGINE) -> tuple[int, str]:
    code = pins.main(["--engine", engine, *extra], gh=gh)
    return code, capsys.readouterr().out


def test_all_pins_equal_prints_one_ok_line_per_file(capsys):
    gh = Fake()
    code, out = run_pins(gh, capsys)
    assert code == 0, out
    lines = [line for line in out.splitlines() if line.endswith(" OK")]
    assert len(lines) == len(TARGETS) == 12
    assert f"chock-catalog requirements/framework.in {WANT} OK" in out
    assert f"chock-catalog requirements/framework.txt {WANT} OK" in out
    for repo in check.PLUGINS:
        assert f"{repo} .github/requirements/framework.txt {WANT} OK" in out
    for path in pins.SITE_FILES:
        assert f"chock-site {path} {WANT} OK" in out
    assert f"chock-site data/agentseam-source/source.json:agentseam_version {WANT} OK" in out
    assert out.rstrip().endswith(f"OK: all 12 pins are agentseam=={WANT}")


def test_reads_each_repo_at_its_default_main_and_the_engine_at_its_commit(capsys):
    gh = Fake()
    run_pins(gh, capsys)
    assert (check.ENGINE, "pyproject.toml", ENGINE) in gh.reads
    assert {ref for repo, _, ref in gh.reads if repo != check.ENGINE} == {"main"}


def test_refs_are_per_repo_group(capsys):
    gh = Fake()
    run_pins(gh, capsys, "--catalog", "c1", "--site", "s1", "--plugins", "p1")
    refs = {(repo, ref) for repo, _, ref in gh.reads if repo != check.ENGINE}
    assert refs == {(check.CATALOG, "c1"), (check.SITE, "s1"), *((r, "p1") for r in check.PLUGINS)}


@pytest.mark.parametrize(("repo", "path"), TARGETS)
def test_one_file_that_differs_is_named_and_fails(repo, path, capsys):
    gh = Fake()
    gh.files[(repo, path)] = source("0.3.5") if path == pins.SITE_SOURCE else req("0.3.5")
    code, out = run_pins(gh, capsys)
    assert code == 1
    assert f"{repo} {path}" in out and "0.3.5 DIFFERS" in out
    assert out.count("DIFFERS") == 1 and out.count(" OK\n") == 11
    mismatch = out.split("MISMATCH:")[1]
    assert f"{repo} {path}" in mismatch and mismatch.count("\n  ") == 1


def test_every_mismatch_is_named(capsys):
    gh = Fake()
    gh.files[(check.CATALOG, "requirements/framework.txt")] = req("0.3.5")
    gh.files[(check.SITE, "requirements-dev.in")] = "agentseam==0.5.0\n"
    code, out = run_pins(gh, capsys)
    assert code == 1
    assert "MISMATCH: 2 of 12 pins" in out
    assert "chock-catalog requirements/framework.txt: 0.3.5 differs" in out
    assert "chock-site requirements-dev.in: 0.5.0 differs" in out


@pytest.mark.parametrize(("repo", "path"), TARGETS)
def test_a_missing_file_is_a_failure_that_names_it(repo, path, capsys):
    gh = Fake()
    del gh.files[(repo, path)]
    code, out = run_pins(gh, capsys)
    assert code == 1
    assert f"{repo} {path}" in out and "FAILED (no such file at main)" in out


@pytest.mark.parametrize(
    ("text", "why"),
    [
        ("pyyaml==6.0.2\n", "pins no agentseam==<version>"),
        ("agentseam>=0.4\n", "pins no agentseam==<version>"),
        ("# agentseam==0.4.1\n", "pins no agentseam==<version>"),
        ("agentseam==0.4.1\nagentseam==0.3.5\n", "pins more than one version: 0.3.5, 0.4.1"),
    ],
)
def test_a_file_that_pins_nothing_or_two_versions_fails(text, why, capsys):
    gh = Fake()
    gh.files[(check.SITE, "requirements-build.txt")] = text
    code, out = run_pins(gh, capsys)
    assert code == 1
    assert f"chock-site requirements-build.txt FAILED ({why})" in out


@pytest.mark.parametrize(
    "text", ["not json", "[]", json.dumps({"agentseam_ref": "abc"}), json.dumps({"agentseam_version": 4})]
)
def test_site_source_without_a_version_string_fails(text, capsys):
    gh = Fake()
    gh.files[(check.SITE, pins.SITE_SOURCE)] = text
    code, out = run_pins(gh, capsys)
    assert code == 1
    assert "source.json:agentseam_version FAILED (pins no agentseam==<version>)" in out


@pytest.mark.parametrize(
    ("pyproject", "message"),
    [
        ('[project]\ndependencies = ["agentseam @ git+https://github.com/x/agentseam@abc"]\n', "direct reference"),
        ('[project]\ndependencies = ["agentseam>=0.4"]\n', "not agentseam==<version>"),
        (
            (
                '[project]\ndependencies = ["agentseam==0.4.1"]\n'
                '[project.optional-dependencies]\nx = ["agentseam==0.3.5"]\n'
            ),
            "not one version",
        ),
        ('[project]\ndependencies = ["pyyaml"]\n', "pins agentseam to nothing"),
        ("not toml [", "no [project] table"),
    ],
)
def test_an_engine_without_one_exact_pin_is_refused_before_anything_is_compared(pyproject, message, capsys):
    gh = Fake()
    gh.files[(check.ENGINE, "pyproject.toml")] = pyproject
    code, out = run_pins(gh, capsys)
    assert code == 1
    assert out.startswith("REFUSED:") and message in out
    assert [r for r in gh.reads if r[0] != check.ENGINE] == []


def test_no_engine_pyproject_is_refused(capsys):
    gh = Fake()
    del gh.files[(check.ENGINE, "pyproject.toml")]
    code, out = run_pins(gh, capsys)
    assert code == 1 and f"no pyproject.toml at {ENGINE}" in out


def test_an_api_error_is_refused_and_names_the_repo(capsys):
    gh = Fake()
    gh.errors[f"/repos/{check.OWNER}/{check.SITE}/"] = "GET: HTTP 403"
    code, out = run_pins(gh, capsys)
    assert code == 1 and f"REFUSED: {check.SITE}: GitHub API error" in out and "HTTP 403" in out


@pytest.mark.parametrize("engine", ["main", "abc123", sha("x").upper(), sha("x") + "0"])
def test_engine_must_be_a_full_commit(engine, capsys):
    with pytest.raises(SystemExit) as exc:
        pins.main(["--engine", engine], gh=Fake())
    assert exc.value.code == 2
    assert "40-character" in capsys.readouterr().err


def test_engine_is_required(capsys):
    with pytest.raises(SystemExit) as exc:
        pins.main([], gh=Fake())
    assert exc.value.code == 2


def test_plugins_publish_reads_the_engine_pin_through_the_shared_code():
    import plugins

    gh = Fake()
    assert plugins.Refused is pins.Refused
    assert plugins.Plugins(gh, sha("c"), ENGINE, dry_run=True).engine_agentseam() == WANT
