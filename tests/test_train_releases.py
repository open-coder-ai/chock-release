"""release.py releases: one GitHub release per train repo, against a fake GitHub. Nothing touches the network."""

from __future__ import annotations

import urllib.parse

import pytest
import yaml

import check
import release
from conftest import ROOT, VERSION, World, sha

TAG = f"v{VERSION}"
ALL = set(check.TRAIN)
OURS = ALL - {check.ENGINE}  # chock's own release workflow makes the engine's release


class Releases(World):
    """A consistent train, tagged, with a release list per repo that POSTs add to."""

    def __init__(self) -> None:
        super().__init__()
        self.releases: dict[str, list[dict]] = {}
        self.writes: list[tuple[str, str, dict]] = []
        self.refuse_post: set[str] = set()
        self.appear_on_post: set[str] = set()  # repo -> another writer makes the release just before ours

    def get(self, path):
        repo = path.split("/")[3]
        rest, _, query = path.partition("?")
        if rest.endswith(f"/{repo}/releases"):
            for prefix, msg in self.errors.items():
                if path.startswith(prefix):
                    raise check.GitHubError(msg)
            if repo in self.missing_repos:
                return None
            params = urllib.parse.parse_qs(query)
            size, page = int(params["per_page"][0]), int(params["page"][0])
            return self.releases.get(repo, [])[(page - 1) * size : page * size]
        return super().get(path)

    def send(self, method, path, body):
        self.writes.append((method, path, body))
        repo = path.split("/")[3]
        if repo in self.appear_on_post:
            self.releases.setdefault(repo, []).append({"tag_name": body["tag_name"], "draft": False})
            raise check.GitHubError(f"{method} {path}: HTTP 422")
        if repo in self.refuse_post:
            raise check.GitHubError(f"{method} {path}: HTTP 403")
        self.releases.setdefault(repo, []).append({"tag_name": body["tag_name"], "draft": False})
        return {}


@pytest.fixture
def train(monkeypatch) -> Releases:
    w = Releases()
    w.__dict__.update({k: v for k, v in World.consistent().__dict__.items() if k != "writes"})
    for repo in check.TRAIN:
        w.tags[repo] = {"object": {"type": "commit", "sha": w.commits[repo]}}
    monkeypatch.setattr(release, "GitHubWriter", lambda token=None: w)
    return w


def releases(tmp_path, world, *flags: str) -> int:
    path = tmp_path / f"{VERSION}.yaml"
    path.write_text(yaml.safe_dump(world.manifest(), sort_keys=False), encoding="utf-8")
    return release.main(["releases", str(path), "--version", VERSION, *flags])


def posted(world) -> dict[str, dict]:
    return {path.split("/")[3]: body for _, path, body in world.writes}


def test_creates_one_release_for_every_train_repo_but_the_engine(tmp_path, train, capsys):
    assert releases(tmp_path, train) == 0
    assert set(posted(train)) == OURS and len(train.writes) == len(OURS)
    assert all(m == "POST" and p.endswith("/releases") for m, p, _ in train.writes)
    body = posted(train)["chock-site"]
    assert body["tag_name"] == TAG and body["name"] == f"chock-site {TAG}"
    assert train.commits["chock-site"] in body["body"]
    assert f"https://pypi.org/project/chock/{VERSION}/" in body["body"]
    assert "target_commitish" not in body
    assert f"chock-site: {TAG} release created" in capsys.readouterr().out


def test_a_second_run_creates_nothing(tmp_path, train, capsys):
    assert releases(tmp_path, train) == 0
    train.writes.clear()
    capsys.readouterr()
    assert releases(tmp_path, train) == 0
    assert train.writes == []
    assert capsys.readouterr().out.count("already exists, left alone") == len(OURS)


@pytest.mark.parametrize("existing", [[], [{"tag_name": TAG, "draft": False}], [{"tag_name": TAG, "draft": True}]])
def test_the_engine_is_never_posted_to(tmp_path, train, capsys, existing):
    train.releases[check.ENGINE] = list(existing)
    train.errors[f"/repos/open-coder-ai/{check.ENGINE}/releases"] = "a real run does not read it"
    assert releases(tmp_path, train) == 0
    assert set(posted(train)) == OURS
    assert f"{check.ENGINE}: not handled here, its own release workflow makes that release\n" in capsys.readouterr().out


@pytest.mark.parametrize(
    ("existing", "said"),
    [
        ([], "none yet"),
        ([{"tag_name": TAG, "draft": False}], "one exists"),
        ([{"tag_name": TAG, "draft": True}], "a draft exists"),
    ],
)
def test_dry_run_says_whether_the_engine_has_a_release(tmp_path, train, capsys, existing, said):
    train.releases[check.ENGINE] = existing
    assert releases(tmp_path, train, "--dry-run") == 0
    assert train.writes == []
    line = f"{check.ENGINE}: not handled here, its own release workflow makes that release ({TAG}: {said})\n"
    assert line in capsys.readouterr().out


def test_an_existing_release_is_left_alone(tmp_path, train, capsys):
    train.releases["chock-site"] = [{"tag_name": TAG, "draft": False}]
    assert releases(tmp_path, train) == 0
    assert set(posted(train)) == OURS - {"chock-site"}
    assert f"chock-site: {TAG} release already exists, left alone" in capsys.readouterr().out


def test_a_draft_is_left_alone_and_named(tmp_path, train, capsys):
    train.releases["chock-catalog"] = [{"tag_name": TAG, "draft": True}]
    assert releases(tmp_path, train) == 0
    assert "chock-catalog" not in posted(train)
    assert f"chock-catalog: {TAG} release exists only as a draft, left alone" in capsys.readouterr().out


def test_an_existing_release_on_a_later_page_is_found(tmp_path, train):
    old = [{"tag_name": f"v0.0.{n}", "draft": False} for n in range(100)]
    train.releases["chock-site"] = [*old, {"tag_name": TAG, "draft": False}]
    assert releases(tmp_path, train) == 0
    assert "chock-site" not in posted(train)


def test_a_refused_create_is_reported_and_the_rest_are_still_made(tmp_path, train, capsys):
    train.refuse_post = {"chock-codex-plugins"}
    assert releases(tmp_path, train) == 1
    assert set(posted(train)) == OURS
    assert all(m == "POST" and p.endswith("/releases") for m, p, _ in train.writes)  # no tag moved or deleted
    captured = capsys.readouterr()
    assert "chock-codex-plugins: FAILED:" in captured.err and "HTTP 403" in captured.err
    assert "releases: failed for chock-codex-plugins" in captured.err
    assert f"chock-example: {TAG} release created" in captured.out


def test_a_release_made_by_someone_else_meanwhile_is_not_a_failure(tmp_path, train, capsys):
    train.appear_on_post = {"chock-catalog"}
    assert releases(tmp_path, train) == 0
    assert f"chock-catalog: {TAG} release already exists, left alone" in capsys.readouterr().out


def test_an_unreadable_release_list_creates_nothing_for_that_repo(tmp_path, train, capsys):
    train.errors["/repos/open-coder-ai/chock-site/releases"] = "GET releases: HTTP 500"
    assert releases(tmp_path, train) == 1
    assert set(posted(train)) == OURS - {"chock-site"}
    assert "chock-site: FAILED: GET releases: HTTP 500" in capsys.readouterr().err


def test_a_release_list_that_is_not_a_list_is_a_failure(tmp_path, train, capsys):
    original = train.get
    train.get = lambda p: {"message": "nope"} if "/chock-site/releases?" in p else original(p)
    assert releases(tmp_path, train) == 1
    assert "chock-site" not in posted(train)
    assert "chock-site: FAILED: cannot read its releases" in capsys.readouterr().err


def test_never_creates_a_release_for_a_missing_tag(tmp_path, train, capsys):
    # GitHub would make the tag itself, at the default branch head.
    del train.tags["chock-example"]
    assert releases(tmp_path, train) == 1
    assert "chock-example" not in posted(train)
    assert f"chock-example: FAILED: no tag {TAG}" in capsys.readouterr().err


def test_a_tag_at_another_commit_refuses_before_any_write(tmp_path, train):
    train.tags["chock"] = {"object": {"type": "commit", "sha": sha("elsewhere")}}
    assert releases(tmp_path, train) == 1
    assert train.writes == []


def test_dry_run_lists_what_it_would_create_and_writes_nothing(tmp_path, train, capsys):
    train.tags.clear()  # before the release: nothing is tagged yet
    train.releases["chock-site"] = [{"tag_name": TAG, "draft": False}]
    assert releases(tmp_path, train, "--dry-run") == 0
    assert train.writes == []
    out = capsys.readouterr().out
    assert f"chock-site: {TAG} release already exists, left alone" in out
    for repo in OURS - {"chock-site"}:
        assert f"{repo}: {TAG} release would be created" in out


def test_dry_run_reports_a_repo_it_cannot_read(tmp_path, train):
    train.errors["/repos/open-coder-ai/chock-site/releases"] = "GET releases: HTTP 403"
    assert releases(tmp_path, train, "--dry-run") == 1
    assert train.writes == []


@pytest.mark.parametrize("step", ["build", "tag", "site", "pypi", "verify", "summary"])
def test_dry_run_is_refused_on_every_other_step(tmp_path, train, step):
    # A flag a writing step ignored would write for real.
    with pytest.raises(SystemExit) as exc:
        release.main([step, str(tmp_path / f"{VERSION}.yaml"), "--version", VERSION, "--dry-run"])
    assert exc.value.code == 2
    assert train.writes == []


# The workflow ------------------------------------------------------------------------


def jobs() -> dict:
    return yaml.safe_load((ROOT / ".github" / "workflows" / "release.yml").read_text(encoding="utf-8"))["jobs"]


def runs(job: str) -> list[dict]:
    return [s for s in jobs()[job]["steps"] if "release.py releases" in s.get("run", "")]


def test_workflow_creates_the_releases_after_the_tags_with_the_app_token():
    steps = jobs()["release"]["steps"]
    [step] = runs("release")
    tag = next(s for s in steps if "release.py tag" in s.get("run", ""))
    assert steps.index(step) > steps.index(tag)
    assert "--dry-run" not in step["run"]
    assert step["env"]["GITHUB_TOKEN"] == "${{ steps.app.outputs.token }}"


def test_workflow_dry_run_lists_the_releases_read_only():
    [step] = runs("check")
    assert "--dry-run" in step["run"]
    assert step["env"]["GITHUB_TOKEN"] == "${{ github.token }}"
    assert jobs()["check"]["permissions"] == {"contents": "read"}


def test_workflow_permissions_are_not_widened():
    assert {name: job["permissions"] for name, job in jobs().items()} == {
        "check": {"contents": "read"},
        "release": {"contents": "read"},
        "publish-summary": {"contents": "write"},
    }
    mint = next(s for s in jobs()["release"]["steps"] if s.get("id") == "app")
    assert {k: v for k, v in mint["with"].items() if k.startswith("permission-")} == {"permission-contents": "write"}
