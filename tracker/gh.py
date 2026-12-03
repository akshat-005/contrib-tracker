"""Thin wrapper over the `gh` CLI. Auth stays in gh; this code never sees a token."""
from __future__ import annotations

import json
import subprocess
import time


class GhError(RuntimeError):
    pass


def _run(args: list[str], retries: int = 2) -> str:
    for attempt in range(retries + 1):
        p = subprocess.run(
            ["gh", *args], capture_output=True, text=True, encoding="utf-8"
        )
        if p.returncode == 0:
            return p.stdout
        err = (p.stderr or p.stdout).strip()
        # "unexpected end of JSON input" is gh receiving a cut-off response (heavy query timeouts)
        transient = any(f"HTTP {c}" in err for c in (502, 503, 504)) or "unexpected end of JSON" in err
        if not transient or attempt == retries:
            raise GhError(err[:500] or "gh failed")
        time.sleep(2 * (attempt + 1))
    raise GhError("gh failed")  # unreachable


def whoami() -> str:
    return json.loads(_run(["api", "user"]))["login"]


def graphql(query: str, **variables: str) -> dict:
    args = ["api", "graphql", "-f", f"query={query}"]
    for k, v in variables.items():
        args += ["-f", f"{k}={v}"]
    return json.loads(_run(args))["data"]


def compare_ahead(repo: str, base: str, head: str) -> int | None:
    """Commits `head` has that `base` lacks, e.g. compare_ahead('o/r', 'o:main', 'me:main')."""
    try:
        out = _run(["api", f"repos/{repo}/compare/{base}...{head}", "--jq", ".ahead_by"]).strip()
    except GhError:
        return None
    return int(out) if out.isdigit() else None


def search_issues(q: str, per_page: int = 30) -> list[dict]:
    out = _run(
        ["api", "-X", "GET", "search/issues", "-f", f"q={q}", "-f", f"per_page={per_page}"]
    )
    return json.loads(out)["items"]
