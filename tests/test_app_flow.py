"""End-to-end TUI flows driven headless via Textual's Pilot."""

from __future__ import annotations

from pathlib import Path
from unittest.mock import patch

from textual.widgets import Input, TextArea, Tree

from grove import vault as vaultmod
from grove.app import GroveApp
from grove.models import NodeKind, ProviderCred, RemoteNode, Workspace
from grove.screens import (
    CreateVaultScreen,
    CredentialFormScreen,
    TextPromptScreen,
    UnlockScreen,
    WorkspaceFormScreen,
    WorkspaceManagerScreen,
    parse_root_url,
)


def _seed_vault(path: Path) -> None:
    v = vaultmod.create("secret-pw", path)
    ws = Workspace(name="clientx", clone_base=str(path.parent / "repos"))
    ws.providers.append(
        ProviderCred("gitlab", "work", "glpat-x", roots=[{"group": "clientx"}])
    )
    v.data.workspaces.append(ws)
    v.data.active_workspace = "clientx"
    v.save()


def _fake_discover(_config):
    root = RemoteNode(NodeKind.GROUP, "clientx", "clientx", "gitlab")
    root.children.append(
        RemoteNode(NodeKind.REPO, "r1", "clientx/r1", "gitlab", clone_url="x")
    )
    return [root]


def test_parse_root_url():
    # public gitlab: deep group path, no base_url needed
    assert parse_root_url(
        "gitlab", "https://gitlab.com/maggiolispa/delivery/area/maggioli/azure"
    ) == ({"group": "maggiolispa/delivery/area/maggioli/azure"}, None)
    # self-hosted gitlab: host becomes base_url
    assert parse_root_url("gitlab", "https://gitlab.client.com/team/platform") == (
        {"group": "team/platform"},
        "https://gitlab.client.com",
    )
    # bare path and explicit key=value still work
    assert parse_root_url("gitlab", "team/x") == ({"group": "team/x"}, None)
    assert parse_root_url("gitlab", "org=acme") == ({"org": "acme"}, None)
    # github public org / user, and enterprise host -> /api/v3
    assert parse_root_url("github", "https://github.com/orgs/acme") == (
        {"org": "acme"},
        None,
    )
    assert parse_root_url("github", "https://github.com/users/me") == (
        {"user": "me"},
        None,
    )
    assert parse_root_url("github", "https://gh.corp.com/acme") == (
        {"org": "acme"},
        "https://gh.corp.com/api/v3",
    )
    # bitbucket workspace
    assert parse_root_url("bitbucket", "https://bitbucket.org/myteam/repo") == (
        {"workspace": "myteam"},
        None,
    )


async def test_credential_form_parses_pasted_url(tmp_path):
    """Pasting a self-hosted URL fills base_url + group with no manual fields."""
    vpath = tmp_path / "vault.enc"
    _seed_vault(vpath)
    with patch("grove.app.discover_remote", _fake_discover):
        app = GroveApp(vpath)
        async with app.run_test(size=(120, 50)) as pilot:
            await pilot.pause()
            app.screen.query_one("#pw", Input).value = "secret-pw"
            await pilot.press("enter")
            await pilot.pause()
            await app.workers.wait_for_complete()
            await pilot.pause()

            # open workspace edit form (now unified: name+folder+protocol+keys)
            await pilot.press("w")
            await pilot.pause()
            await pilot.press("e")
            await pilot.pause()
            assert isinstance(app.screen, WorkspaceFormScreen)
            # open add-key sub-modal via ctrl+a
            await pilot.press("ctrl+a")
            await pilot.pause()
            assert isinstance(app.screen, CredentialFormScreen)
            app.screen.query_one("#label", Input).value = "work"
            app.screen.query_one("#token", Input).value = "glpat-z"
            app.screen.query_one("#roots", TextArea).text = (
                "https://gitlab.client.com/team/platform"
            )
            await pilot.click("#ok")
            await pilot.pause()
            # back in WorkspaceFormScreen — save
            assert isinstance(app.screen, WorkspaceFormScreen)
            await pilot.click("#ok")
            await pilot.pause()

            cred = next(
                p
                for p in app.vault.data.get_workspace("clientx").providers
                if p.provider == "gitlab"
            )
            assert cred.base_url == "https://gitlab.client.com"
            assert cred.roots == [{"group": "team/platform"}]


async def test_rename_workspace(tmp_path):
    vpath = tmp_path / "vault.enc"
    _seed_vault(vpath)
    with patch("grove.app.discover_remote", _fake_discover):
        app = GroveApp(vpath)
        async with app.run_test(size=(120, 50)) as pilot:
            await pilot.pause()
            app.screen.query_one("#pw", Input).value = "secret-pw"
            await pilot.press("enter")
            await pilot.pause()
            await app.workers.wait_for_complete()
            await pilot.pause()

            await pilot.press("w")
            await pilot.pause()
            assert isinstance(app.screen, WorkspaceManagerScreen)
            await pilot.press("e")
            await pilot.pause()
            assert isinstance(app.screen, WorkspaceFormScreen)
            app.screen.query_one("#name", Input).value = "renamed"
            await pilot.click("#ok")
            await pilot.pause()

            assert app.vault.data.get_workspace("renamed") is not None
            assert app.vault.data.get_workspace("clientx") is None
            assert app.vault.data.active_workspace == "renamed"


async def test_copy_workspace(tmp_path):
    vpath = tmp_path / "vault.enc"
    _seed_vault(vpath)
    with patch("grove.app.discover_remote", _fake_discover):
        app = GroveApp(vpath)
        async with app.run_test(size=(120, 50)) as pilot:
            await pilot.pause()
            app.screen.query_one("#pw", Input).value = "secret-pw"
            await pilot.press("enter")
            await pilot.pause()
            await app.workers.wait_for_complete()
            await pilot.pause()

            await pilot.press("w")
            await pilot.pause()
            assert isinstance(app.screen, WorkspaceManagerScreen)
            await pilot.press("c")
            await pilot.pause()
            # copy opens WorkspaceFormScreen pre-filled with "copy-of-clientx"
            assert isinstance(app.screen, WorkspaceFormScreen)
            assert app.screen.query_one("#name", Input).value == "copy-of-clientx"
            # change name to something else
            app.screen.query_one("#name", Input).value = "clientx-2"
            await pilot.click("#ok")
            await pilot.pause()

            assert app.vault.data.get_workspace("clientx") is not None  # original kept
            assert app.vault.data.get_workspace("clientx-2") is not None
            copy_ws = app.vault.data.get_workspace("clientx-2")
            assert copy_ws.providers[0].token == "glpat-x"  # copied key

            # duplicate name must be rejected: try copy again expecting conflict
            assert isinstance(app.screen, WorkspaceManagerScreen)
            await pilot.press("c")
            await pilot.pause()
            assert isinstance(app.screen, WorkspaceFormScreen)
            app.screen.query_one("#name", Input).value = "clientx-2"
            await pilot.click("#ok")
            await pilot.pause()
            # error notification; workspace list unchanged (still no clientx-2 duplicate)
            assert (
                len([w for w in app.vault.data.workspaces if w.name == "clientx-2"]) == 1
            )


async def test_unlock_activate_discover(tmp_path):
    vpath = tmp_path / "vault.enc"
    _seed_vault(vpath)
    with patch("grove.app.discover_remote", _fake_discover):
        app = GroveApp(vpath)
        async with app.run_test(size=(120, 50)) as pilot:
            await pilot.pause()
            assert isinstance(app.screen, UnlockScreen)
            app.screen.query_one("#pw", Input).value = "secret-pw"
            await pilot.press("enter")
            await pilot.pause()
            await app.workers.wait_for_complete()
            await pilot.pause()

            assert app.vault is not None and app.config is not None
            assert app.vault.data.active().name == "clientx"
            # NEW-detection state persisted into the workspace
            # (key prefers the normalised clone URL: "gitlab@<norm-url>")
            assert "gitlab@x" in app.vault.data.active().known_repos

            labels: list[str] = []

            def collect(node):
                for c in node.children:
                    labels.append(str(c.label))
                    collect(c)

            collect(app.query_one("#tree", Tree).root)
            assert any("r1" in lbl for lbl in labels)
            # loader is cleared once discovery finishes
            assert app.query_one("#tree", Tree).loading is False


def _git(args, cwd):
    import subprocess

    subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True)


async def test_discover_auto_fetches_and_enter_explains_error(tmp_path):
    """Discovery must verify against the remote (stale local refs looked
    'synced'), and enter on a red repo must say why it failed."""
    from grove import git_ops
    from grove.screens import RepoInfoScreen

    vpath = tmp_path / "vault.enc"
    _seed_vault(vpath)
    repos = tmp_path / "repos"
    good_origin = tmp_path / "good.git"
    good_origin.mkdir()
    _git(["init", "--bare", "-b", "main"], good_origin)
    seed = tmp_path / "seed"
    git_ops.clone(str(good_origin), seed)
    _git(["-c", "user.email=t@t", "-c", "user.name=t", "commit",
          "--allow-empty", "-m", "init"], seed)
    _git(["push", "origin", "main"], seed)
    git_ops.clone(str(good_origin), repos / "clientx" / "good")
    # remote moves on after our clone: local refs are now stale
    _git(["-c", "user.email=t@t", "-c", "user.name=t", "commit",
          "--allow-empty", "-m", "two"], seed)
    _git(["push", "origin", "main"], seed)
    # a repo whose remote vanished -> fetch fails
    gone_origin = tmp_path / "gone.git"
    _git(["clone", "--bare", str(good_origin), str(gone_origin)], tmp_path)
    git_ops.clone(str(gone_origin), repos / "clientx" / "gone")
    import shutil

    shutil.rmtree(gone_origin)
    # matched to the remote tree by origin URL, so keep the original URL
    def fake(_config):
        root = RemoteNode(NodeKind.GROUP, "clientx", "clientx", "gitlab")
        for name, origin in (("good", good_origin), ("gone", gone_origin)):
            root.children.append(
                RemoteNode(NodeKind.REPO, name, f"clientx/{name}", "gitlab",
                           clone_url=str(origin))
            )
        return [root]

    with patch("grove.app.discover_remote", fake):
        app = GroveApp(vpath)
        async with app.run_test(size=(120, 50)) as pilot:
            await pilot.pause()
            app.screen.query_one("#pw", Input).value = "secret-pw"
            await pilot.press("enter")
            for _ in range(20):  # discovery, then the automatic fetch
                await app.workers.wait_for_complete()
                await pilot.pause()
                if all(r.status and (r.status.fetched or r.status.fetch_error)
                       for r in app.forest.iter_repos()):
                    break

            by_name = {r.name: r for r in app.forest.iter_repos()}
            assert by_name["good"].status.fetched
            assert by_name["good"].status.behind == 1
            assert by_name["good"].state.value == "out_of_sync"
            assert by_name["gone"].state.value == "error"
            assert by_name["gone"].status.fetch_error

            tree = app.query_one("#tree", Tree)
            tree.focus()
            for line in range(tree.last_line + 1):
                tree.cursor_line = line
                node = tree.cursor_node
                if node and node.data and node.data.name == "gone":
                    break
            await pilot.press("enter")
            await pilot.pause()
            assert isinstance(app.screen, RepoInfoScreen)
            body = str(app.screen._body)
            assert "git fetch failed" in body
            assert "what to do" in body
            await pilot.press("escape")
            await pilot.pause()
            assert not isinstance(app.screen, RepoInfoScreen)


async def test_update_all_on_top_level_repo_targets_its_folder(tmp_path):
    """U on a repo sitting at the top of a flattened single root must act on
    the whole folder (with confirm), not just on the focused repo."""
    from grove.screens import ConfirmScreen

    vpath = tmp_path / "vault.enc"
    _seed_vault(vpath)

    def fake(_config):
        root = RemoteNode(NodeKind.GROUP, "clientx", "clientx", "gitlab")
        for n in ("a", "b", "c"):
            root.children.append(
                RemoteNode(NodeKind.REPO, n, f"clientx/{n}", "gitlab",
                           clone_url=f"https://h/{n}.git",
                           archived=(n == "c"))
            )
        sub = RemoteNode(NodeKind.GROUP, "sub", "clientx/sub", "gitlab")
        sub.children.append(
            RemoteNode(NodeKind.REPO, "d", "clientx/sub/d", "gitlab",
                       clone_url="https://h/d.git")
        )
        root.children.append(sub)
        return [root]

    with patch("grove.app.discover_remote", fake):
        app = GroveApp(vpath)
        async with app.run_test(size=(120, 50)) as pilot:
            await pilot.pause()
            app.screen.query_one("#pw", Input).value = "secret-pw"
            await pilot.press("enter")
            await app.workers.wait_for_complete()
            await pilot.pause()
            tree = app.query_one("#tree", Tree)
            tree.focus()
            for line in range(tree.last_line + 1):
                tree.cursor_line = line
                if tree.cursor_node and tree.cursor_node.data.name == "a":
                    break
            assert tree.cursor_node.parent.data is None  # top level, flattened
            await pilot.press("U")
            await pilot.pause()
            assert isinstance(app.screen, ConfirmScreen)
            body = app.screen._body
            assert "clientx" in app.screen._title
            assert "clone 3 missing" in body  # a, b + sub/d; archived c skipped
            assert "1 archived" in body

            # inside a subfolder: only that folder
            await pilot.press("escape")
            await pilot.pause()
            for line in range(tree.last_line + 1):
                tree.cursor_line = line
                if tree.cursor_node and tree.cursor_node.data.name == "d":
                    break
            await pilot.press("U")
            await pilot.pause()
            assert "sub" in app.screen._title
            assert "clone 1 missing" in app.screen._body


async def test_one_operation_at_a_time_while_update_all_runs(tmp_path):
    """f during U must not start a concurrent fetch on the same repos; r is
    queued until U ends; esc stops U after the repo in progress."""
    import threading

    from grove import app as appmod
    from grove.models import NodeState, SyncStatus
    from grove.screens import ConfirmScreen

    vpath = tmp_path / "vault.enc"
    _seed_vault(vpath)
    discover_calls = []

    def fake(_config):
        discover_calls.append(1)
        root = RemoteNode(NodeKind.GROUP, "clientx", "clientx", "gitlab")
        for n in ("a", "b", "c"):
            root.children.append(
                RemoteNode(NodeKind.REPO, n, f"clientx/{n}", "gitlab",
                           clone_url=f"https://h/{n}.git")
            )
        return [root]

    gate = threading.Event()
    updated: list[str] = []
    fetched: list[str] = []

    def slow_update(path, **_kw):
        updated.append(path.name)
        gate.wait(10)

    def fake_status(path, do_fetch=False, **_kw):
        if do_fetch:
            fetched.append(path.name)
        return SyncStatus(branch="main", fetched=do_fetch)

    with patch("grove.app.discover_remote", fake), \
         patch.object(appmod.git_ops, "update", slow_update), \
         patch.object(appmod.git_ops, "sync_status", fake_status):
        app = GroveApp(vpath)
        async with app.run_test(size=(120, 50)) as pilot:
            await pilot.pause()
            app.screen.query_one("#pw", Input).value = "secret-pw"
            await pilot.press("enter")
            await app.workers.wait_for_complete()
            await pilot.pause()
            for r in app.forest.iter_repos():  # pretend: cloned, behind
                r.local_path = tmp_path / r.name
                r.state = NodeState.OUT_OF_SYNC
                r.status = SyncStatus(branch="main", behind=1, fetched=True)
            msgs: list[str] = []
            orig = app.log_msg
            app.log_msg = lambda m, markup=False: (msgs.append(m), orig(m, markup))

            app.query_one("#tree", Tree).focus()
            await pilot.press("U")
            await pilot.pause()
            assert isinstance(app.screen, ConfirmScreen)
            await pilot.click("#ok")
            for _ in range(50):
                await pilot.pause()
                if updated:
                    break
            assert updated == ["a"] and app._busy == "update/clone"

            await pilot.press("f")  # refused: no concurrent fetch
            await pilot.pause()
            assert any("Busy: update/clone" in m for m in msgs)
            await pilot.press("r")  # queued
            await pilot.pause()
            assert app._queued_refresh
            await pilot.press("escape")  # stop after current repo
            await pilot.pause()
            await pilot.click("#ok")
            await pilot.pause()

            gate.set()
            for _ in range(100):
                await app.workers.wait_for_complete()
                await pilot.pause()
                if app._busy is None and len(discover_calls) == 2:
                    break
            assert updated == ["a"]  # b, c not pulled after stop
            assert not fetched or set(fetched) <= {"a", "b", "c"}
            assert any(m == "Stopped." for m in msgs)
            assert len(discover_calls) == 2  # queued refresh ran afterwards
            assert app._busy is None and not app._queued_refresh


async def test_set_clone_base(tmp_path):
    vpath = tmp_path / "vault.enc"
    _seed_vault(vpath)
    with patch("grove.app.discover_remote", _fake_discover):
        app = GroveApp(vpath)
        async with app.run_test(size=(120, 50)) as pilot:
            await pilot.pause()
            app.screen.query_one("#pw", Input).value = "secret-pw"
            await pilot.press("enter")
            await pilot.pause()
            await app.workers.wait_for_complete()
            await pilot.pause()

            await pilot.press("w")
            await pilot.pause()
            assert isinstance(app.screen, WorkspaceManagerScreen)
            # base dir now edited via unified workspace form (e)
            await pilot.press("e")
            await pilot.pause()
            assert isinstance(app.screen, WorkspaceFormScreen)
            app.screen.query_one("#base", Input).value = "~/work/clientx"
            await pilot.click("#ok")
            await pilot.pause()
            assert (
                app.vault.data.get_workspace("clientx").clone_base
                == "~/work/clientx"
            )


async def test_wrong_password_then_retry(tmp_path):
    vpath = tmp_path / "vault.enc"
    _seed_vault(vpath)
    with patch("grove.app.discover_remote", _fake_discover):
        app = GroveApp(vpath)
        async with app.run_test(size=(120, 50)) as pilot:
            await pilot.pause()
            app.screen.query_one("#pw", Input).value = "nope"
            await pilot.press("enter")
            await pilot.pause()
            assert isinstance(app.screen, UnlockScreen)  # re-prompted
            assert app.vault is None
            app.screen.query_one("#pw", Input).value = "secret-pw"
            await pilot.press("enter")
            await pilot.pause()
            assert app.vault is not None


async def test_create_vault_then_manage_keys(tmp_path):
    """First run: create vault, add a workspace + key entirely in the TUI."""
    vpath = tmp_path / "vault.enc"
    with patch("grove.app.discover_remote", lambda _c: []):
        app = GroveApp(vpath)
        async with app.run_test(size=(120, 50)) as pilot:
            await pilot.pause()
            assert isinstance(app.screen, CreateVaultScreen)
            app.screen.query_one("#pw1", Input).value = "secret-pw"
            app.screen.query_one("#pw2", Input).value = "secret-pw"
            await pilot.click("#ok")
            await pilot.pause()
            assert isinstance(app.screen, WorkspaceManagerScreen)

            await pilot.press("n")
            await pilot.pause()
            assert isinstance(app.screen, WorkspaceFormScreen)
            app.screen.query_one("#name", Input).value = "clienty"
            # add key inline via ctrl+a inside the workspace form
            await pilot.press("ctrl+a")
            await pilot.pause()
            assert isinstance(app.screen, CredentialFormScreen)
            app.screen.query_one("#label", Input).value = "ey-gl"
            app.screen.query_one("#token", Input).value = "glpat-ey"
            app.screen.query_one("#roots", TextArea).text = "clienty/team\norg=other"
            await pilot.click("#ok")
            await pilot.pause()
            # back in workspace form — save
            assert isinstance(app.screen, WorkspaceFormScreen)
            await pilot.click("#ok")
            await pilot.pause()

            ws = app.vault.data.get_workspace("clienty")
            assert ws is not None
            assert len(ws.providers) == 1
            cred = ws.providers[0]
            assert cred.token == "glpat-ey"
            assert cred.roots == [{"group": "clienty/team"}, {"org": "other"}]

            await pilot.press("enter")  # switch to it
            await pilot.pause()
            assert app.vault.data.active_workspace == "clienty"

    # secret is encrypted at rest
    assert "glpat-ey" not in vpath.read_text()
    reopened = vaultmod.unlock("secret-pw", vpath)
    assert reopened.data.get_workspace("clienty").providers[0].token == "glpat-ey"


async def test_startup_picks_workspace_before_scanning(tmp_path):
    """Several workspaces: after unlock pick one (last used preselected)."""
    vpath = tmp_path / "vault.enc"
    _seed_vault(vpath)
    v = vaultmod.unlock("secret-pw", vpath)
    other = Workspace(name="clienty", clone_base=str(tmp_path / "repos-y"))
    other.providers.append(
        ProviderCred("gitlab", "y", "glpat-y", roots=[{"group": "clienty"}])
    )
    v.data.workspaces.append(other)
    v.save()
    seen: list[str] = []

    def disc(config):
        seen.append(config.roots[0]["group"])
        return _fake_discover(config)

    with patch("grove.app.discover_remote", disc):
        app = GroveApp(vpath)
        async with app.run_test(size=(120, 50)) as pilot:
            await pilot.pause()
            app.screen.query_one("#pw", Input).value = "secret-pw"
            await pilot.press("enter")
            await pilot.pause()
            assert isinstance(app.screen, WorkspaceManagerScreen)
            assert seen == []  # no scan before choosing
            assert app.screen._selected_name() == "clientx"  # last used
            await pilot.press("down", "enter")
            await pilot.pause()
            await app.workers.wait_for_complete()
            await pilot.pause()
            assert app.vault.data.active().name == "clienty"
            assert seen == ["clienty"]
