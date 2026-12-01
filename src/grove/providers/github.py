"""GitHub provider: list repos for an org or user (flat hierarchy: root -> repos)."""

from __future__ import annotations

from ..models import NodeKind, RemoteNode
from .base import Provider, ProviderError


class GitHubProvider(Provider):
    name = "github"

    def _auth_headers(self) -> dict:
        h = {"Accept": "application/vnd.github+json"}
        if self.root.token:
            h["Authorization"] = f"Bearer {self.root.token}"
        return h

    @property
    def api(self) -> str:
        return (self.root["base_url"] or "https://api.github.com").rstrip("/")

    def discover(self) -> RemoteNode:
        org = self.root["org"]
        user = self.root["user"]
        params: dict = {"per_page": 100}
        if org:
            list_url = f"{self.api}/orgs/{org}/repos"
            root_name = org
        elif user:
            root_name = user
            if self._token_login() == str(user).lower():
                # /users/{u}/repos only ever lists PUBLIC repos; the token
                # owner's private ones come from /user/repos
                list_url = f"{self.api}/user/repos"
                params["affiliation"] = "owner"
            else:
                list_url = f"{self.api}/users/{user}/repos"
        else:
            raise ProviderError("github root: need 'org' or 'user'")

        node = RemoteNode(
            kind=NodeKind.GROUP,
            name=root_name,
            path=root_name,
            provider=self.name,
        )
        for page in self._paginate_links(list_url, params=params):
            for repo in page:
                node.children.append(self._repo_node(repo, root_name))
        return node

    def _token_login(self) -> str | None:
        """Lowercased login of the token's owner, or None (no/limited token)."""
        if not self.root.token:
            return None
        try:
            resp = self._get(f"{self.api}/user")
            self._check(resp)
            login = resp.json().get("login")
        except (ProviderError, ValueError):
            return None
        return login.lower() if isinstance(login, str) else None

    def _repo_node(self, repo: dict, parent_path: str) -> RemoteNode:
        rpath = f"{parent_path}/{repo['name']}"
        # clone URLs are credential-free; auth goes through GIT_ASKPASS
        url = repo.get("ssh_url") if self.use_ssh else repo.get("clone_url")
        return RemoteNode(
            kind=NodeKind.REPO,
            name=repo["name"],
            path=rpath,
            provider=self.name,
            clone_url=url,
            web_url=repo.get("html_url"),
            archived=bool(repo.get("archived")),
        )
