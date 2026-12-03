# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## Project

grove: Textual TUI that discovers a tree of git repos on GitLab / GitHub / Bitbucket via their REST APIs, mirrors it on disk, shows sync state, clones/updates repos. Credentials live in an encrypted vault, grouped into workspaces. README.md is the user-facing spec (keys, forms, SSH behaviour); keep it in sync when changing UX or key bindings.

## Commands

Python >= 3.13, managed with `uv`.

```sh
uv sync                                   # install deps (incl. dev group)
uv run grove                              # launch TUI (or ./run.sh)
uv run grove --list                       # non-TUI: unlock, discover, print active workspace tree
uv run pytest -q                          # full suite (~15s)
uv run pytest tests/test_git_ops.py::test_name -q   # single test
uv tool install --editable .              # install `grove` on PATH, live source
```

No linter/formatter is configured in pyproject (no ruff dependency); code uses `# noqa` markers in ruff style.

Vault path override: `--vault PATH` or `GROVE_VAULT` env var. Use a throwaway vault for manual testing; never touch `~/.config/grove/vault.enc`.

## Architecture

Data flow: **vault -> workspace -> Config -> providers (remote tree) + local scan -> unified tree -> TUI**.

- `models.py` — all dataclasses. Two families: tree nodes (`RemoteNode` from providers, `UnifiedNode` merged remote+local with `NodeState`/`SyncStatus`), and vault model (`VaultData` > `Workspace` > `ProviderCred`), each with `to_dict`/`from_dict`. New persisted fields must default in `from_dict` (`d.get(...)`) so old vaults keep loading.
- `vault.py` — encrypted JSON file: scrypt KDF header (plaintext) + Fernet ciphertext. Enforces KDF floors (`MIN_N` etc.) against downgrade; re-encrypts old vaults at current strength on unlock; migrates legacy `~/.config/repotree/vault.enc` (project's old name). Atomic save via `.tmp` + replace, 0600 perms.
- `config.py` — `config_from_workspace` flattens the active workspace into `Config` (clone_base, protocol, ssh_key/pass, list of `RootSpec`). One `RootSpec` per (credential, root); `RootSpec[key]` reads provider options (`base_url`, `group`, `org`, `user`, `workspace`).
- `providers/` — `Provider` ABC in `base.py` (requests session, real User-Agent to dodge Cloudflare challenges, retry+backoff on 5xx/network errors, `_check` raising `AuthError` with provider-specific `_auth_hint`, Link-header pagination). Each provider implements `_auth_headers` + `discover() -> RemoteNode`. Register new providers in `providers/__init__.py` `_REGISTRY`.
- `discovery.py` — `discover_remote` runs providers in parallel; `build_unified` merges remote tree with local clones. Local clones are matched by **normalised origin URL** (`git_ops.normalize_remote_url`, https/ssh/token-insensitive), not by path, so existing checkouts anywhere under clone_base are recognised. New clones go to `clone_base/<path minus root prefix>`. Local repos not on remote are attached as `LOCAL_ONLY`.
- `state.py` — `repo_key` identity (host-aware) for NEW detection; `known_repos` is persisted per workspace in the vault. `legacy_repo_key` kept for backward compat.
- `git_ops.py` — thin `subprocess` git wrapper (no GitPython). `sync_status` without `do_fetch` compares against on-disk remote-tracking refs (may be stale; `SyncStatus.fetched` stays False) and records fetch failures in `fetch_error` — never treat an unfetched status as verified. URL fetches pass explicit refspecs for heads **and** tags (refspec fetches don't auto-follow tags). State mapping lives in `SyncStatus.node_state()`. Security invariants: tokens are **never** put in URLs; HTTPS auth goes through a temp `GIT_ASKPASS` script reading `GROVE_GIT_USER`/`GROVE_GIT_TOKEN` from env; SSH uses `GIT_SSH_COMMAND` with `-i key -o IdentitiesOnly=yes` and an `SSH_ASKPASS` helper for passphrases; `scrub_secrets` masks credentials in error text shown in the log. Update is `pull --ff-only` only.
- `app.py` — `GroveApp`: bindings, tree rendering, actions. Network/git work runs in `@work(thread=True)` workers that touch the UI only via `self.call_from_thread(...)`. Only one git/network operation runs at a time: start one via `_begin_op(name)` (or `_run_bulk`), end it with `_end_op()` from the worker's `finally` (via `call_from_thread`); `_idle()` refuses new ones, `r` is queued (`_queued_refresh`). `_syncing` is the "keep going" flag that `esc` clears; workers check it between repos/phases. Workers are deliberately not `exclusive` (that would cancel the previous worker mid-`finally`). Discovery chains into the fetch worker via `_end_op(chain)`. The log is a `RichLog`: `log_msg(msg)` is plain text, `log_msg(msg, markup=True)` parses Rich markup, so `escape()` dynamic parts. `enter` on a repo opens `RepoInfoScreen` (body built by `_repo_info`, hints by `_diagnose`). `_keys_hint` builds the keys bar from `BINDINGS`. All CSS (incl. modal screens) lives in `GroveApp.CSS`.
- `screens.py` — modal screens (unlock/create vault, workspace manager, workspace form, credential form, branch picker, confirm/choice/prompt). `parse_root_url` / `normalize_base_url` turn pasted URLs into roots + base_url (GitHub Enterprise gets `/api/v3`).
- Startup: after unlock, with >1 workspace `_after_unlock` opens `WorkspaceManagerScreen(startup=True)` (active preselected) before the first discovery.
- `SyncStatus.dirty` counts tracked changes only; untracked files go in `untracked` and never make a repo OUT_OF_SYNC (pull doesn't need them stashed, `git stash` skips them).
- `widgets.py` — Rich `Text` labels for tree nodes (state glyphs, NEW badge, protocol-mismatch badge).
- `__main__.py` — argparse CLI: TUI (default), `--list`, `--export` (plaintext JSON), `--import` (into a new vault only).

## Testing

- `tests/conftest.py` autouse fixture lowers `SCRYPT_N` to `MIN_N` so vault tests are fast.
- TUI flows are tested headless with Textual's `app.run_test()` / `pilot` (pytest-asyncio, `asyncio_mode = "auto"`); seed a vault in `tmp_path` and patch `grove.app.discover_remote` to avoid network.
- Git ops tests use real `git` against temp repos; `git` must be on PATH.
