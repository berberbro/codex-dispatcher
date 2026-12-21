"""GitHub CLI transport. Never includes subprocess stderr in remote reports."""
import json
import os
import re
import subprocess
from urllib.parse import urlencode

from .protocol import match


class HubError(RuntimeError):
    pass


class GitHub:
    def __init__(self, exe, queue):
        self.exe, self.queue = exe, queue
        inherited = ("HOME", "PATH", "USER", "LOGNAME", "LANG", "LC_ALL",
                     "TMPDIR", "GH_CONFIG_DIR", "GH_TOKEN")
        self.env = {k: os.environ[k] for k in inherited if k in os.environ}
        self.env.update(GH_PROMPT_DISABLED="1", GH_NO_UPDATE_NOTIFIER="1",
                        GIT_TERMINAL_PROMPT="0")

    def gh(self, *args, timeout=30, stdin=None):
        try:
            p = subprocess.run([self.exe, *args], input=stdin, capture_output=True,
                               timeout=timeout, env=self.env, check=False)
        except (OSError, subprocess.TimeoutExpired):
            raise HubError("GitHub command unavailable or timed out") from None
        if p.returncode:
            raise HubError("GitHub command failed; check scoped authentication and access")
        return p.stdout

    def api(self, path):
        try:
            return json.loads(self.gh("api", "--hostname", "github.com", path))
        except (ValueError, RecursionError):
            raise HubError("unexpected GitHub response") from None

    def private(self, repo, expected_id=None):
        data = self.api(f"repos/{repo}")
        if (data.get("private") is not True or data.get("visibility") != "private"
                or data.get("full_name", "").casefold() != repo.casefold()
                or (expected_id is not None and data.get("id") != expected_id)):
            raise HubError("repository must be private and match its configured identity")
        return data

    def page(self, path, **query):
        for i in range(1, 101):
            page = self.api(path + "?" + urlencode(dict(query, per_page=100, page=i)))
            if not isinstance(page, list):
                raise HubError("unexpected GitHub page")
            yield from page
            if len(page) < 100:
                return
        raise HubError("GitHub page limit exceeded; archive queue history")

    def issues(self):
        return self.page(f"repos/{self.queue}/issues", state="open",
                         labels="codex-dispatch", sort="created", direction="asc")

    def comments(self, n):
        return self.page(f"repos/{self.queue}/issues/{n}/comments")

    def post(self, n, body):
        self.private(self.queue)
        self.gh("api", "--hostname", "github.com", "--method", "POST",
                f"repos/{self.queue}/issues/{n}/comments", "--input", "-",
                stdin=json.dumps({"body":body}).encode())

    def pr(self, repo, branch, commit, repo_id):
        self.private(repo, repo_id)
        owner = repo.split("/")[0]
        for p in self.page(f"repos/{repo}/pulls", state="open", head=f"{owner}:{branch}"):
            h = p.get("head") or {}
            headrepo = h.get("repo") or {}
            url = p.get("html_url")
            if (h.get("sha") == commit and h.get("ref") == branch
                    and headrepo.get("full_name", "").casefold() == repo.casefold()
                    and match(rf"https://github\.com/{re.escape(repo)}/pull/[1-9][0-9]*", url)):
                return url
        return None
