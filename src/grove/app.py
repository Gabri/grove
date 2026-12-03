"""Textual TUI: unlock vault, pick workspace, browse/clone/update the tree."""

from __future__ import annotations

import os
import shutil
import subprocess
import webbrowser
from collections.abc import Iterable
from pathlib import Path

from textual import work
from textual.app import App, ComposeResult
from textual.binding import Binding
from textual.containers import Vertical
from rich.highlighter import ReprHighlighter
from rich.markup import escape
from rich.text import Text
from textual.widgets import Header, RichLog, Static, Tree
from textual.widgets.tree import TreeNode

from . import git_ops
from .config import Config, ConfigError, config_from_workspace
from .discovery import build_unified, current_repo_keys, discover_remote
from .models import NodeKind, NodeState, UnifiedNode
from .screens import (
    BranchSelectScreen,
    ChoiceScreen,
    RepoInfoScreen,
    ConfirmScreen,
    CreateVaultScreen,
    TextPromptScreen,
    UnlockScreen,
    WorkspaceManagerScreen,
)
from .vault import BadPassword, Vault, VaultError, create, unlock, vault_exists
from .widgets import LEGEND, STATE_GLYPH, STATE_STYLE, node_label

# username git expects for token auth, per provider
_TOKEN_USER = {"gitlab": "oauth2", "github": "x-access-token"}

_SSH_AUTH_MARKERS = ("publickey", "permission denied", "could not read from remote")


def _git_err(msg: str, use_ssh: bool) -> str:
    """Format a git error; append SSH guidance when it looks like an auth failure."""
    hint = ""
    if use_ssh and any(m in msg.lower() for m in _SSH_AUTH_MARKERS):
        hint = (
            "\n    → SSH auth failed. Options:\n"
            "      1. Set the SSH key path (and its passphrase, if any) in workspace settings (w → e)\n"
            "      2. Switch workspace protocol to HTTPS — the API token will be used for git ops"
        )
    return f"    ERROR: {msg}{hint}"


def _diagnose(msg: str, use_ssh: bool) -> list[str]:
    """Human hints for a git error message (best effort, by keyword)."""
    m = msg.lower()
    hints: list[str] = []
    if use_ssh and any(k in m for k in _SSH_AUTH_MARKERS):
        hints.append(
            "SSH auth failed: set the SSH key path (and passphrase, if any) in "
            "the workspace (w → e), or switch the workspace to HTTPS so the "
            "API token is used for git too."
        )
    elif any(
        k in m
        for k in ("authentication failed", "could not read username",
                  "http basic: access denied", "403", "401")
    ):
        hints.append(
            "HTTPS auth rejected: check the key's token in the workspace "
            "(w → e): valid, not expired, scope read_repository/read_api "
            "(GitLab) or repo (GitHub)."
        )
    if any(k in m for k in ("could not resolve host", "network is unreachable",
                            "timed out", "connection refused")):
        hints.append("Network problem: VPN/proxy/DNS, or the host is down.")
    if any(k in m for k in ("not found", "does not appear to be a git repository")):
        hints.append(
            "Repo not found: renamed, moved or deleted on the remote, or the "
            "token can't see it. Press r to rediscover."
        )
    if any(k in m for k in ("unknown revision", "ambiguous argument",
                            "no such branch", "upstream")):
        hints.append(
            "The branch's upstream is missing (likely deleted on the remote): "
            "switch branch with B."
        )
    if any(k in m for k in ("not possible to fast-forward", "diverg",
                            "fast-forward")):
        hints.append(
            "Local and remote history diverged: grove only fast-forwards. "
            "Open a shell (s) and rebase/merge by hand."
        )
    if any(k in m for k in ("would be overwritten", "uncommitted", "local changes")):
        hints.append("Local changes block the operation: commit or stash them.")
    return hints




class GroveApp(App):
    CSS = """
    Screen { background: $surface; }
    #status { height: 1; padding: 0 1; background: $panel; color: $text; }
    #tree { height: 1fr; border: round $primary; }
    #log { height: 8; border: round $secondary; }
    #legend { height: 1; padding: 0 1; color: $text-muted; }
    #keys-bar { height: auto; padding: 0 1; background: $panel; color: $text-muted; }

    ConfirmScreen, ChoiceScreen, CreateVaultScreen, UnlockScreen,
    WorkspaceManagerScreen, WorkspaceFormScreen, CredentialFormScreen,
    BranchSelectScreen, RepoInfoScreen {
        align: center middle;
    }
    #info-box {
        width: 100; max-width: 95%; height: auto; max-height: 85%; padding: 1 2;
        border: thick $primary; background: $panel;
    }
    #info-scroll { height: auto; max-height: 40; margin: 1 0; }
    #confirm-box {
        width: 64; height: auto; padding: 1 2;
        border: thick $primary; background: $panel;
    }
    #form-box {
        width: 72; max-height: 100%; padding: 0 2;
        border: thick $primary; background: $panel;
    }
    #form-box-wide {
        width: 72; max-height: 100%; padding: 0 2;
        border: thick $primary; background: $panel;
    }
    #keys-list { height: auto; min-height: 3; max-height: 8; border: round $secondary; }
    #keys-buttons { height: auto; align: left middle; }
    #keys-buttons Button { margin: 0 1 0 0; min-width: 12; }
    #ssh-hint { margin: 0; }
    Input:disabled, Select:disabled { opacity: 0.5; }
    #ws-box {
        width: 72; height: 80%; padding: 1 2;
        border: thick $primary; background: $panel;
    }
    #ws-list { height: 1fr; border: round $secondary; margin: 1 0; }
    #form-title { text-style: bold; }
    #form-help, #ws-hint, #ws-detail { margin: 1 0; }
    #form-error { height: auto; margin: 0; }
    .field-label { margin-top: 1; }
    .field-help { color: $text-muted; }
    #confirm-buttons { height: auto; align: center middle; }
    #confirm-buttons Button { margin: 0 1; }
    Input, Select, TextArea { margin: 0; }
    #roots { height: 4; }
    """

    BINDINGS = [
        ("w", "workspaces", "Workspaces"),
        ("b", "set_base", "Set base dir"),
        ("r", "refresh", "Refresh"),
        ("f", "fetch_status", "Fetch status"),
        ("c", "clone", "Clone"),
        ("u", "update", "Update"),
        ("U", "update_all", "Update all"),
        ("slash", "filter", "Filter"),
        ("B", "checkout_branch", "Branch"),
        ("R", "rewrite_remotes", "Rewrite remotes"),
        ("s", "open_shell", "Shell"),
        ("o", "open_web", "Open in browser"),
        ("P", "change_password", "Change password"),
        ("q", "quit", "Quit"),
        Binding("escape", "cancel_sync", "Cancel sync", show=False),
    ]

    @classmethod
    def _keys_hint(cls) -> str:
        parts = []
        for entry in cls.BINDINGS:
            if isinstance(entry, Binding):
                if not entry.show:
                    continue
                key, label = entry.key, entry.description
            else:
                key, _, label = entry
            display = "/" if key == "slash" else key
            parts.append(f"[bold]{display}[/] {label}")
        return "  ".join(parts)

    def __init__(self, vault_path: Path | None = None):
        super().__init__()
        self.vault_path = vault_path
        self.vault: Vault | None = None
        self.config: Config | None = None
        self.forest: UnifiedNode | None = None
        self._filter: str = ""
        # One git/network operation at a time: concurrent fetch + pull on the
        # same repos race on git locks and overwrite each other's results.
        self._busy: str | None = None  # name of the running operation
        self._syncing: bool = False  # "keep going" flag; esc clears it
        self._queued_refresh: bool = False

    def compose(self) -> ComposeResult:
        yield Header()
        with Vertical():
            yield Static("locked", id="status")
            tree: Tree[UnifiedNode] = Tree("grove", id="tree")
            tree.show_root = False
            yield tree
            yield RichLog(id="log", wrap=True, markup=False)
        yield Static(LEGEND, id="legend")
        yield Static(self._keys_hint(), id="keys-bar", markup=True)

    def on_mount(self) -> None:
        self.title = "grove"
        self.query_one("#log", RichLog).can_focus = False
        self._begin_unlock()

    # ---- logging / status ---------------------------------------------
    _highlighter = ReprHighlighter()

    def log_msg(self, msg: str, markup: bool = False) -> None:
        """Append to the log. markup=True parses Rich markup: callers must
        escape() any interpolated dynamic text (paths, git errors)."""
        log = self.query_one("#log", RichLog)
        for line in git_ops.scrub_secrets(str(msg)).split("\n"):
            text = Text.from_markup(line) if markup else Text(line)
            log.write(self._highlighter(text))

    def _set_loading(self, value: bool) -> None:
        self.query_one("#tree", Tree).loading = value

    def _clone_base_for(self, ws) -> str:
        assert self.vault is not None
        return ws.clone_base or self.vault.data.default_clone_base

    def _auth_for(self, provider: str) -> git_ops.GitAuth | None:
        """(username, token) for HTTPS git auth from the active workspace key."""
        if self.vault is None:
            return None
        ws = self.vault.data.active()
        if ws is None:
            return None
        cred = next((p for p in ws.providers if p.provider == provider), None)
        if cred is None or not cred.token:
            return None
        user = _TOKEN_USER.get(provider) or cred.user or "git"
        return (user, cred.token)

    def _update_status(self) -> None:
        bar = self.query_one("#status", Static)
        if self.vault is None:
            bar.update("locked")
            return
        ws = self.vault.data.active()
        if ws is None:
            bar.update("[yellow]no active workspace — press 'w'[/]")
            return
        providers = "  ".join(
            f"[cyan]{p.provider}[/]:[bold]{p.label}[/]" for p in ws.providers
        ) or "[yellow](no keys — press 'w' then 'a')[/]"
        base = self._clone_base_for(ws)
        filt = f"   [magenta]filter: {self._filter}[/]" if self._filter else ""
        bar.update(
            f"workspace [bold green]{ws.name}[/]   {providers}"
            f"   [dim]↧ {base}[/]{filt}"
        )
        self.sub_title = f"{ws.name} → {base}"

    # ---- vault flow ----------------------------------------------------
    def _begin_unlock(self) -> None:
        if vault_exists(self.vault_path):
            self._prompt_unlock()
        else:
            self.push_screen(CreateVaultScreen(), self._on_create)

    def _on_create(self, password: str | None) -> None:
        if password is None:
            self.exit()
            return
        try:
            self.vault = create(password, self.vault_path)
        except VaultError as e:
            self.log_msg(f"vault error: {e}")
            self.exit()
            return
        self.log_msg("Vault created. Add a workspace and a key.")
        self._after_unlock()

    def _prompt_unlock(self, error: str | None = None) -> None:
        self.push_screen(UnlockScreen(error), self._on_unlock)

    def _on_unlock(self, password: str | None) -> None:
        if password is None:
            self.exit()
            return
        try:
            self.vault = unlock(password, self.vault_path)
        except BadPassword:
            self._prompt_unlock("wrong password, try again")
            return
        except VaultError as e:
            self.log_msg(f"vault error: {e}")
            self.exit()
            return
        self._after_unlock()

    def _after_unlock(self) -> None:
        assert self.vault is not None
        self._update_status()
        if not self.vault.data.workspaces:
            self.log_msg("No workspaces — create one ('n') and add a key ('a').")
            self.action_workspaces()
            return
        if self.vault.data.active_workspace is None:
            self.vault.data.active_workspace = self.vault.data.workspaces[0].name
            self.vault.save()
        if len(self.vault.data.workspaces) > 1:
            # let the user pick the workspace before the first scan starts
            def picked(_name: str | None) -> None:
                if self.vault and self.vault.data.active() is not None:
                    self._activate_current()

            self.push_screen(WorkspaceManagerScreen(self.vault, startup=True), picked)
            return
        self._activate_current()

    def _activate_current(self) -> None:
        assert self.vault is not None
        ws = self.vault.data.active()
        self._update_status()
        if ws is None or not ws.providers:
            self.log_msg("Active workspace has no keys. Press 'w' to add one.")
            return
        try:
            self.config = config_from_workspace(self.vault.data, ws)
        except ConfigError as e:
            self.log_msg(f"config error: {e}")
            return
        self.action_refresh()

    def action_workspaces(self) -> None:
        if self.vault is None:
            return

        def done(switched: str | None) -> None:
            self._update_status()
            # only re-discover if something changed in (or that affects) the active ws
            if switched is not None and self.vault and self.vault.data.active() is not None:
                self._activate_current()

        self.push_screen(WorkspaceManagerScreen(self.vault), done)

    def action_set_base(self) -> None:
        if self.vault is None:
            return
        ws = self.vault.data.active()
        if ws is None:
            self.log_msg("No active workspace. Press 'w' first.")
            return
        current = ws.clone_base or self.vault.data.default_clone_base

        def done(value: str | None) -> None:
            if value is None or ws is None:
                return
            ws.clone_base = value.strip() or None
            self.vault.save()
            shown = ws.clone_base or self.vault.data.default_clone_base
            self.log_msg(f"Base dir set to {shown} — rediscovering…")
            self._activate_current()

        self.push_screen(
            TextPromptScreen(
                f"Local sync folder — {ws.name}",
                "Absolute or ~-path containing this workspace's repos. "
                "Existing clones matched by origin URL anywhere below it.",
                current,
            ),
            done,
        )

    def action_change_password(self) -> None:
        if self.vault is None:
            return

        def done(password: str | None) -> None:
            if password is None:
                return
            assert self.vault is not None
            self.vault.change_password(password)
            self.log_msg("Master password changed.")

        self.push_screen(
            CreateVaultScreen("Change master password", "Change"), done
        )

    # ---- filter / open --------------------------------------------------
    def action_filter(self) -> None:
        def done(value: str | None) -> None:
            if value is None:
                return
            self._filter = value.strip().lower()
            self._update_status()
            self._rebuild_tree()

        self.push_screen(
            TextPromptScreen(
                "Filter tree",
                "Show only repos whose name/path contains this text "
                "(empty = clear filter).",
                self._filter,
            ),
            done,
        )

    def action_open_web(self) -> None:
        node = self._selected()
        if node is None or not node.web_url:
            self.log_msg("No web URL for selection.")
            return
        webbrowser.open(node.web_url)
        self.log_msg(f"Opened {node.web_url}")

    def action_open_shell(self) -> None:
        node = self._selected()
        path: Path | None = None
        if node is not None and node.kind is NodeKind.REPO:
            if node.local_path and node.local_path.exists():
                path = node.local_path
        elif node is not None and node.kind is NodeKind.GROUP:
            for r in node.iter_repos():
                if r.local_path and r.local_path.exists():
                    path = r.local_path.parent
                    break
        if path is None and self.config is not None:
            path = self.config.clone_base
        if path is None:
            self.log_msg("No local path — clone something first.")
            return
        try:
            self._open_terminal_at(path)
            self.log_msg(f"Shell → {path}")
        except RuntimeError as e:
            self.log_msg(f"Terminal error: {e}")

    @staticmethod
    def _open_terminal_at(path: Path) -> None:
        _LAUNCHERS: list[tuple[str, list[str]]] = [
            ("alacritty", ["alacritty", "--working-directory", str(path)]),
            ("kitty", ["kitty", "--directory", str(path)]),
            ("wezterm", ["wezterm", "start", "--cwd", str(path)]),
            ("gnome-terminal", ["gnome-terminal", f"--working-directory={path}"]),
            ("konsole", ["konsole", "--workdir", str(path)]),
            ("xfce4-terminal", ["xfce4-terminal", f"--working-directory={path}"]),
            ("tilix", ["tilix", f"--working-directory={path}"]),
            ("xterm", ["xterm"]),
        ]
        term_env = os.environ.get("TERMINAL", "").strip()
        if term_env:
            _LAUNCHERS.insert(0, (term_env, [term_env]))
        for name, cmd in _LAUNCHERS:
            if shutil.which(name):
                subprocess.Popen(cmd, cwd=str(path), start_new_session=True)
                return
        raise RuntimeError(
            "No terminal emulator found. Set $TERMINAL to your terminal executable."
        )

    def action_checkout_branch(self) -> None:
        node = self._selected()
        if node is None or node.kind is not NodeKind.REPO:
            self.log_msg("Select a repo first.")
            return
        if node.local_path is None or not git_ops.is_git_repo(node.local_path):
            self.log_msg("Repo not cloned locally — clone it first.")
            return
        branches = git_ops.list_branches(node.local_path)
        if not branches:
            self.log_msg("No branches found.")
            return
        current = node.status.branch if node.status else None

        if not self._idle():
            return

        def done(branch: str | None) -> None:
            if branch is None or branch == current or not self._idle():
                return
            try:
                git_ops.checkout(node.local_path, branch)
            except git_ops.GitError as e:
                self.log_msg(f"checkout failed: {e}")
                return
            node.status = git_ops.sync_status(node.local_path)
            node.state = self._state_from_status(node.status)
            self._rebuild_tree(keep_cursor=node.path)
            self.log_msg(f"Switched {node.name} → {branch}")

        self.push_screen(BranchSelectScreen(branches, current), done)

    # ---- tree building -------------------------------------------------
    def _node_visible(self, node: UnifiedNode) -> bool:
        if not self._filter:
            return True
        if node.kind is NodeKind.REPO:
            return (
                self._filter in node.name.lower()
                or self._filter in node.path.lower()
            )
        return any(self._node_visible(c) for c in node.children)

    def _collect_expanded(self, node: TreeNode, out: set[str]) -> None:
        if node.data is not None and node.is_expanded:
            out.add(node.data.path)
        for child in node.children:
            self._collect_expanded(child, out)

    def _apply_expanded(self, node: TreeNode, paths: set[str]) -> None:
        if node.data is None or node.data.path in paths:
            node.expand()
        for child in node.children:
            self._apply_expanded(child, paths)

    def _collect_cursor(self) -> str | None:
        tree = self.query_one("#tree", Tree)
        cur = tree.cursor_node
        return cur.data.path if (cur and cur.data) else None

    def _restore_cursor(self, node: TreeNode, path: str) -> bool:
        if node.data is not None and node.data.path == path:
            self.query_one("#tree", Tree).move_cursor(node)
            return True
        for child in node.children:
            if self._restore_cursor(child, path):
                return True
        return False

    def _rebuild_tree(self, keep_cursor: str | None = None) -> None:
        tree = self.query_one("#tree", Tree)
        expanded: set[str] = set()
        self._collect_expanded(tree.root, expanded)
        cursor_path = keep_cursor if keep_cursor is not None else self._collect_cursor()
        tree.clear()
        if self.forest is None:
            return

        real_roots = [c for c in self.forest.children if c.path != "__local_only__"]
        local_only = [c for c in self.forest.children if c.path == "__local_only__"]

        if len(real_roots) == 1:
            # Single root: flatten it — children appear at tree top, root is in status bar
            for child in real_roots[0].children:
                if self._node_visible(child):
                    self._add_node(tree.root, child)
        else:
            for child in real_roots:
                if self._node_visible(child):
                    self._add_node(tree.root, child)

        for node in local_only:
            if self._node_visible(node):
                self._add_node(tree.root, node)

        if self._filter:
            tree.root.expand_all()  # filtered view: show everything that matched
        elif expanded:
            self._apply_expanded(tree.root, expanded)
        else:
            tree.root.expand_all()

        tree.focus()
        # Defer cursor restore: expand_all() posts async messages; moving the
        # cursor before those are processed drops it to line 0.
        if cursor_path:
            self.call_after_refresh(self._restore_cursor, tree.root, cursor_path)

    def _add_node(self, parent: TreeNode, node: UnifiedNode) -> None:
        if node.kind is NodeKind.REPO:
            parent.add_leaf(node_label(node), data=node)
        else:
            tn = parent.add(node_label(node), data=node)
            for child in node.children:
                if self._node_visible(child):
                    self._add_node(tn, child)

    def _selected(self) -> UnifiedNode | None:
        tree = self.query_one("#tree", Tree)
        cur = tree.cursor_node
        return cur.data if cur else None

    @staticmethod
    def _selection_summary(node: UnifiedNode) -> str:
        """Breakdown of repo states in a selection, e.g. '5 synced, 2 error'."""
        counts: dict[NodeState, int] = {}
        for r in node.iter_repos():
            counts[r.state] = counts.get(r.state, 0) + 1
        names = {
            NodeState.SYNCED: "synced",
            NodeState.OUT_OF_SYNC: "out-of-sync",
            NodeState.MISSING_LOCAL: "to clone",
            NodeState.LOCAL_ONLY: "local-only",
            NodeState.ERROR: "error",
            NodeState.UNKNOWN: "unknown",
        }
        if not counts:
            return "no repos"
        return ", ".join(f"{n} {names[s]}" for s, n in counts.items())

    # ---- repo info (enter) ---------------------------------------------
    def on_tree_node_selected(self, event: Tree.NodeSelected) -> None:
        node = event.node.data
        if node is None or node.kind is not NodeKind.REPO:
            return  # groups: enter just toggles expand
        use_ssh = self.config is not None and self.config.use_ssh
        can_fetch = (
            node.local_path is not None
            and git_ops.is_git_repo(node.local_path)
            and node.clone_url is not None
        )

        def done(action: str | None) -> None:
            if action == "fetch":
                self._fetch_one(node)

        self.push_screen(
            RepoInfoScreen(node.name, self._repo_info(node, use_ssh), can_fetch),
            done,
        )

    @staticmethod
    def _repo_info(node: UnifiedNode, use_ssh: bool) -> Text:
        t = Text()

        def row(key: str, value: str | None, style: str = "") -> None:
            if value:
                t.append(f"{key:<13}", style="bold")
                t.append(f"{value}\n", style=style)

        st = node.status
        state_style = STATE_STYLE.get(node.state, "")
        state = f"{STATE_GLYPH.get(node.state, '')} {node.state.value}"
        if st is not None and not st.fetched and st.fetch_error is None:
            state += "  (not checked against remote yet — press f)"
        row("state", state, state_style)
        row("remote path", node.path if node.provider else None)
        row("web", node.web_url)
        row("archived", "yes — read-only on the remote" if node.archived else None)
        row("clone url", node.clone_url)
        row("local path", str(node.local_path) if node.local_path else None)

        hints: list[str] = []
        cloned = node.local_path is not None and git_ops.is_git_repo(
            node.local_path
        )
        if cloned and node.local_path is not None:
            d = git_ops.repo_details(node.local_path)
            row("origin", d["origin"])
            if node.remote_mismatch:
                hints.append(
                    "Origin protocol differs from the workspace: R rewrites it."
                )
            if st is not None:
                branch = st.branch or ("(detached HEAD)" if st.detached else None)
                row("branch", branch)
            row("upstream", d["upstream"])
            if st is not None and not st.empty:
                sync = f"behind {st.behind}, ahead {st.ahead}"
                if not st.fetched:
                    sync += "  (vs local refs, may be stale)"
                row("sync", sync)
            if st is not None and st.tag:
                tag = st.tag
                if st.tag_ahead:
                    tag += f"  (+{st.tag_ahead} commits after it on HEAD)"
                if not st.tag_in_head:
                    tag += "  (NOT in HEAD)"
                row("latest tag", tag)
            row("last commit", d["last_commit"])
            row("last fetch", d["last_fetch"] or "never")
            if d["changes"]:
                lines = d["changes"].splitlines()
                more = f"\n  … {len(lines) - 10} more" if len(lines) > 10 else ""
                t.append("changes\n", style="bold")
                t.append(
                    "\n".join(f"  {ln}" for ln in lines[:10]) + more + "\n",
                    style="yellow",
                )
            if d["stashes"]:
                row("stashes", str(len(d["stashes"].splitlines())))
        elif node.state is NodeState.MISSING_LOCAL:
            hints.append("Not cloned yet: c clones it here.")

        errors: list[tuple[str, str]] = []
        if node.op_error:
            errors.append(("last operation failed", node.op_error))
        if st is not None and st.fetch_error:
            errors.append(("git fetch failed", st.fetch_error))
        if st is not None and st.error:
            errors.append(("status check failed", st.error))
        for title, msg in errors:
            t.append(f"\n{title}\n", style="bold red")
            t.append(git_ops.scrub_secrets(msg) + "\n", style="red")
            hints.extend(_diagnose(msg, use_ssh))

        if node.state is NodeState.LOCAL_ONLY:
            hints.append(
                "This clone's origin matches no repo discovered for this "
                "workspace: deleted/moved on the remote, or it belongs to "
                "another workspace."
            )
        if st is not None and not errors:
            if st.empty and not st.behind:
                hints.append("The repository has no commits yet.")
            elif st.empty:
                hints.append(
                    "Cloned while the remote was still empty; it has commits "
                    "now: u pulls them."
                )
            if st.behind and not st.dirty:
                hints.append("Behind the remote: u fast-forwards it.")
            if st.behind and st.dirty:
                hints.append("Behind with local changes: u offers stash & pull.")
            if st.untracked and not st.dirty:
                hints.append(
                    "Only untracked files (??): they don't affect sync and "
                    "stash leaves them alone. Commit, delete or .gitignore them."
                )
            if st.ahead:
                hints.append("Local commits not pushed: push them from a shell (s).")
            if not st.has_upstream:
                hints.append("No upstream branch: u sets origin/<branch> if it exists.")
            if st.detached:
                hints.append("Detached HEAD: pick a branch with B.")
            if st.tag and not st.tag_in_head:
                hints.append(
                    f"HEAD does not contain the newest tag {st.tag}: you are "
                    "behind it, or it was tagged on another branch."
                )
        if hints:
            t.append("\nwhat to do\n", style="bold")
            for h in dict.fromkeys(hints):  # de-dup, keep order
                t.append(f"  • {h}\n")
        return t

    # ---- actions -------------------------------------------------------
    def action_refresh(self) -> None:
        if self.config is None:
            self.log_msg("No active workspace. Press 'w'.")
            return
        if self._busy is not None:
            # e.g. workspace switched while a cancelled sync winds down
            self._queued_refresh = True
            self.log_msg(f"Refresh queued: starts when {self._busy} finishes.")
            return
        self._begin_op("discovery")
        self.query_one("#tree", Tree).loading = True
        self.log_msg("Discovering remote tree…  [dim](esc to cancel)[/]", markup=True)
        self._discover_worker()

    # ---- operation guard -------------------------------------------------
    def _idle(self) -> bool:
        """True if no operation runs; otherwise say so in the log."""
        if self._busy is None:
            return True
        self.log_msg(
            f"Busy: {self._busy} still running — wait for it to finish "
            "(esc stops it)."
        )
        return False

    def _begin_op(self, name: str) -> bool:
        if not self._idle():
            return False
        self._busy = name
        self._syncing = True
        return True

    def _end_op(self, chain=None) -> None:
        """Mark the operation finished; run a queued refresh, else `chain`."""
        self._busy = None
        self._syncing = False
        self._set_loading(False)
        if self._queued_refresh:
            self._queued_refresh = False
            self.action_refresh()
        elif chain is not None:
            chain()

    def _run_bulk(
        self,
        to_update: list[UnifiedNode],
        to_clone: list[UnifiedNode],
        depth: int | None = None,
    ) -> None:
        if self._begin_op("update/clone"):
            self._bulk_worker(to_update, to_clone, depth=depth)

    def action_cancel_sync(self) -> None:
        if self._busy is None or not self._syncing:
            return
        if self._busy not in ("discovery", "fetch"):
            busy = self._busy

            def on_stop(ok: bool) -> None:
                if ok and self._busy == busy and self._syncing:
                    self._syncing = False
                    self.log_msg(f"Stopping {busy} after the current repo…")

            self.push_screen(
                ConfirmScreen(
                    f"Stop {busy}?",
                    "Repos already done stay done; the one in progress is "
                    "finished first.",
                    "Stop",
                ),
                on_stop,
            )
            return

        def on_confirm(ok: bool) -> None:
            if ok and self._syncing:
                self._syncing = False
                self._set_loading(False)
                self.log_msg("Sync cancelled.")
                self.action_workspaces()

        self.push_screen(
            ConfirmScreen(
                "Cancel sync?",
                "Remote sync still in progress.\nAbort and open workspace manager?",
                "Abort",
            ),
            on_confirm,
        )

    # not exclusive: _begin_op already serialises operations, and exclusive
    # would cancel the previous worker while it is still in its finally
    @work(thread=True)
    def _discover_worker(self) -> None:
        assert self.config is not None and self.vault is not None
        auto_fetch = False
        try:
            # discovery always goes through the provider REST API — an SSH key
            # authenticates git, never the API
            anon = sorted({r.provider for r in self.config.roots if not r.token})
            if anon:
                self.call_from_thread(
                    self.log_msg,
                    f"note: no API token for {', '.join(anon)} — scanning "
                    "anonymously, only PUBLIC repos are visible (rate-limited)",
                )
            try:
                remote_roots = discover_remote(self.config)
            except Exception as e:  # noqa: BLE001 - surface any provider error
                self.call_from_thread(self.log_msg, f"ERROR discover: {e}")
                return

            if not self._syncing:  # cancelled while fetching remote tree
                return

            ws = self.vault.data.active()
            known = set(ws.known_repos) if ws else set()
            forest = build_unified(
                self.config,
                remote_roots,
                known_repos=known,
                inspect=True,
                do_fetch=False,
            )

            if not self._syncing:  # cancelled while building unified tree
                return

            # persist current repo keys into the workspace for NEW-detection
            if ws is not None:
                ws.known_repos = sorted(current_repo_keys(remote_roots))
                try:
                    self.vault.save()
                except OSError as e:
                    self.call_from_thread(self.log_msg, f"warn: vault save: {e}")

            self.forest = forest
            self.call_from_thread(self._rebuild_tree)
            repos = list(forest.iter_repos())
            new = sum(1 for r in repos if r.is_new)
            # Status so far compares against remote-tracking refs on disk,
            # which can be days old: verify against the remote right away.
            auto_fetch = any(r.status is not None for r in repos)
            self.call_from_thread(
                self.log_msg,
                f"Found {len(repos)} repos"
                + (f" ({new} NEW)" if new else "")
                + (". Checking against remote…" if auto_fetch else "."),
            )
        finally:
            self.call_from_thread(
                self._end_op, self.action_fetch_status if auto_fetch else None
            )

    def action_fetch_status(self) -> None:
        if self.forest is None or not self._begin_op("fetch"):
            return
        self.query_one("#tree", Tree).loading = True
        self.log_msg(
            "Fetching status (git fetch on cloned repos)…  [dim](esc to cancel)[/]",
            markup=True,
        )
        self._fetch_worker()

    def _fetch_one(self, node: UnifiedNode) -> None:
        if not self._begin_op("fetch"):
            return
        self.query_one("#tree", Tree).loading = True
        self.log_msg(f"Fetching {node.path}…")
        self._fetch_worker([node])

    @work(thread=True)
    def _fetch_worker(self, only: list[UnifiedNode] | None = None) -> None:
        from concurrent.futures import ThreadPoolExecutor

        assert self.forest is not None
        use_ssh = self.config is not None and self.config.use_ssh
        ssh_key = self.config.ssh_key if use_ssh and self.config else None
        ssh_pass = self.config.ssh_pass if use_ssh and self.config else None
        try:
            if use_ssh:
                for warning in git_ops.ssh_preflight(ssh_key, ssh_pass):
                    self.call_from_thread(
                        self.log_msg, f"  [yellow]{escape(warning)}[/]", True
                    )
            repos = only if only is not None else [
                r
                for r in self.forest.iter_repos()
                if r.local_path and git_ops.is_git_repo(r.local_path)
            ]
            done = 0

            def _one(repo: UnifiedNode) -> None:
                nonlocal done
                if not self._syncing:
                    return
                st = git_ops.sync_status(
                    repo.local_path,
                    do_fetch=True,
                    fetch_url=repo.clone_url,
                    auth=None if use_ssh else self._auth_for(repo.provider),
                    ssh_key=ssh_key,
                    ssh_pass=ssh_pass,
                )
                repo.status = st
                repo.state = st.node_state()
                origin = git_ops.get_origin_url(repo.local_path)
                repo.remote_mismatch = bool(origin) and (
                    git_ops.url_is_ssh(origin) != use_ssh
                )
                done += 1
                err = st.fetch_error or st.error
                if err:
                    self.call_from_thread(
                        self.log_msg,
                        f"  [{done}/{len(repos)}] {repo.path}\n"
                        + _git_err(err, use_ssh),
                    )
                else:
                    self.call_from_thread(
                        self.log_msg, f"  [{done}/{len(repos)}] {repo.path}"
                    )

            with ThreadPoolExecutor(max_workers=8) as ex:
                list(ex.map(_one, repos))
            if self._syncing:
                self.call_from_thread(self._rebuild_tree)
                self.call_from_thread(self.log_msg, "Status fetch done.")
        finally:
            self.call_from_thread(self._end_op)

    @staticmethod
    def _state_from_status(st) -> NodeState:
        return st.node_state()

    def action_clone(self) -> None:
        node = self._selected()
        if node is None or self.config is None or not self._idle():
            return
        # archived repos are cloned only when selected on their own
        targets = [
            r
            for r in node.iter_repos()
            if r.state is NodeState.MISSING_LOCAL
            and r.clone_url
            and (not r.archived or r is node)
        ]
        if not targets:
            self.log_msg(
                f"Nothing to clone in selection ({self._selection_summary(node)}). "
                "Clone applies only to ↓ repos not yet on disk."
            )
            repos = list(node.iter_repos())
            if len(repos) == 1 and repos[0].local_path:
                self.log_msg(f"  already on disk at: {repos[0].local_path}")
            return

        def go(choice: str | None) -> None:
            if choice is None:
                return
            depth = 1 if choice == "shallow" else None
            self._run_bulk([], targets, depth=depth)

        if len(targets) == 1:
            desc = targets[0].path
        else:
            listed = "\n".join(f"  • {r.path}" for r in targets[:8])
            extra = f"\n  … and {len(targets) - 8} more" if len(targets) > 8 else ""
            desc = f"{len(targets)} repos\n{listed}{extra}"
        self.push_screen(
            ChoiceScreen(
                "Clone repos",
                f"Clone {desc}\ninto {self.config.clone_base}?",
                [("full", "Clone"), ("shallow", "Shallow (depth 1)")],
            ),
            go,
        )

    def action_update(self) -> None:
        node = self._selected()
        if node is None or not self._idle():
            return
        targets = self._updatable(node.iter_repos())
        dirty = [
            r for r in node.iter_repos()
            if r.state is NodeState.OUT_OF_SYNC
            and r.local_path
            and r.status
            and r.status.dirty
            and r.status.behind > 0
        ]
        if not targets and not dirty:
            self.log_msg(
                f"Nothing to update in selection ({self._selection_summary(node)})."
            )
            return
        if not dirty:
            self._run_bulk(targets, [])
            return

        # Some repos have uncommitted changes — ask what to do
        names = "\n".join(f"  • {r.name}" for r in dirty)
        body = f"{'These repos have' if len(dirty) > 1 else 'This repo has'} uncommitted changes:\n{names}\n\nStash them and pull?"
        choices: list[tuple[str, str]] = [("stash_pull", "Stash & pull")]
        if targets:
            choices.append(("skip_dirty", f"Skip dirty, pull {len(targets)} clean"))

        def on_choice(choice: str | None) -> None:
            if choice == "stash_pull":
                if self._begin_op("stash & pull"):
                    self._stash_and_update_worker(dirty, targets)
            elif choice == "skip_dirty":
                self._run_bulk(targets, [])

        self.push_screen(ChoiceScreen("Uncommitted changes", body, choices), on_choice)

    @work(thread=True)
    def _stash_and_update_worker(
        self, dirty: list[UnifiedNode], clean: list[UnifiedNode]
    ) -> None:
        handed_over = False
        try:
            stashed: list[UnifiedNode] = []
            for repo in dirty:
                if not self._syncing:
                    break
                try:
                    git_ops.stash(repo.local_path)
                    self.call_from_thread(self.log_msg, f"  stashed {repo.name}")
                    stashed.append(repo)
                except git_ops.GitError as e:
                    self.call_from_thread(
                        self.log_msg, f"  stash failed {repo.name}: {e}"
                    )
            # Refresh status so these repos pass _updatable checks
            for repo in stashed:
                st = git_ops.sync_status(repo.local_path)
                repo.status = st
                repo.state = self._state_from_status(st)
            combined = stashed + clean
            if combined and self._syncing:
                # same operation continues: the bulk worker ends it
                self.call_from_thread(self._bulk_worker, combined, [])
                handed_over = True
            else:
                self.call_from_thread(self.log_msg, "Nothing to update after stash.")
                self.call_from_thread(self._rebuild_tree)
        finally:
            if not handed_over:
                self.call_from_thread(self._end_op)

    def _update_all_scope(self) -> UnifiedNode | None:
        """Folder U works on: the focused group, or the folder containing the
        focused repo — for top-level repos (single root flattened into the
        tree) that is the root group itself."""
        if self.forest is None:
            return None
        cur = self.query_one("#tree", Tree).cursor_node
        if cur is None or cur.data is None:
            return self.forest
        if cur.data.kind is NodeKind.GROUP:
            return cur.data
        parent = cur.parent
        if parent is not None and parent.data is not None:
            return parent.data
        real = [c for c in self.forest.children if c.path != "__local_only__"]
        return real[0] if len(real) == 1 else self.forest

    def action_update_all(self) -> None:
        scope = self._update_all_scope()
        if scope is None or not self._idle():
            return
        # with a filter active, act only on what is shown
        repos = [r for r in scope.iter_repos() if self._node_visible(r)]
        to_update = self._updatable(repos)
        to_clone = [
            r for r in repos
            if r.state is NodeState.MISSING_LOCAL and r.clone_url and not r.archived
        ]
        dirty = [
            r for r in repos
            if r.state is NodeState.OUT_OF_SYNC and r.status and r.status.dirty
            and r.status.behind > 0
        ]
        archived = [
            r for r in repos if r.state is NodeState.MISSING_LOCAL and r.archived
        ]
        scope_label = scope.name if scope is not self.forest else "all"
        if not to_update and not to_clone:
            self.log_msg(
                f"Nothing to update/clone in '{scope_label}' "
                f"({self._selection_summary(scope)})."
            )
            return

        lines: list[str] = []
        if to_update:
            lines.append(f"pull {len(to_update)} out-of-sync repo(s):")
            lines += [f"  • {r.name}" for r in to_update[:8]]
            if len(to_update) > 8:
                lines.append(f"  … and {len(to_update) - 8} more")
        if to_clone:
            lines.append(f"clone {len(to_clone)} missing repo(s):")
            lines += [f"  • {r.name}" for r in to_clone[:8]]
            if len(to_clone) > 8:
                lines.append(f"  … and {len(to_clone) - 8} more")
        if dirty:
            lines.append(
                f"skipped: {len(dirty)} with local changes (u on each to stash & pull)"
            )
        if archived:
            lines.append(f"skipped: {len(archived)} archived (c clones one)")

        def go(confirmed: bool) -> None:
            if confirmed:
                self._run_bulk(to_update, to_clone)

        self.push_screen(
            ConfirmScreen(
                f"Update all in '{scope_label}'",
                escape("\n".join(lines)),
                "OK",
            ),
            go,
        )

    def action_rewrite_remotes(self) -> None:
        """Rewrite origin URLs of cloned repos to match the workspace protocol."""
        if self.forest is None or self.config is None or not self._idle():
            return
        node = self._selected() or self.forest
        want_ssh = self.config.use_ssh
        mismatched = [
            r for r in node.iter_repos()
            if r.local_path
            and r.clone_url
            and git_ops.is_git_repo(r.local_path)
            and git_ops.url_is_ssh(git_ops.get_origin_url(r.local_path)) != want_ssh
        ]
        if not mismatched:
            proto = "SSH" if want_ssh else "HTTPS"
            self.log_msg(f"All cloned remotes already use {proto}.")
            return
        proto_label = "SSH" if want_ssh else "HTTPS"
        names = "\n".join(f"  • {r.name}" for r in mismatched)

        def go(confirmed: bool) -> None:
            if confirmed and self._begin_op("rewrite remotes"):
                self._rewrite_remotes_worker(mismatched)

        self.push_screen(
            ConfirmScreen(
                "Rewrite remotes",
                f"Switch {len(mismatched)} repo(s) to {proto_label}:\n{names}",
                f"Switch to {proto_label}",
            ),
            go,
        )

    @work(thread=True)
    def _rewrite_remotes_worker(self, repos: list[UnifiedNode]) -> None:
        try:
            for repo in repos:
                if not self._syncing:
                    break
                try:
                    git_ops.set_remote_url(repo.local_path, repo.clone_url)
                    repo.remote_mismatch = False
                    self.call_from_thread(
                        self.log_msg, f"  {repo.name}: origin → {repo.clone_url}"
                    )
                except git_ops.GitError as e:
                    self.call_from_thread(self.log_msg, f"  ERROR {repo.name}: {e}")
            self.call_from_thread(self.log_msg, "Remote rewrite done.")
            self.call_from_thread(self._rebuild_tree)
        finally:
            self.call_from_thread(self._end_op)

    @staticmethod
    def _updatable(repos: Iterable[UnifiedNode]) -> list[UnifiedNode]:
        return [
            r
            for r in repos
            if r.state is NodeState.OUT_OF_SYNC
            and r.local_path
            and r.status
            and not r.status.dirty
            and (r.status.behind > 0 or not r.status.has_upstream)
        ]

    @work(thread=True)
    def _bulk_worker(
        self,
        to_update: list[UnifiedNode],
        to_clone: list[UnifiedNode],
        depth: int | None = None,
    ) -> None:
        """Update then clone, sequentially, with a single tree rebuild at the end."""
        stopped = False
        try:
            total = len(to_update) + len(to_clone)
            step = 0
            use_ssh = self.config is not None and self.config.use_ssh
            ssh_key = self.config.ssh_key if use_ssh and self.config else None
            ssh_pass = self.config.ssh_pass if use_ssh and self.config else None
            if use_ssh:
                for warning in git_ops.ssh_preflight(ssh_key, ssh_pass):
                    self.call_from_thread(
                        self.log_msg, f"  [yellow]{escape(warning)}[/]", True
                    )
            for repo in to_update:
                if not self._syncing:
                    stopped = True
                    break
                step += 1
                self.call_from_thread(
                    self.log_msg, f"  [{step}/{total}] pull {repo.path}…"
                )
                auth = None if use_ssh else self._auth_for(repo.provider)
                try:
                    git_ops.update(repo.local_path, fetch_url=repo.clone_url, auth=auth,
                                   ssh_key=ssh_key, ssh_pass=ssh_pass)
                    repo.op_error = None
                    repo.status = git_ops.sync_status(repo.local_path)
                    repo.status.fetched = True  # update() just fetched
                    repo.state = self._state_from_status(repo.status)
                except Exception as e:  # noqa: BLE001
                    repo.state = NodeState.ERROR
                    repo.op_error = f"pull: {e}"
                    self.call_from_thread(self.log_msg, _git_err(str(e), use_ssh))
            for repo in to_clone:
                if not self._syncing:
                    stopped = True
                    break
                step += 1
                self.call_from_thread(
                    self.log_msg, f"  [{step}/{total}] cloning {repo.path}…"
                )
                auth = None if use_ssh else self._auth_for(repo.provider)
                try:
                    git_ops.clone(repo.clone_url, repo.local_path, auth=auth, depth=depth,
                                  ssh_key=ssh_key, ssh_pass=ssh_pass)
                    repo.op_error = None
                    repo.status = git_ops.sync_status(repo.local_path)
                    repo.status.fetched = True  # fresh clone
                    repo.state = self._state_from_status(repo.status)
                except Exception as e:  # noqa: BLE001
                    repo.state = NodeState.ERROR
                    repo.op_error = f"clone: {e}"
                    self.call_from_thread(self.log_msg, _git_err(str(e), use_ssh))
        finally:
            self.call_from_thread(self._rebuild_tree)
            self.call_from_thread(
                self.log_msg, "Stopped." if stopped else "Done."
            )
            self.call_from_thread(self._end_op)


def run(vault_path: Path | None = None) -> None:
    GroveApp(vault_path).run()
