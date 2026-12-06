"""What the /source page shows (AGPL-3.0 section 13): version, commit and where the source is."""

import re
from importlib import metadata

from ..config import Settings

_COMMIT = re.compile(r"[0-9a-f]{7,40}")


def package_version() -> str:
    try:
        return metadata.version("reeldex")
    except metadata.PackageNotFoundError:
        return ""


def source_info(settings: Settings) -> dict:
    """{version, commit, repo, tree}: repo is the configured URL ("" if none), tree its page for
    the exact commit when one is known (GitHub: /tree/<sha>, Forgejo/Gitea: /src/commit/<sha>)."""
    repo = settings.web_source_url.strip().rstrip("/")
    if not re.match(r"https?://", repo, re.I):
        repo = ""
    commit = settings.git_commit.strip().lower()
    if not _COMMIT.fullmatch(commit):
        commit = ""
    tree = ""
    if repo and commit:
        github = re.match(r"https?://(www\.)?github\.com/", repo)
        tree = f"{repo}/tree/{commit}" if github else f"{repo}/src/commit/{commit}"
    return {"version": package_version(), "commit": commit, "repo": repo, "tree": tree}
