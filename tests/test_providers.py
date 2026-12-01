"""Provider discovery with the network mocked at requests.Session.get."""

from __future__ import annotations

from unittest.mock import Mock, patch

import pytest
import requests

from grove.config import RootSpec
from grove.models import NodeKind
from grove.providers.base import AuthError, ProviderError
from grove.providers.bitbucket import BitbucketProvider
from grove.providers.github import GitHubProvider
from grove.providers.gitlab import GitLabProvider


# _paginate_links yields already-parsed JSON pages; mocks return those directly.


def test_github_org_flat(tmp_path):
    root = RootSpec(provider="github", token="t", options={"org": "acme"})
    pages = [
        [
            {
                "name": "repo-a",
                "clone_url": "https://github.com/acme/repo-a.git",
                "ssh_url": "git@github.com:acme/repo-a.git",
                "html_url": "https://github.com/acme/repo-a",
            },
            {
                "name": "repo-b",
                "clone_url": "https://github.com/acme/repo-b.git",
                "ssh_url": "git@github.com:acme/repo-b.git",
                "html_url": "https://github.com/acme/repo-b",
            },
        ]
    ]
    with patch.object(GitHubProvider, "_paginate_links", return_value=iter(pages)):
        node = GitHubProvider(root).discover()

    repos = list(node.iter_repos())
    assert {r.name for r in repos} == {"repo-a", "repo-b"}
    assert all(r.kind is NodeKind.REPO for r in repos)
    # clone URL stays credential-free (auth is per-command via GIT_ASKPASS)
    a = next(r for r in repos if r.name == "repo-a")
    assert a.clone_url == "https://github.com/acme/repo-a.git"
    assert "t@" not in a.clone_url
    assert a.path == "acme/repo-a"


def test_github_ssh_protocol():
    root = RootSpec(provider="github", token="t", options={"org": "acme"})
    pages = [
        [
            {
                "name": "r",
                "clone_url": "https://github.com/acme/r.git",
                "ssh_url": "git@github.com:acme/r.git",
            }
        ]
    ]
    with patch.object(GitHubProvider, "_paginate_links", return_value=iter(pages)):
        node = GitHubProvider(root, use_ssh=True).discover()
    repo = next(node.iter_repos())
    assert repo.clone_url == "git@github.com:acme/r.git"


def test_gitlab_nested_groups():
    root = RootSpec(
        provider="gitlab",
        token="t",
        options={"group": "top", "base_url": "https://gl.test"},
    )

    def fake_paginate(self, url, params=None):
        if url.endswith("/groups/top"):
            return iter([{"id": 1, "path": "top", "name": "Top"}])
        if url.endswith("/groups/1/projects") or url.endswith("/groups/top/projects"):
            return iter(
                [
                    [
                        {
                            "path": "p1",
                            "http_url_to_repo": "https://gl.test/top/p1.git",
                            "ssh_url_to_repo": "git@gl.test:top/p1.git",
                            "web_url": "https://gl.test/top/p1",
                        }
                    ]
                ]
            )
        if url.endswith("/groups/1/subgroups") or url.endswith("/groups/top/subgroups"):
            return iter([[{"id": 2}]])
        if url.endswith("/groups/2"):
            return iter([{"id": 2, "path": "sub", "name": "Sub"}])
        if url.endswith("/groups/2/projects"):
            return iter(
                [
                    [
                        {
                            "path": "p2",
                            "http_url_to_repo": "https://gl.test/top/sub/p2.git",
                            "ssh_url_to_repo": "git@gl.test:top/sub/p2.git",
                        }
                    ]
                ]
            )
        if url.endswith("/groups/2/subgroups"):
            return iter([[]])
        raise AssertionError(f"unexpected url {url}")

    with patch.object(GitLabProvider, "_paginate_links", fake_paginate):
        node = GitLabProvider(root).discover()

    paths = {r.path for r in node.iter_repos()}
    assert paths == {"top/p1", "top/sub/p2"}
    p1 = next(r for r in node.iter_repos() if r.name == "p1")
    # credential-free URL: token must never be embedded
    assert p1.clone_url == "https://gl.test/top/p1.git"


def test_gitlab_includes_archived_projects_flagged():
    root = RootSpec(provider="gitlab", token="t", options={"group": "top"})
    seen_params: list = []

    def fake_paginate(self, url, params=None):
        if url.endswith("/groups/top"):
            return iter([{"id": 1, "path": "top", "name": "Top"}])
        if url.endswith("/projects"):
            seen_params.append(params)
            return iter([[
                {"path": "live", "http_url_to_repo": "https://gitlab.com/top/live.git"},
                {"path": "old", "archived": True,
                 "http_url_to_repo": "https://gitlab.com/top/old.git"},
            ]])
        return iter([[]])

    with patch.object(GitLabProvider, "_paginate_links", fake_paginate):
        node = GitLabProvider(root).discover()
    repos = {r.name: r for r in node.iter_repos()}
    assert set(repos) == {"live", "old"}
    assert repos["old"].archived and not repos["live"].archived
    assert "archived" not in seen_params[0]  # not filtered server-side


def _gh_user_discover(token_login: str | None, user: str = "me"):
    root = RootSpec(provider="github", token="t", options={"user": user})
    calls: list = []

    def fake_paginate(self, url, params=None):
        calls.append((url, params))
        return iter([[{"name": "r", "clone_url": "https://github.com/me/r.git"}]])

    with patch.object(GitHubProvider, "_paginate_links", fake_paginate), \
         patch.object(GitHubProvider, "_token_login", return_value=token_login):
        GitHubProvider(root).discover()
    return calls[0]


def test_github_own_user_lists_private_repos_via_user_endpoint():
    url, params = _gh_user_discover("me", user="Me")
    assert url == "https://api.github.com/user/repos"
    assert params["affiliation"] == "owner"


def test_github_other_user_uses_public_endpoint():
    url, _ = _gh_user_discover("someone-else")
    assert url == "https://api.github.com/users/me/repos"
    url, _ = _gh_user_discover(None)
    assert url == "https://api.github.com/users/me/repos"


def test_github_token_login_failure_falls_back():
    p = GitHubProvider(RootSpec(provider="github", token="t", options={"user": "me"}))
    r = Mock(spec=requests.Response)
    r.status_code = 401
    r.headers = {"Content-Type": "application/json"}
    r.url = "https://api.github.com/user"
    p.session.get = Mock(return_value=r)
    assert p._token_login() is None


def _resp(status: int):
    r = Mock(spec=requests.Response)
    r.status_code = status
    return r


def _provider():
    return GitHubProvider(RootSpec(provider="github", token="t", options={"org": "a"}))


def test_get_retries_transient_5xx():
    """A transient 503 (Bitbucket edge / proxy) is retried, then succeeds."""
    p = _provider()
    p.session.get = Mock(side_effect=[_resp(503), _resp(503), _resp(200)])
    with patch("grove.providers.base.time.sleep") as sleep:
        resp = p._get("http://x")
    assert resp.status_code == 200
    assert p.session.get.call_count == 3
    assert sleep.call_count == 2  # backoff between the three attempts


def test_get_returns_last_5xx_after_exhausting_retries():
    """Persistent 503 returns the final response for _check to format."""
    p = _provider()
    p.session.get = Mock(return_value=_resp(503))
    with patch("grove.providers.base.time.sleep"):
        resp = p._get("http://x")
    assert resp.status_code == 503
    assert p.session.get.call_count == p.MAX_RETRIES + 1


def test_get_retries_network_errors_then_raises():
    """Connection errors retry, then surface as a ProviderError."""
    p = _provider()
    p.session.get = Mock(side_effect=requests.ConnectionError("boom"))
    with patch("grove.providers.base.time.sleep"):
        with pytest.raises(ProviderError, match="network error"):
            p._get("http://x")
    assert p.session.get.call_count == p.MAX_RETRIES + 1


def test_get_does_not_retry_4xx():
    """A 401 is not transient — return immediately, no retry."""
    p = _provider()
    p.session.get = Mock(return_value=_resp(401))
    with patch("grove.providers.base.time.sleep") as sleep:
        resp = p._get("http://x")
    assert resp.status_code == 401
    assert p.session.get.call_count == 1
    assert sleep.call_count == 0


def test_bitbucket_401_hint_mentions_scopes_and_email():
    """Bitbucket auth error must point at the scopeless-token / email pitfall."""
    p = BitbucketProvider(RootSpec(provider="bitbucket", token="t", options={}))
    resp = _resp(401)
    resp.headers = {}
    resp.url = "https://api.bitbucket.org/2.0/workspaces/ws/projects"
    with pytest.raises(AuthError) as ei:
        p._check(resp)
    msg = str(ei.value)
    assert "WITH SCOPES" in msg
    assert "EMAIL" in msg
    assert "USERNAME" in msg
    # generic GitLab wording must not leak into the Bitbucket message
    assert "gitlab.com" not in msg


def test_anonymous_discovery_sends_no_auth_headers():
    """No token = public-repo scan: never send an empty auth header."""
    from grove.providers.github import GitHubProvider
    from grove.providers.gitlab import GitLabProvider

    gh = GitHubProvider(RootSpec(provider="github", options={"org": "acme"}))
    assert "Authorization" not in gh.session.headers

    gl = GitLabProvider(RootSpec(provider="gitlab", options={"group": "acme"}))
    assert "PRIVATE-TOKEN" not in gl.session.headers
