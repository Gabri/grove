"""Workspace / credential form UX: key reachability, protocol-gated SSH fields."""

from __future__ import annotations

from textual.app import App, ComposeResult
from textual.widgets import Input, Select, Static, TextArea

from grove.app import GroveApp
from grove.models import ProviderCred, Workspace
from grove.screens import (
    CredentialFormScreen,
    WorkspaceFormScreen,
    normalize_base_url,
)


class Host(App):
    """Bare host app used to push the modal screens under test.

    Reuses the real app CSS so the modals get their real geometry.
    """

    CSS = GroveApp.CSS

    def compose(self) -> ComposeResult:
        yield Static("host")


async def _open_form(pilot, app, **kwargs) -> WorkspaceFormScreen:
    app.push_screen(WorkspaceFormScreen(**kwargs))
    await pilot.pause()
    return app.screen


# --------------------------------------------------------------------------
# reaching the key sub-form
# --------------------------------------------------------------------------


async def test_ctrl_a_adds_key_even_with_focus_in_an_input():
    """ctrl+a is Input's 'go to start' — the screen binding must still win."""
    app = Host()
    async with app.run_test(size=(100, 40)) as pilot:
        scr = await _open_form(pilot, app)
        scr.query_one("#name", Input).focus()
        await pilot.pause()
        await pilot.press("ctrl+a")
        await pilot.pause()
        assert isinstance(app.screen, CredentialFormScreen)


async def test_add_key_button_opens_credential_form():
    app = Host()
    async with app.run_test(size=(100, 40)) as pilot:
        await _open_form(pilot, app)
        await pilot.click("#add-key")
        await pilot.pause()
        assert isinstance(app.screen, CredentialFormScreen)


async def test_enter_on_empty_key_list_opens_credential_form():
    app = Host()
    async with app.run_test(size=(100, 40)) as pilot:
        scr = await _open_form(pilot, app)
        scr.query_one("#keys-list").focus()
        await pilot.pause()
        await pilot.press("enter")
        await pilot.pause()
        assert isinstance(app.screen, CredentialFormScreen)


async def test_key_buttons_do_not_save_the_workspace():
    """Add/edit/remove buttons must not fall through to the 'ok' branch."""
    app = Host()
    dismissed: list = []
    async with app.run_test(size=(100, 40)) as pilot:
        scr = await _open_form(pilot, app)
        scr.dismiss = lambda result=None: dismissed.append(result)  # type: ignore[method-assign]
        await pilot.click("#edit-key")
        await pilot.pause()
        await pilot.click("#del-key")
        await pilot.pause()
        assert dismissed == []


# --------------------------------------------------------------------------
# SSH fields follow the protocol select
# --------------------------------------------------------------------------


async def test_ssh_fields_disabled_under_https_and_toggle_with_protocol():
    app = Host()
    async with app.run_test(size=(100, 40)) as pilot:
        scr = await _open_form(pilot, app)
        key_in = scr.query_one("#ssh-key", Input)
        pass_in = scr.query_one("#ssh-pass", Input)
        assert key_in.disabled and pass_in.disabled

        scr.query_one("#protocol", Select).value = "ssh"
        await pilot.pause()
        assert not key_in.disabled and not pass_in.disabled

        scr.query_one("#protocol", Select).value = "https"
        await pilot.pause()
        assert key_in.disabled and pass_in.disabled


async def test_ssh_fields_enabled_when_editing_an_ssh_workspace():
    ws = Workspace(name="w", protocol="ssh", ssh_key="~/.ssh/id_ed25519")
    app = Host()
    async with app.run_test(size=(100, 40)) as pilot:
        scr = await _open_form(pilot, app, existing=ws)
        assert not scr.query_one("#ssh-key", Input).disabled
        assert not scr.query_one("#ssh-pass", Input).disabled


async def test_https_workspace_saves_without_ssh_settings():
    """Switching to HTTPS drops the SSH key/passphrase from what is saved."""
    ws = Workspace(
        name="w", protocol="ssh", ssh_key="~/.ssh/id_ed25519", ssh_pass="pw"
    )
    app = Host()
    saved: list = []
    async with app.run_test(size=(100, 40)) as pilot:
        scr = await _open_form(pilot, app, existing=ws)
        scr.dismiss = lambda result=None: saved.append(result)  # type: ignore[method-assign]
        scr.query_one("#protocol", Select).value = "https"
        await pilot.pause()
        await pilot.pause()
        await pilot.click("#ok")
        await pilot.pause()
    assert saved and saved[0].protocol == "https"
    assert saved[0].ssh_key is None
    assert saved[0].ssh_pass is None


# --------------------------------------------------------------------------
# explicit base URL on the credential form
# --------------------------------------------------------------------------


def test_normalize_base_url():
    # public hosts need no base_url at all
    assert normalize_base_url("github", "https://github.com") is None
    assert normalize_base_url("gitlab", "gitlab.com") is None
    assert normalize_base_url("github", "  ") is None
    # github enterprise gets the API suffix, with or without scheme
    assert normalize_base_url("github", "ghe.corp.com") == "https://ghe.corp.com/api/v3"
    assert (
        normalize_base_url("github", "https://ghe.corp.com/api/v3")
        == "https://ghe.corp.com/api/v3"
    )
    # gitlab / bitbucket keep scheme://host (+ any subpath), no trailing slash
    assert normalize_base_url("gitlab", "https://gl.corp.com/") == "https://gl.corp.com"
    assert (
        normalize_base_url("gitlab", "https://corp.com/gitlab")
        == "https://corp.com/gitlab"
    )


async def test_credential_form_shows_and_saves_explicit_base_url():
    cred = ProviderCred(
        "gitlab", "work", "glpat-x",
        base_url="https://gl.corp.com", roots=[{"group": "team/x"}],
    )
    app = Host()
    saved: list = []
    async with app.run_test(size=(100, 40)) as pilot:
        app.push_screen(CredentialFormScreen(existing=cred))
        await pilot.pause()
        scr = app.screen
        # base_url is its own field; roots stay bare paths
        assert scr.query_one("#base-url", Input).value == "https://gl.corp.com"
        assert scr.query_one("#roots", TextArea).text == "team/x"
        scr.dismiss = lambda result=None: saved.append(result)  # type: ignore[method-assign]
        scr.query_one("#base-url", Input).value = "https://gl2.corp.com"
        await pilot.click("#ok")
        await pilot.pause()
    assert saved and saved[0].base_url == "https://gl2.corp.com"
    assert saved[0].roots == [{"group": "team/x"}]


async def test_explicit_base_url_wins_over_url_derived_one():
    app = Host()
    saved: list = []
    async with app.run_test(size=(100, 40)) as pilot:
        app.push_screen(CredentialFormScreen())
        await pilot.pause()
        scr = app.screen
        scr.dismiss = lambda result=None: saved.append(result)  # type: ignore[method-assign]
        scr.query_one("#label", Input).value = "work"
        scr.query_one("#token", Input).value = "glpat-x"
        scr.query_one("#base-url", Input).value = "https://gl.corp.com"
        scr.query_one("#roots", TextArea).text = "https://gitlab.client.com/team/x"
        await pilot.click("#ok")
        await pilot.pause()
    assert saved and saved[0].base_url == "https://gl.corp.com"


async def test_github_public_org_needs_no_base_url():
    """The reported flow: add github.com repos over HTTPS, no base URL, no SSH."""
    app = Host()
    saved: list = []
    async with app.run_test(size=(100, 40)) as pilot:
        app.push_screen(CredentialFormScreen())
        await pilot.pause()
        scr = app.screen
        scr.dismiss = lambda result=None: saved.append(result)  # type: ignore[method-assign]
        scr.query_one("#provider", Select).value = "github"
        scr.query_one("#label", Input).value = "oss"
        scr.query_one("#token", Input).value = "ghp-x"
        scr.query_one("#roots", TextArea).text = "https://github.com/GoogleCloudPlatform"
        await pilot.click("#ok")
        await pilot.pause()
    assert saved and saved[0].base_url is None
    assert saved[0].roots == [{"org": "GoogleCloudPlatform"}]


# --------------------------------------------------------------------------
# label / token are optional: SSH-only or public-org scans need no token
# --------------------------------------------------------------------------


async def test_label_defaults_to_provider_name():
    app = Host()
    saved: list = []
    async with app.run_test(size=(100, 40)) as pilot:
        app.push_screen(CredentialFormScreen())
        await pilot.pause()
        scr = app.screen
        scr.dismiss = lambda result=None: saved.append(result)  # type: ignore[method-assign]
        scr.query_one("#provider", Select).value = "github"
        scr.query_one("#token", Input).value = "ghp-x"
        scr.query_one("#roots", TextArea).text = "acme"
        await pilot.click("#ok")
        await pilot.pause()
    assert saved and saved[0].label == "github"


async def test_token_is_optional_for_public_scans():
    app = Host()
    saved: list = []
    async with app.run_test(size=(100, 40)) as pilot:
        app.push_screen(CredentialFormScreen())
        await pilot.pause()
        scr = app.screen
        scr.dismiss = lambda result=None: saved.append(result)  # type: ignore[method-assign]
        scr.query_one("#provider", Select).value = "github"
        scr.query_one("#roots", TextArea).text = "GoogleCloudPlatform"
        await pilot.click("#ok")
        await pilot.pause()
    assert saved and saved[0].token == ""
    assert saved[0].roots == [{"org": "GoogleCloudPlatform"}]
