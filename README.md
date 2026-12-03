# grove

TUI to clone and keep in sync a **tree** of git repositories spread across
**GitLab**, **GitHub** and **Bitbucket**.

It auto-discovers the remote hierarchy via the provider APIs, mirrors it on disk,
shows at a glance which repos are out of sync, lets you update them, and flags
**new** repos that appeared on the remote since your last run.

Keys live in an **encrypted vault** (master password) and are organised into
**workspaces** you can switch between.

## Concepts

- **Vault** — a single encrypted file (`~/.config/grove/vault.enc`), unlocked
  with a master password (min 8 chars). All tokens live inside it; nothing is
  stored in plaintext. Encryption: scrypt-derived key (N=2¹⁷) + Fernet (AES).
  Old vaults are transparently re-encrypted at current strength on unlock;
  headers advertising weakened KDF parameters are rejected (anti-tampering).
- **Token hygiene** — tokens are **never embedded in git URLs** (they would
  land in `.git/config` and the process list). HTTPS auth is injected
  per-command through a `GIT_ASKPASS` helper; SSH operations use either the
  system agent or a **per-workspace key path** (see below). Anything resembling
  a credential is masked in the log panel.
- **Workspace** — a named context (e.g. per client). Each workspace holds one
  key per provider (at least one key total), the discovery roots for those keys,
  its own saved tree state, protocol preference (`https`/`ssh`) and optional
  SSH key path. Switch workspace → switch keys + protocol.

## What it does

- **Auto-discovery** — walks GitLab groups/subgroups, a GitHub org/user, and
  Bitbucket workspaces/projects through their APIs.
- **Mirrored layout** — clones into `clone_base/<group>/.../<repo>`.
- **Sync at a glance** — coloured tree. Right after discovery grove runs a
  `git fetch` on every cloned repo, so the state is checked against the
  remote, not against possibly stale local refs:
  - `✓` green — synced (dim green: only compared with local refs, remote not
    checked yet — e.g. fetch cancelled)
  - `↻` yellow — out of sync (behind `↓`, ahead `↑`, dirty `✎`)
  - `↓` cyan — on remote, not cloned yet
  - `⚠` red — local only (no longer on remote)
  - `✗` red — error, with the short reason next to the name (`enter` for details)
  - `[↔https]` / `[↔ssh]` magenta — local origin protocol differs from workspace setting
  - after the branch, the **latest tag** (highest version, e.g. `2.1.4`):
    `+N` = N commits on HEAD after it (unreleased work); yellow = HEAD does
    not contain it (you're behind, or it was tagged on another branch). Tags
    are fetched from the remote and a tag moved there overwrites the local one.
  - `(empty repo)` — no commits yet
  - `?N` dim — N untracked files: informational only, they don't make a
    repo out of sync (a pull doesn't need them stashed, `git stash` ignores them)
  - `archived` — archived on the remote (GitLab/GitHub). Listed so existing
    clones aren't flagged local-only; bulk clone (`c` on a folder, `U`)
    skips them, `c` on the repo itself clones it
- **New-over-time** — a `NEW` badge marks repos absent on your previous run.
- **Easy update** — `git pull --ff-only` on one repo or all out-of-sync ones.
  Repos with uncommitted changes (`✎`) prompt for **stash & pull** or skip.

## Install

```sh
# Install as a system tool (puts `grove` on PATH via ~/.local/bin/)
uv tool install .

# Editable install — changes to source take effect immediately (dev)
uv tool install --editable .

# Reinstall after pulling updates
uv tool install --reinstall .
```

`~/.local/bin/` must be on your `PATH` (it usually already is; if not, add it to
your shell profile).

Alternatively with pipx:

```sh
pipx install .
# or
pipx install --editable .
```

After installation `grove` is available as a plain command:

```sh
grove
grove --list
grove --vault /path/to/vault.enc
grove --export dump.json   # decrypted backup — plaintext, handle with care
grove --import dump.json   # restore into a fresh vault (new password)
```

## Run (without installing)

```sh
./run.sh          # syncs deps and launches the TUI
# or
uv run grove
```

On first launch you set a master password, then create a workspace and add a key
— all inside the TUI.

With more than one workspace, unlocking opens the workspace list with the
last used one preselected: `enter` opens the highlighted one, `esc` the last
used. Nothing is scanned until you choose. (Workspace names live inside the
encrypted vault, so the list can only appear after the password.)

### Keys (in the TUI)

| key | action |
|-----|--------|
| `enter` | on a repo: details (origin, upstream, ahead/behind, tag, last commit/fetch, local changes), full error text and what to do; `f` inside re-fetches that repo |
| `w` | workspace manager — create/switch/edit/copy/delete workspaces and their keys |
| `b` | quick-set the local clone base dir of the active workspace |
| `r` | refresh remote discovery + rescan local |
| `f` | fetch sync status again (`git fetch`, parallel) for cloned repos — also runs automatically after `r` |
| `c` | clone selected repo / subtree — full or shallow (`--depth 1`) |
| `u` | update (ff-only) selected repo / subtree; prompts stash if dirty |
| `U` | update + clone every repo in the focused folder — on a repo, the folder containing it (top-level repos: the whole root). Confirm popup lists what will be pulled/cloned and what is skipped (local changes, archived); honours the `/` filter |
| `B` | switch branch on selected repo (popup with branch list) |
| `R` | rewrite origin URLs of cloned repos to match workspace protocol |
| `s` | open a shell at the selected repo/group path |
| `/` | filter the tree by name/path (empty = clear) |
| `o` | open the selected repo/group in the browser |
| `P` | change the vault master password |
| `esc` | cancel discovery/fetch, or stop a running update/clone after the repo in progress |
| `q` | quit |

One git operation runs at a time (discovery, fetch, update/clone, stash &
pull, remote rewrite, branch switch): starting another while one runs is
refused with a log note, except `r`, which is queued and starts when the
current one ends.

The status bar shows the **active workspace** and its **provider keys** (by
label), so you always know which credentials are in use.

### Workspace manager (`w`)

| key | action |
|-----|--------|
| `enter` | switch to highlighted workspace |
| `n` | new workspace (opens workspace form) |
| `e` | edit highlighted workspace (opens workspace form) |
| `c` | copy highlighted workspace (opens pre-filled workspace form) |
| `d` | delete highlighted workspace |
| `esc` | close |

### Workspace form (`n` / `e`)

A single form for all workspace settings:

- **name** — workspace identifier
- **local folder** — clone base dir (empty = vault default `~/repos`)
- **clone protocol** — `HTTPS (token auth)` or `SSH (key auth)`
- **keys** — provider API credentials (one per provider), via the
  `+ Add key` / `Edit` / `Remove` buttons or:
  - `ctrl+a` — add a new key
  - `enter` — edit selected key (`enter` on the empty list adds one)
  - `del` — remove selected key
- the two **SSH** fields below only appear when the protocol is `SSH`; HTTPS
  workspaces authenticate with the provider token and never use them:
  - **SSH private key path** — identity file used for git operations
    (e.g. `~/.ssh/id_ed25519`); leave empty to use the system SSH agent
  - **SSH key passphrase** — if the key is passphrase-protected, store the
    passphrase here (encrypted in the vault, like tokens); grove supplies it to
    ssh non-interactively, so no `ssh-agent` / `ssh-add` is needed

### Adding / editing a key

Pick provider and the **roots** (one per line). Everything else is optional:

- **label** (e.g. `work`, `personal`) — cosmetic, names the key in listings;
  empty = the provider name
- **token / app-password** — needed for **private** repos and higher API rate
  limits. Empty = anonymous scan: only **public** repos are listed (grove logs a
  note). Discovery always uses the provider **REST API**, so an SSH key never
  substitutes for a token — SSH only authenticates the git transport.
- **base URL** — empty = the provider's public host
- **user** — bitbucket only (shown for that provider)

- **roots** are the **remote** groups/orgs to scan, *not* a local folder:

  ```
  team/platform        # gitlab group (+ its subgroups), shorthand
  org=acme             # github org
  user=me              # github user (your own login + token: private repos too)
  workspace=myws       # bitbucket workspace
  ```

  You can also paste a full URL and grove will parse the host, group/org and
  base_url automatically:

  ```
  https://gitlab.client.com/team/platform   # self-hosted: sets base_url + group
  https://github.com/orgs/acme              # github org
  ```

- **base URL** is **required for self-hosted / SSO GitLab** (e.g.
  `https://gitlab.client.com`) and for GitHub Enterprise (a bare host is
  accepted — grove appends `/api/v3`). A typed base URL wins over one derived
  from a pasted root URL. Leave empty for gitlab.com / github.com. The API uses
  your token directly and **bypasses SSO (FortiAuth/SAML)** — but the token must
  be valid, unexpired, and have scope **`read_api`** (or `api`).

Re-adding a key for a provider that already exists in the workspace **replaces**
it (one key per provider per workspace) — that's how you fix a wrong base_url.

## SSH workspaces

Set the workspace protocol to **SSH** in the workspace form. grove will then:

- Use SSH clone URLs (`git@...`) for all git operations.
- If **SSH private key path** is set, inject it via `GIT_SSH_COMMAND` with
  `IdentitiesOnly=yes`, so git uses exactly that identity — a running agent
  can't hijack the auth with a different key (which on multi-account GitLab
  would authenticate you as the wrong user).
- If the key is **passphrase-protected**, set the passphrase in the workspace
  form too: it's stored encrypted in the vault and handed to ssh through an
  `SSH_ASKPASS` helper — no `eval $(ssh-agent)` / `ssh-add` dance required.
- If the key path is left empty, git falls back to whatever keys the running SSH
  agent has loaded (`ssh-add`).

Before SSH operations grove runs a preflight check and warns in the log if the
key file is missing or is passphrase-protected with no stored passphrase.

Different workspaces can point to different key files, so switching workspace
also switches the identity used for git.

If a cloned repo's `origin` URL protocol doesn't match the workspace setting
(e.g. the repo was cloned over HTTPS but the workspace is now set to SSH), the
tree shows a **`[↔https]`** / **`[↔ssh]`** badge. Press `R` to rewrite all
mismatched origins to the correct protocol in one step.

## Pointing at clones you already have

Set the workspace **clone base dir** (`b` or via the workspace form) to the
folder where your repos already live. grove matches existing clones by their
`origin` remote URL (normalised across https/ssh/token forms), so a checkout is
recognised **wherever** it sits under that folder — its on-disk layout need not
match the remote hierarchy. Only *new* repos are cloned, into
`clone_base/<group>/.../<repo>`.

## Notes

- Update is **fast-forward only** — never merges/rebases divergent history.
  Repos with uncommitted changes (`✎`) prompt for a **stash & pull** or skip.
- Requires the `git` CLI on PATH.
- Override paths: `GROVE_VAULT` env var or `--vault`.
