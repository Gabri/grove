"""git_ops against a real temp repo pair (origin + clone)."""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from grove import git_ops


def _git(args, cwd):
    subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True, text=True)


@pytest.fixture
def repo_pair(tmp_path: Path):
    origin = tmp_path / "origin.git"
    origin.mkdir()
    _git(["init", "--bare", "-b", "main"], origin)

    work = tmp_path / "work"
    git_ops.clone(str(origin), work)
    _git(["config", "user.email", "t@t"], work)
    _git(["config", "user.name", "t"], work)
    (work / "a.txt").write_text("1\n")
    _git(["add", "."], work)
    _git(["commit", "-m", "init"], work)
    _git(["push", "-u", "origin", "main"], work)

    clone = tmp_path / "clone"
    git_ops.clone(str(origin), clone)
    _git(["config", "user.email", "t@t"], clone)
    _git(["config", "user.name", "t"], clone)
    return origin, work, clone


def test_is_git_repo(tmp_path, repo_pair):
    _, work, _ = repo_pair
    assert git_ops.is_git_repo(work)
    assert not git_ops.is_git_repo(tmp_path)


def test_synced(repo_pair):
    _, _, clone = repo_pair
    st = git_ops.sync_status(clone)
    assert st.is_synced
    assert st.branch == "main"
    assert st.ahead == 0 and st.behind == 0


def test_dirty(repo_pair):
    _, _, clone = repo_pair
    (clone / "a.txt").write_text("changed\n")
    st = git_ops.sync_status(clone)
    assert st.dirty
    assert not st.is_synced


def test_untracked_only_is_not_out_of_sync(repo_pair):
    """Untracked files don't block a pull and stash ignores them: not dirty."""
    _, _, clone = repo_pair
    (clone / "synced").mkdir()
    (clone / "synced" / "x.txt").write_text("x\n")
    st = git_ops.sync_status(clone)
    assert not st.dirty
    assert st.untracked == 1
    assert st.is_synced


def test_normalize_remote_url_variants():
    n = git_ops.normalize_remote_url
    same = {
        n("https://gitlab.com/grp/repo.git"),
        n("https://oauth2:tok@gitlab.com/grp/repo.git"),
        n("git@gitlab.com:grp/repo.git"),
        n("ssh://git@gitlab.com/grp/repo.git"),
        n("https://gitlab.com/grp/repo"),
        n("https://gitlab.com/grp/repo/"),
    }
    assert same == {"gitlab.com/grp/repo"}
    assert n(None) is None
    assert n("") is None
    # different repos must not collapse
    assert n("https://h/a.git") != n("https://h/b.git")


def test_get_origin_url(repo_pair):
    _, _, clone = repo_pair
    url = git_ops.get_origin_url(clone)
    assert url is not None and url.endswith("origin.git")


def test_behind_then_update(repo_pair):
    _, work, clone = repo_pair
    # advance origin via work
    (work / "b.txt").write_text("2\n")
    _git(["add", "."], work)
    _git(["commit", "-m", "second"], work)
    _git(["push"], work)

    st = git_ops.sync_status(clone, do_fetch=True)
    assert st.behind == 1
    assert not st.is_synced

    git_ops.update(clone)
    st2 = git_ops.sync_status(clone)
    assert st2.is_synced


def test_fetch_failure_is_reported_not_synced(repo_pair):
    """A failing fetch must not leave the repo looking synced on stale refs."""
    _, _, clone = repo_pair
    st = git_ops.sync_status(
        clone, do_fetch=True, fetch_url="/nonexistent/grove-nope.git"
    )
    assert st.fetch_error
    assert not st.fetched
    assert not st.is_synced


def test_unfetched_status_is_not_verified(repo_pair):
    """Without a fetch, ahead/behind come from stale local refs: flag it."""
    _, work, clone = repo_pair
    (work / "e.txt").write_text("5\n")
    _git(["add", "."], work)
    _git(["commit", "-m", "fifth"], work)
    _git(["push"], work)
    st = git_ops.sync_status(clone)
    assert st.behind == 0 and not st.fetched  # stale view
    st = git_ops.sync_status(clone, do_fetch=True)
    assert st.fetched and st.behind == 1


def test_empty_repo_is_not_an_error(tmp_path):
    origin = tmp_path / "empty.git"
    origin.mkdir()
    _git(["init", "--bare", "-b", "main"], origin)
    clone = tmp_path / "c"
    git_ops.clone(str(origin), clone)
    st = git_ops.sync_status(clone, do_fetch=True, fetch_url=str(origin))
    assert st.error is None and st.fetch_error is None
    assert st.empty
    assert st.branch == "main"
    assert st.is_synced


def test_latest_tag_fetched_and_reported(repo_pair):
    origin, work, clone = repo_pair
    _git(["tag", "1.0.9"], work)
    (work / "t.txt").write_text("t\n")
    _git(["add", "."], work)
    _git(["commit", "-m", "after tag"], work)
    _git(["tag", "-a", "1.0.10", "-m", "rel"], work)
    _git(["push", "--tags"], work)
    _git(["push"], work)
    # URL fetch must bring tags too (refspec-only fetches skip them)
    st = git_ops.sync_status(clone, do_fetch=True, fetch_url=str(origin))
    assert st.tag == "1.0.10"  # version sort, not lexicographic
    assert not st.tag_in_head  # clone is behind: newest tag not checked out
    git_ops.update(clone, fetch_url=str(origin))
    st = git_ops.sync_status(clone)
    assert st.tag == "1.0.10" and st.tag_in_head and st.tag_ahead == 0
    _git(["config", "user.email", "t@t"], clone)
    _git(["config", "user.name", "t"], clone)
    (clone / "u.txt").write_text("u\n")
    _git(["add", "."], clone)
    _git(["commit", "-m", "unreleased"], clone)
    st = git_ops.sync_status(clone)
    assert st.tag_ahead == 1


def _git_out(args, cwd) -> str:
    out = subprocess.run(
        ["git", *args], cwd=cwd, check=True, capture_output=True, text=True
    )
    return out.stdout.strip()


def test_update_via_fetch_url(repo_pair):
    """update(fetch_url=...) bypasses the configured remote entirely."""
    origin, work, clone = repo_pair
    (work / "c.txt").write_text("3\n")
    _git(["add", "."], work)
    _git(["commit", "-m", "third"], work)
    _git(["push"], work)
    # break the configured origin to prove fetch_url is what's used
    _git(["remote", "set-url", "origin", "git@invalid.example:nope.git"], clone)

    git_ops.update(clone, fetch_url=str(origin))
    assert _git_out(["rev-parse", "HEAD"], work) == _git_out(
        ["rev-parse", "HEAD"], clone
    )


def test_update_no_upstream_falls_back(repo_pair):
    """A clone whose branch has no tracking info still ff-updates."""
    origin, work, clone = repo_pair
    (work / "d.txt").write_text("4\n")
    _git(["add", "."], work)
    _git(["commit", "-m", "fourth"], work)
    _git(["push"], work)
    _git(["branch", "--unset-upstream"], clone)

    git_ops.update(clone)
    st = git_ops.sync_status(clone)
    assert st.is_synced  # upstream restored + fast-forwarded


def test_scrub_secrets():
    s = git_ops.scrub_secrets
    assert (
        s("fatal: https://oauth2:glpat-abc123@gitlab.com/x.git failed")
        == "fatal: https://oauth2:***@gitlab.com/x.git failed"
    )
    assert ":sekrit@" not in s("https://x-access-token:sekrit@github.com/a/b")
    # URLs without credentials pass through untouched
    assert s("https://gitlab.com/x.git") == "https://gitlab.com/x.git"
