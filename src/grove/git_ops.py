"""Thin git wrapper over subprocess (no GitPython, matching internxt-sync style).

Authentication: tokens are NEVER embedded in URLs (they would be persisted in
.git/config and visible in `ps`). Instead a GIT_ASKPASS helper reads the
credentials from environment variables, which are private to the process.
"""

from __future__ import annotations

import os
import re
import shlex
import stat
import subprocess
import tempfile
from pathlib import Path

from .models import SyncStatus


class GitError(Exception):
    pass


# (username, token) for HTTPS auth — e.g. ("oauth2", "glpat-…") for GitLab
GitAuth = tuple[str, str]

_ASKPASS_SRC = """#!/bin/sh
# grove git askpass helper: credentials come from the environment only.
case "$1" in
  [Uu]sername*) printf '%s\\n' "${GROVE_GIT_USER}" ;;
  *) printf '%s\\n' "${GROVE_GIT_TOKEN}" ;;
esac
"""

_askpass_path: Path | None = None


def _askpass_script() -> Path:
    """Write the askpass helper once per process (0700, owner-only)."""
    global _askpass_path
    if _askpass_path is not None and _askpass_path.exists():
        return _askpass_path
    fd, name = tempfile.mkstemp(prefix="grove-askpass-", suffix=".sh")
    with os.fdopen(fd, "w") as fh:
        fh.write(_ASKPASS_SRC)
    os.chmod(name, stat.S_IRWXU)
    _askpass_path = Path(name)
    return _askpass_path


def _auth_env(auth: GitAuth | None) -> dict | None:
    """Env for git subprocesses: askpass helper + creds, prompts disabled."""
    if auth is None:
        return None
    user, token = auth
    env = dict(os.environ)
    env.update(
        {
            "GIT_ASKPASS": str(_askpass_script()),
            "GROVE_GIT_USER": user,
            "GROVE_GIT_TOKEN": token,
            "GIT_TERMINAL_PROMPT": "0",
        }
    )
    return env


_SSH_ASKPASS_SRC = """#!/bin/sh
# grove ssh askpass helper: the key passphrase comes from the environment only.
printf '%s\\n' "${GROVE_SSH_PASS}"
"""

_ssh_askpass_path: Path | None = None


def _ssh_askpass_script() -> Path:
    """Write the ssh askpass helper once per process (0700, owner-only)."""
    global _ssh_askpass_path
    if _ssh_askpass_path is not None and _ssh_askpass_path.exists():
        return _ssh_askpass_path
    fd, name = tempfile.mkstemp(prefix="grove-ssh-askpass-", suffix=".sh")
    with os.fdopen(fd, "w") as fh:
        fh.write(_SSH_ASKPASS_SRC)
    os.chmod(name, stat.S_IRWXU)
    _ssh_askpass_path = Path(name)
    return _ssh_askpass_path


def _ssh_env(key_path: str, passphrase: str | None = None) -> dict:
    """Env that forces git to use a specific SSH identity file (bypasses agent).

    IdentitiesOnly stops a running agent from offering other keys first (which
    would authenticate as the wrong account on multi-key GitLab/GitHub setups).
    With a passphrase, an SSH_ASKPASS helper supplies it non-interactively;
    without one, BatchMode disables prompts so failures surface immediately.
    """
    expanded = shlex.quote(os.path.expanduser(key_path))
    env = dict(os.environ)
    cmd = f"ssh -i {expanded} -o IdentitiesOnly=yes -o StrictHostKeyChecking=accept-new"
    if passphrase:
        env.update(
            {
                "SSH_ASKPASS": str(_ssh_askpass_script()),
                "SSH_ASKPASS_REQUIRE": "force",
                "GROVE_SSH_PASS": passphrase,
            }
        )
    else:
        cmd += " -o BatchMode=yes"
    env["GIT_SSH_COMMAND"] = cmd
    return env


def ssh_preflight(key_path: str | None, passphrase: str | None = None) -> list[str]:
    """Sanity-check SSH settings before network git ops; returns warnings."""
    if not key_path:
        return [
            "hint: SSH protocol without a key path — git will use the SSH agent. "
            "If it fails, set the key path in workspace settings (w → e)."
        ]
    p = Path(os.path.expanduser(key_path))
    if not p.exists():
        return [f"SSH key not found: {p} — fix the path in workspace settings (w → e)."]
    if not passphrase:
        try:
            proc = subprocess.run(
                ["ssh-keygen", "-y", "-P", "", "-f", str(p)],
                capture_output=True,
                text=True,
                timeout=10,
            )
            if proc.returncode != 0:
                return [
                    f"SSH key {p.name} is passphrase-protected — set its passphrase "
                    "in workspace settings (w → e) or load it into ssh-agent first."
                ]
        except (OSError, subprocess.TimeoutExpired):
            pass  # ssh-keygen unavailable: skip the check
    return []


_SECRET_RE = re.compile(r"(://[^/:@\s]+):([^@\s]+)@")


def scrub_secrets(text: str) -> str:
    """Mask any userinfo password in URLs (defence in depth for logs)."""
    return _SECRET_RE.sub(r"\1:***@", text)


def normalize_remote_url(url: str | None) -> str | None:
    """Canonicalise a git URL so https/ssh/token variants of the same repo match.

    Strips scheme, embedded credentials and a trailing '.git', converts scp-like
    'git@host:path' to 'host/path', and lowercases. Returns None for empty input.
    """
    if not url:
        return None
    u = url.strip()
    for pre in ("ssh://", "git+ssh://", "https://", "http://", "git://"):
        if u.startswith(pre):
            u = u[len(pre) :]
            break
    if "@" in u:  # drop userinfo (git@, oauth2:tok@, x-access-token:tok@, user:pw@)
        u = u.split("@", 1)[1]
    # scp-like separator: 'host:path' (no '/' before ':', not a :port) -> 'host/path'
    if ":" in u:
        host, _, rest = u.partition(":")
        if "/" not in host and not rest[:1].isdigit():
            u = f"{host}/{rest}"
    u = u.rstrip("/")
    if u.endswith(".git"):
        u = u[:-4]
    return u.lower()


def _try(args: list[str], cwd: Path) -> str | None:
    """Like _run, but None instead of raising."""
    try:
        return _run(args, cwd=cwd)
    except GitError:
        return None


def _run(
    args: list[str],
    cwd: Path | None = None,
    timeout: int = 120,
    env: dict | None = None,
) -> str:
    proc = subprocess.run(
        ["git", *args],
        cwd=str(cwd) if cwd else None,
        capture_output=True,
        text=True,
        timeout=timeout,
        env=env,
    )
    if proc.returncode != 0:
        raise GitError(scrub_secrets((proc.stderr or proc.stdout).strip()))
    return proc.stdout.strip()


def is_git_repo(path: Path) -> bool:
    return (path / ".git").exists()


def get_origin_url(repo_dir: Path) -> str | None:
    """Return the 'origin' remote URL of a local repo, or None."""
    try:
        return _run(["remote", "get-url", "origin"], cwd=repo_dir)
    except GitError:
        return None


def list_branches(repo_dir: Path) -> list[str]:
    """Local branches first, then remote-only tracking branches (origin/ stripped)."""
    try:
        local_raw = _run(
            ["branch", "--format=%(refname:short)"], cwd=repo_dir
        )
        local = [b.strip() for b in local_raw.splitlines() if b.strip()]
    except GitError:
        local = []
    try:
        remote_raw = _run(
            ["branch", "-r", "--format=%(refname:short)"], cwd=repo_dir
        )
        remote_only = [
            b.strip().removeprefix("origin/")
            for b in remote_raw.splitlines()
            if b.strip() and "HEAD" not in b
            and b.strip().removeprefix("origin/") not in local
        ]
    except GitError:
        remote_only = []
    return local + remote_only


def checkout(repo_dir: Path, branch: str) -> None:
    """Checkout a branch. Creates a local tracking branch for remote-only ones."""
    _run(["checkout", branch], cwd=repo_dir)


def clone(
    url: str,
    dest: Path,
    timeout: int = 600,
    auth: GitAuth | None = None,
    depth: int | None = None,
    ssh_key: str | None = None,
    ssh_pass: str | None = None,
) -> None:
    """Clone url into dest, creating intermediate dirs to mirror the hierarchy.

    The URL must be credential-free; auth (if any) goes through GIT_ASKPASS so
    nothing secret lands in .git/config or the process list.
    ssh_key (if set) forces a specific identity file, bypassing the SSH agent;
    ssh_pass supplies its passphrase via SSH_ASKPASS.
    """
    dest.parent.mkdir(parents=True, exist_ok=True)
    args = ["clone"]
    if depth:
        args += ["--depth", str(depth)]
    args += [url, str(dest)]
    env = _ssh_env(ssh_key, ssh_pass) if ssh_key else _auth_env(auth)
    _run(args, timeout=timeout, env=env)


def fetch(
    repo_dir: Path,
    timeout: int = 180,
    url: str | None = None,
    auth: GitAuth | None = None,
    ssh_key: str | None = None,
    ssh_pass: str | None = None,
) -> None:
    """Fetch. With `url`, fetches from it directly (bypassing a broken/SSH
    origin) and updates origin-tracking refs so ahead/behind stays accurate."""
    env = _ssh_env(ssh_key, ssh_pass) if ssh_key else _auth_env(auth)
    if url:
        _run(
            # Tags are listed explicitly: a fetch by URL + refspec does not
            # auto-follow them, so local tags would never update. Forced (+)
            # so a tag moved on the remote doesn't fail the whole fetch.
            [
                "fetch",
                url,
                "+refs/heads/*:refs/remotes/origin/*",
                "+refs/tags/*:refs/tags/*",
            ],
            cwd=repo_dir,
            timeout=timeout,
            env=env,
        )
    else:
        _run(["fetch", "--all", "--prune"], cwd=repo_dir, timeout=timeout, env=env)


def _ensure_upstream(repo_dir: Path) -> str | None:
    """Make sure HEAD's branch tracks origin/<branch>; return the upstream ref."""
    try:
        return _run(
            ["rev-parse", "--abbrev-ref", "--symbolic-full-name", "@{u}"],
            cwd=repo_dir,
        )
    except GitError:
        pass
    try:
        branch = _run(["rev-parse", "--abbrev-ref", "HEAD"], cwd=repo_dir)
        if branch == "HEAD":  # detached
            return None
        _run(
            ["branch", f"--set-upstream-to=origin/{branch}", branch],
            cwd=repo_dir,
        )
        return f"origin/{branch}"
    except GitError:
        return None


def update(
    repo_dir: Path,
    timeout: int = 180,
    fetch_url: str | None = None,
    auth: GitAuth | None = None,
    ssh_key: str | None = None,
    ssh_pass: str | None = None,
) -> str:
    """Fast-forward only update.

    With fetch_url (clean HTTPS URL + askpass auth): fetch into origin refs,
    set the tracking branch if missing, then merge --ff-only the upstream.
    Without: plain `git pull --ff-only`, falling back to origin HEAD for
    repos with no tracking branch configured.
    """
    if fetch_url:
        fetch(repo_dir, timeout=timeout, url=fetch_url, auth=auth,
              ssh_key=ssh_key, ssh_pass=ssh_pass)
        upstream = _ensure_upstream(repo_dir)
        if upstream:
            return _run(["merge", "--ff-only", upstream], cwd=repo_dir, timeout=timeout)
        return _run(["merge", "--ff-only", "FETCH_HEAD"], cwd=repo_dir, timeout=timeout)

    env = _ssh_env(ssh_key, ssh_pass) if ssh_key else None
    try:
        return _run(["pull", "--ff-only"], cwd=repo_dir, timeout=timeout, env=env)
    except GitError as exc:
        msg = str(exc).lower()
        if "no tracking information" not in msg and "no upstream" not in msg:
            raise
    # No upstream configured — fetch origin then merge its HEAD
    try:
        _run(["fetch", "origin"], cwd=repo_dir, timeout=timeout)
    except GitError:
        pass
    upstream = _ensure_upstream(repo_dir)
    if upstream:
        return _run(["merge", "--ff-only", upstream], cwd=repo_dir, timeout=timeout)
    return _run(["merge", "--ff-only", "FETCH_HEAD"], cwd=repo_dir, timeout=timeout)


def repo_details(repo_dir: Path) -> dict[str, str | None]:
    """Extra local facts for the repo info popup (all best-effort, no network)."""
    info: dict[str, str | None] = {
        "origin": get_origin_url(repo_dir),
        "upstream": _try(
            ["rev-parse", "--abbrev-ref", "--symbolic-full-name", "@{u}"], repo_dir
        ),
        "last_commit": _try(
            ["log", "-1", "--format=%h %s  (%an, %cr)"], repo_dir
        ),
        "changes": _try(["status", "--short"], repo_dir),
        "stashes": _try(["stash", "list"], repo_dir),
        "last_fetch": None,
    }
    fetch_head = _try(["rev-parse", "--git-path", "FETCH_HEAD"], repo_dir)
    if fetch_head:
        p = Path(fetch_head)
        p = p if p.is_absolute() else repo_dir / p
        if p.exists():
            import datetime as _dt

            ts = _dt.datetime.fromtimestamp(p.stat().st_mtime)
            info["last_fetch"] = ts.strftime("%Y-%m-%d %H:%M")
    return info


def stash(repo_dir: Path) -> str:
    """Stash uncommitted changes (git stash)."""
    return _run(["stash"], cwd=repo_dir)


def set_remote_url(repo_dir: Path, url: str, remote: str = "origin") -> None:
    """Set the URL of a remote (default: origin)."""
    _run(["remote", "set-url", remote, url], cwd=repo_dir)


def url_is_ssh(url: str | None) -> bool:
    """Return True if url is an SSH git URL (git@ or ssh://)."""
    if not url:
        return False
    return url.startswith("git@") or url.startswith("ssh://")


def sync_status(
    repo_dir: Path,
    do_fetch: bool = False,
    fetch_url: str | None = None,
    auth: GitAuth | None = None,
    ssh_key: str | None = None,
    ssh_pass: str | None = None,
) -> SyncStatus:
    """Inspect a local repo: branch, ahead/behind vs upstream, dirty tree.

    Without do_fetch, ahead/behind are relative to the remote-tracking refs
    already on disk (possibly stale): `status.fetched` stays False. A failed
    fetch is recorded in `status.fetch_error` (never silently ignored, or a
    repo behind the remote would look synced).
    """
    status = SyncStatus()
    try:
        if do_fetch:
            try:
                fetch(repo_dir, url=fetch_url, auth=auth, ssh_key=ssh_key,
                      ssh_pass=ssh_pass)
                status.fetched = True
            except GitError as e:
                status.fetch_error = str(e) or "git fetch failed"
            except subprocess.TimeoutExpired:
                status.fetch_error = "git fetch timed out"

        if _try(["rev-parse", "-q", "--verify", "HEAD"], repo_dir) is None:
            # no commits yet (freshly created remote, cloned while empty)
            status.empty = True
            status.branch = _try(["symbolic-ref", "--short", "HEAD"], repo_dir)
            behind = _try(["rev-list", "--count", "@{u}"], repo_dir)
            status.behind = int(behind) if behind else 0
            return status

        # current branch (or detached)
        head = _run(["rev-parse", "--abbrev-ref", "HEAD"], cwd=repo_dir)
        if head == "HEAD":
            status.detached = True
            status.branch = None
        else:
            status.branch = head

        # dirty working tree?
        # untracked files ("??") don't block a fast-forward pull and git stash
        # leaves them alone: count them apart from real changes
        porcelain = _run(["status", "--porcelain"], cwd=repo_dir)
        entries = [ln for ln in porcelain.splitlines() if ln.strip()]
        status.untracked = sum(1 for ln in entries if ln.startswith("??"))
        status.dirty = len(entries) > status.untracked

        _fill_latest_tag(repo_dir, status)

        # upstream comparison (after a URL-fetch, adopt origin/<branch> if needed)
        if not status.detached:
            upstream = _ensure_upstream(repo_dir) if (do_fetch and fetch_url) else None
            if upstream is None:
                try:
                    _run(
                        ["rev-parse", "--abbrev-ref", "--symbolic-full-name", "@{u}"],
                        cwd=repo_dir,
                    )
                except GitError:
                    status.has_upstream = False
                    return status

            counts = _run(
                ["rev-list", "--left-right", "--count", "@{u}...HEAD"],
                cwd=repo_dir,
            )
            behind_str, _, ahead_str = counts.partition("\t")
            status.behind = int(behind_str or 0)
            status.ahead = int((ahead_str or "0").strip() or 0)
    except GitError as e:
        status.error = str(e)
    except (subprocess.TimeoutExpired, ValueError) as e:
        status.error = str(e)
    return status


def _fill_latest_tag(repo_dir: Path, status: SyncStatus) -> None:
    """Highest version tag (git's version sort: 1.0.10 > 1.0.9) + its
    relation to HEAD: commits after it, and whether HEAD contains it."""
    tag = _try(
        [
            "for-each-ref",
            "--count=1",
            "--sort=-v:refname",
            "--format=%(refname:short)",
            "refs/tags",
        ],
        repo_dir,
    )
    if not tag:
        return
    status.tag = tag
    ref = f"refs/tags/{tag}"
    ahead = _try(["rev-list", "--count", f"{ref}..HEAD"], repo_dir)
    status.tag_ahead = int(ahead) if ahead else 0
    status.tag_in_head = (
        _try(["merge-base", "--is-ancestor", ref, "HEAD"], repo_dir) is not None
    )
