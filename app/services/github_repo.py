"""Read a public GitHub repository well enough to review it.

What this collects is deliberately bounded. A review does not need every
byte of the project; it needs the shape of the tree, what the project says
about itself, how it was built over time, and a sample of real source files.
Pulling more than that costs tokens without improving the judgement.

Only public repositories are supported. A server-side token is used purely
to raise the rate limit (60/hour unauthenticated, 5000/hour with a token)
and never to reach anything the intern has not made public.
"""

from __future__ import annotations

import asyncio
import base64
import io
import logging
import re
import zipfile
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional
from urllib.parse import quote

import httpx

from app.core.config import settings

logger = logging.getLogger("uvicorn.error")

GITHUB_API = "https://api.github.com"

# Files worth reading in full: they say what the project is and how it runs.
MANIFEST_FILES = {
    "readme.md", "readme.rst", "readme.txt", "readme",
    "package.json", "requirements.txt", "pyproject.toml", "pipfile",
    "go.mod", "cargo.toml", "pom.xml", "build.gradle", "composer.json",
    "gemfile", "dockerfile", "docker-compose.yml", "docker-compose.yaml",
    "makefile", ".env.example", "vercel.json", "netlify.toml",
}

SOURCE_EXTENSIONS = {
    ".py", ".ts", ".tsx", ".js", ".jsx", ".go", ".rs", ".java", ".kt",
    ".rb", ".php", ".cs", ".swift", ".vue", ".svelte", ".sql",
}

# Directories whose contents say nothing about the author's work.
IGNORED_DIRS = {
    "node_modules", ".git", "dist", "build", ".next", ".output", "vendor",
    "__pycache__", ".venv", "venv", "target", "coverage", ".turbo", "out",
}

MAX_SOURCE_FILES = 12
MAX_FILE_BYTES = 24_000
REQUEST_TIMEOUT = 30.0


class RepoAccessError(RuntimeError):
    """The repository could not be read — missing, private, or renamed."""


@dataclass
class RepoSnapshot:
    """Everything the review service is given about a repository."""

    owner: str
    name: str
    html_url: str
    description: Optional[str]
    default_branch: str
    languages: Dict[str, int]
    topics: List[str]
    created_at: str
    pushed_at: str
    size_kb: int
    stargazers: int
    is_fork: bool
    license_name: Optional[str]

    commit_count: int
    commit_messages: List[str]
    distinct_commit_days: int
    contributors: List[str]

    tree: List[str]
    has_tests: bool
    has_ci: bool
    has_dockerfile: bool
    has_readme: bool

    manifests: Dict[str, str] = field(default_factory=dict)
    source_samples: Dict[str, str] = field(default_factory=dict)

    def as_facts(self) -> Dict[str, Any]:
        """The subset stored on the enrollment, so an admin can see what the
        review was based on without re-fetching the repository."""
        return {
            "repo": f"{self.owner}/{self.name}",
            "default_branch": self.default_branch,
            "languages": self.languages,
            "commit_count": self.commit_count,
            "distinct_commit_days": self.distinct_commit_days,
            "contributors": self.contributors,
            "file_count": len(self.tree),
            "has_tests": self.has_tests,
            "has_ci": self.has_ci,
            "has_dockerfile": self.has_dockerfile,
            "has_readme": self.has_readme,
            "is_fork": self.is_fork,
            "created_at": self.created_at,
            "pushed_at": self.pushed_at,
            "license": self.license_name,
        }


def parse_repo_url(url: str) -> tuple[str, str]:
    """Pull owner and repo out of a GitHub URL.

    Accepts the forms people actually paste: with or without .git, with or
    without a trailing slash, and with extra path segments such as /tree/main.
    """
    match = re.match(
        r"^https?://(?:www\.)?github\.com/([^/\s]+)/([^/\s?#]+)",
        url.strip(),
        flags=re.IGNORECASE,
    )
    if not match:
        raise RepoAccessError("That does not look like a GitHub repository URL.")
    owner, name = match.group(1), match.group(2)
    if name.endswith(".git"):
        name = name[:-4]
    return owner, name


def _headers() -> Dict[str, str]:
    headers = {
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
        # GitHub asks automated clients to identify themselves.
        "User-Agent": "turnpike-internship-reviewer",
    }
    if settings.GITHUB_TOKEN:
        headers["Authorization"] = f"Bearer {settings.GITHUB_TOKEN}"
    return headers


async def _get(client: httpx.AsyncClient, path: str, **params: Any) -> Any:
    response = await client.get(f"{GITHUB_API}{path}", params=params or None)
    if response.status_code == 404:
        raise RepoAccessError(
            "Repository not found. It must exist and be public for the review to read it."
        )
    if response.status_code == 403 and "rate limit" in response.text.lower():
        raise RepoAccessError("GitHub rate limit reached. Try again shortly.")
    response.raise_for_status()
    return response.json()


def _should_sample(path: str) -> bool:
    parts = path.split("/")
    if any(part in IGNORED_DIRS for part in parts):
        return False
    lowered = parts[-1].lower()
    if lowered in MANIFEST_FILES:
        return False
    return any(lowered.endswith(ext) for ext in SOURCE_EXTENSIONS)


async def _fetch_file(
    client: httpx.AsyncClient, owner: str, name: str, branch: str, path: str
) -> Optional[str]:
    # Fetch directly from raw.githubusercontent.com so file reads never consume
    # api.github.com's 60 req/hr unauthenticated rate limit.
    encoded_path = "/".join(quote(segment, safe="") for segment in path.split("/"))
    raw_url = f"https://raw.githubusercontent.com/{owner}/{name}/{quote(branch, safe='')}/{encoded_path}"
    try:
        resp = await client.get(raw_url)
        if resp.status_code == 200:
            return resp.content[:MAX_FILE_BYTES].decode("utf-8", errors="replace")
    except httpx.HTTPError:
        pass

    try:
        payload = await _get(client, f"/repos/{owner}/{name}/contents/{path}")
    except (RepoAccessError, httpx.HTTPError):
        return None
    if isinstance(payload, list) or payload.get("encoding") != "base64":
        return None
    try:
        raw = base64.b64decode(payload["content"])
    except Exception:
        return None
    return raw[:MAX_FILE_BYTES].decode("utf-8", errors="replace")


_EXT_LANGUAGE_MAP = {
    ".py": "Python",
    ".ts": "TypeScript",
    ".tsx": "TypeScript",
    ".js": "JavaScript",
    ".jsx": "JavaScript",
    ".html": "HTML",
    ".css": "CSS",
    ".scss": "SCSS",
    ".go": "Go",
    ".rs": "Rust",
    ".java": "Java",
    ".kt": "Kotlin",
    ".rb": "Ruby",
    ".php": "PHP",
    ".cs": "C#",
    ".swift": "Swift",
    ".vue": "Vue",
    ".svelte": "Svelte",
    ".sql": "SQL",
}


async def _fetch_snapshot_from_zip(
    client: httpx.AsyncClient, owner: str, name: str, repo_url: str
) -> RepoSnapshot:
    """Rate-limit-free fallback that inspects a public repository via GitHub's zip/HEAD endpoint."""
    zip_url = f"https://codeload.github.com/{owner}/{name}/zip/HEAD"
    resp = await client.get(zip_url)
    if resp.status_code == 404:
        raise RepoAccessError(
            "Repository not found or is private. Make sure the repository exists and is public."
        )
    resp.raise_for_status()

    try:
        zf = zipfile.ZipFile(io.BytesIO(resp.content))
    except zipfile.BadZipFile as exc:
        raise RepoAccessError("Could not unpack repository archive from GitHub.") from exc

    # Zip entries look like "<repo>-<branch>/<path>"; strip that leading prefix.
    branch_guess = "main"
    paths: List[str] = []
    entry_by_path: Dict[str, zipfile.ZipInfo] = {}
    languages: Dict[str, int] = {}

    for info in zf.infolist():
        if info.is_dir():
            continue
        raw_name = info.filename
        if "/" in raw_name:
            top, rel_path = raw_name.split("/", 1)
            if top.startswith(f"{name}-"):
                branch_guess = top[len(name) + 1 :] or branch_guess
        else:
            rel_path = raw_name

        if not rel_path:
            continue
        parts = rel_path.split("/")
        if any(part in IGNORED_DIRS for part in parts):
            continue

        paths.append(rel_path)
        entry_by_path[rel_path] = info
        for ext, lang in _EXT_LANGUAGE_MAP.items():
            if rel_path.lower().endswith(ext):
                languages[lang] = languages.get(lang, 0) + info.file_size
                break

    lowered_paths = [p.lower() for p in paths]
    snapshot = RepoSnapshot(
        owner=owner,
        name=name,
        html_url=f"https://github.com/{owner}/{name}",
        description=None,
        default_branch=branch_guess,
        languages=languages,
        topics=[],
        created_at="",
        pushed_at="",
        size_kb=max(1, len(resp.content) // 1024),
        stargazers=0,
        is_fork=False,
        license_name=None,
        commit_count=0,
        commit_messages=[],
        distinct_commit_days=0,
        contributors=[owner],
        tree=paths[:600],
        has_tests=any("test" in p or "spec" in p for p in lowered_paths),
        has_ci=any(p.startswith(".github/workflows/") for p in lowered_paths),
        has_dockerfile=any(
            p.split("/")[-1] in {"dockerfile", "docker-compose.yml", "docker-compose.yaml"}
            for p in lowered_paths
        ),
        has_readme=any(p.split("/")[-1].startswith("readme") for p in lowered_paths),
    )

    manifest_paths = [p for p in paths if p.split("/")[-1].lower() in MANIFEST_FILES][:8]
    sample_paths = [p for p in paths if _should_sample(p)][:MAX_SOURCE_FILES]

    for p in manifest_paths:
        with zf.open(entry_by_path[p]) as fh:
            snapshot.manifests[p] = fh.read(MAX_FILE_BYTES).decode("utf-8", errors="replace")
    for p in sample_paths:
        with zf.open(entry_by_path[p]) as fh:
            snapshot.source_samples[p] = fh.read(MAX_FILE_BYTES).decode("utf-8", errors="replace")

    logger.info(
        "Read %s/%s via zip fallback: %d files, %d sampled sources",
        owner,
        name,
        len(snapshot.tree),
        len(snapshot.source_samples),
    )
    return snapshot


async def fetch_repo_snapshot(repo_url: str) -> RepoSnapshot:
    """Collect the facts a review needs. Raises RepoAccessError on anything
    the intern can fix themselves (wrong URL, private repo)."""
    owner, name = parse_repo_url(repo_url)

    # Redirects must be followed: GitHub answers 301 for any repository that
    # has been renamed or transferred between owners, and interns paste the
    # URL they remember rather than the current one.
    async with httpx.AsyncClient(
        headers=_headers(), timeout=REQUEST_TIMEOUT, follow_redirects=True
    ) as client:
        try:
            repo = await _get(client, f"/repos/{owner}/{name}")
        except RepoAccessError as exc:
            if "rate limit" in str(exc).lower():
                logger.warning("GitHub API rate-limited for %s/%s; using codeload zip fallback.", owner, name)
                return await _fetch_snapshot_from_zip(client, owner, name, repo_url)
            raise
        if repo.get("private"):
            raise RepoAccessError("That repository is private. Make it public to submit it.")

        default_branch = repo.get("default_branch") or "main"

        languages, commits, tree_payload = await asyncio.gather(
            _get(client, f"/repos/{owner}/{name}/languages"),
            _get(client, f"/repos/{owner}/{name}/commits", per_page=100),
            _get(client, f"/repos/{owner}/{name}/git/trees/{default_branch}", recursive="1"),
            return_exceptions=True,
        )
        if not isinstance(tree_payload, dict) or not tree_payload.get("tree"):
            logger.warning("GitHub API tree unavailable for %s/%s; using codeload zip fallback.", owner, name)
            return await _fetch_snapshot_from_zip(client, owner, name, repo_url)
        languages = languages if isinstance(languages, dict) else {}
        commits = commits if isinstance(commits, list) else []
        tree_entries = tree_payload.get("tree", [])

        paths = [
            entry["path"]
            for entry in tree_entries
            if entry.get("type") == "blob"
            and not any(part in IGNORED_DIRS for part in entry["path"].split("/"))
        ]

        commit_messages: List[str] = []
        commit_days: set[str] = set()
        contributors: set[str] = set()
        for commit in commits:
            detail = commit.get("commit", {})
            message = (detail.get("message") or "").splitlines()[0][:160]
            if message:
                commit_messages.append(message)
            date = (detail.get("author") or {}).get("date") or ""
            if date:
                commit_days.add(date[:10])
            login = (commit.get("author") or {}).get("login")
            if login:
                contributors.add(login)

        lowered_paths = [path.lower() for path in paths]
        snapshot = RepoSnapshot(
            owner=owner,
            name=name,
            html_url=repo.get("html_url", repo_url),
            description=repo.get("description"),
            default_branch=default_branch,
            languages=languages,
            topics=repo.get("topics", []) or [],
            created_at=repo.get("created_at", ""),
            pushed_at=repo.get("pushed_at", ""),
            size_kb=repo.get("size", 0),
            stargazers=repo.get("stargazers_count", 0),
            is_fork=bool(repo.get("fork")),
            license_name=(repo.get("license") or {}).get("name"),
            commit_count=len(commits),
            commit_messages=commit_messages[:40],
            distinct_commit_days=len(commit_days),
            contributors=sorted(contributors),
            tree=paths[:600],
            has_tests=any(
                "test" in path or "spec" in path for path in lowered_paths
            ),
            has_ci=any(path.startswith(".github/workflows/") for path in lowered_paths),
            has_dockerfile=any(
                path.split("/")[-1] in {"dockerfile", "docker-compose.yml", "docker-compose.yaml"}
                for path in lowered_paths
            ),
            has_readme=any(
                path.split("/")[-1].startswith("readme") for path in lowered_paths
            ),
        )

        manifest_paths = [
            path for path in paths if path.split("/")[-1].lower() in MANIFEST_FILES
        ][:8]
        sample_paths = [path for path in paths if _should_sample(path)][:MAX_SOURCE_FILES]

        fetched = await asyncio.gather(
            *(_fetch_file(client, owner, name, default_branch, path) for path in manifest_paths + sample_paths),
            return_exceptions=True,
        )

        for path, content in zip(manifest_paths + sample_paths, fetched):
            if not isinstance(content, str):
                continue
            if path in manifest_paths:
                snapshot.manifests[path] = content
            else:
                snapshot.source_samples[path] = content

    logger.info(
        "Read %s/%s for review: %d files, %d commits, %d sampled sources",
        owner,
        name,
        len(snapshot.tree),
        snapshot.commit_count,
        len(snapshot.source_samples),
    )
    return snapshot
