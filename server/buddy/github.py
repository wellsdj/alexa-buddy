"""GitHub by voice (Plan D, Buddy 2): your repos, what's new on them, cloning one to work on, and pull requests.

It uses the `gh` program that's already signed in on this Mac, as you. Buddy never sees the token or a password.
Every command is a fixed list of words built here (no shell, nothing the model typed goes in unchecked), with a time
limit. Reading (listing repos, commits, pull requests, issues) needs no yes. Cloning needs a yes (it adds a project).
Pushing a branch and opening a pull request needs a spoken yes every time, because it's public. Buddy never pushes to
the main branch, never force-pushes, and never merges on GitHub: you do that.
"""
from __future__ import annotations

import asyncio
import json
import os
import re
import shutil
from pathlib import Path

from .jobboard import _clean_env

NAME = re.compile(r"^[A-Za-z0-9_.-]{1,100}$")
BRANCH = re.compile(r"^buddy/[a-z0-9][a-z0-9._-]{0,60}$")
PROTECTED_BRANCHES = {"main", "master", "develop", "production", "release", "trunk", "gh-pages"}
TIMEOUT_S = 60


class GitHubError(Exception):
    """Said aloud: why it couldn't be done."""


def projects_dir() -> Path:
    return Path(os.environ.get("BUDDY_PROJECTS_DIR") or Path.home() / "BuddyProjects")


def _env() -> dict:
    env = _clean_env()
    env.update(GH_PROMPT_DISABLED="1", GH_NO_UPDATE_NOTIFIER="1", NO_COLOR="1", GH_SPINNER_DISABLED="1")
    return env


async def run(argv: list[str], cwd: Path | None = None, timeout: float = TIMEOUT_S) -> tuple[int, str]:
    """(exit code, output). Never a shell."""
    if not argv or shutil.which(argv[0]) is None:
        return 127, f"{argv[0] if argv else '(nothing)'} isn't installed"
    try:
        p = await asyncio.create_subprocess_exec(*argv, cwd=str(cwd) if cwd else None, env=_env(),
                                                 stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.PIPE,
                                                 stderr=asyncio.subprocess.STDOUT)
    except OSError as e:
        return 126, str(e)
    try:
        out, _ = await asyncio.wait_for(p.communicate(), timeout)
    except asyncio.TimeoutError:
        p.kill()
        return 124, "it took too long"
    return p.returncode or 0, out.decode("utf-8", "replace")[-20_000:]


class GitHub:
    def __init__(self, runner=run):
        self.run = runner
        self._user = ""

    async def user(self) -> str:
        if self._user:
            return self._user
        code, out = await self.run(["gh", "api", "user", "--jq", ".login"])
        if code != 0 or not out.strip():
            raise GitHubError("GitHub isn't signed in on this Mac. Run gh auth login in Terminal once, then ask again")
        self._user = out.strip().splitlines()[-1]
        return self._user

    async def repos(self, limit: int = 30) -> list[dict]:
        code, out = await self.run(["gh", "repo", "list", "--limit", str(max(1, min(limit, 100))), "--json",
                                    "name,description,updatedAt,isPrivate,url,defaultBranchRef"])
        if code != 0:
            raise GitHubError("I couldn't get your repos from GitHub just now")
        try:
            return json.loads(out)
        except ValueError:
            raise GitHubError("GitHub sent back something I couldn't read") from None

    async def find(self, name: str) -> dict | None:
        want = _clean(name)
        repos = await self.repos(100)
        exact = [r for r in repos if _clean(r["name"]) == want]
        if exact:
            return exact[0]
        close = [r for r in repos if want and (want in _clean(r["name"]) or _clean(r["name"]) in want)]
        return close[0] if len(close) == 1 else None

    async def news(self, name: str) -> dict:
        """The latest commits, open pull requests and issues of one of your repos."""
        repo = await self.find(name)
        if repo is None:
            raise GitHubError(f"I can't find a repo called {name} on your GitHub")
        full = f"{await self.user()}/{repo['name']}"
        out: dict = {"name": repo["name"], "url": repo["url"]}
        code, commits = await self.run(["gh", "api", f"repos/{full}/commits?per_page=5", "--jq",
                                        "[.[] | {msg: (.commit.message | split(\"\\n\")[0]), date: .commit.author.date}]"])
        out["commits"] = _json(commits) if code == 0 else []
        code, prs = await self.run(["gh", "pr", "list", "-R", full, "--limit", "5", "--json", "number,title,author"])
        out["pulls"] = _json(prs) if code == 0 else []
        code, issues = await self.run(["gh", "issue", "list", "-R", full, "--limit", "5", "--json", "number,title"])
        out["issues"] = _json(issues) if code == 0 else []
        return out

    async def clone(self, name: str, dest_root: Path | None = None) -> Path:
        repo = await self.find(name)
        if repo is None:
            raise GitHubError(f"I can't find a repo called {name} on your GitHub")
        if not NAME.match(repo["name"]):
            raise GitHubError("that repo has a name I can't safely use as a folder")
        dest_root = dest_root or projects_dir()
        dest = dest_root / repo["name"]
        if dest.exists():
            return dest                  # already here: use it as it is
        dest_root.mkdir(parents=True, exist_ok=True)
        code, out = await self.run(["gh", "repo", "clone", f"{await self.user()}/{repo['name']}", str(dest)], timeout=300)
        if code != 0:
            raise GitHubError("the download from GitHub didn't work")
        return dest

    async def open_pr(self, root: Path, branch: str, title: str, body: str) -> str:
        """Push the branch (never main, never forced) and open a pull request. Only after a spoken yes."""
        if not BRANCH.match(branch) or branch.split("/")[-1] in PROTECTED_BRANCHES:
            raise GitHubError("I only push my own buddy/ branches, never main")
        code, remote = await self.run(["git", "remote", "get-url", "origin"], cwd=root)
        if code != 0 or "github.com" not in remote:
            raise GitHubError("that project isn't on GitHub, so there's nowhere to send it")
        code, out = await self.run(["git", "push", "-u", "origin", f"{branch}:{branch}"], cwd=root, timeout=120)
        if code != 0:
            raise GitHubError("pushing to GitHub didn't work")
        code, out = await self.run(["gh", "pr", "create", "--head", branch, "--title", title[:120],
                                    "--body", body[:4000]], cwd=root, timeout=120)
        if code != 0:
            if "already exists" in out:
                code, out = await self.run(["gh", "pr", "view", branch, "--json", "url", "--jq", ".url"], cwd=root)
                return out.strip()
            raise GitHubError("the branch is on GitHub, but opening the pull request didn't work")
        urls = re.findall(r"https://github\.com/\S+/pull/\d+", out)
        return urls[-1] if urls else out.strip()[-200:]


def _clean(name: str) -> str:
    return re.sub(r"[^a-z0-9]+", "", (name or "").lower())


def _json(text: str):
    try:
        return json.loads(text)
    except ValueError:
        return []


def news_text(n: dict) -> str:
    parts = [f"On {n['name']}:"]
    if n.get("commits"):
        parts.append("the latest change was \"" + n["commits"][0]["msg"][:90] + "\"")
    if n.get("pulls"):
        parts.append(f"{len(n['pulls'])} open pull request{'s' if len(n['pulls']) != 1 else ''}, "
                     f"the newest \"{n['pulls'][0]['title'][:70]}\"")
    else:
        parts.append("no open pull requests")
    parts.append(f"{len(n['issues'])} open issue{'s' if len(n['issues']) != 1 else ''}" if n.get("issues") else "no open issues")
    return parts[0] + " " + "; ".join(parts[1:]) + "."
