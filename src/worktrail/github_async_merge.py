"""Head-bound GitHub asynchronous pull request merges."""

from __future__ import annotations

import json
import subprocess
from collections.abc import Callable
from dataclasses import dataclass
from typing import Literal
from urllib.parse import quote


@dataclass(frozen=True)
class MergeResult:
    status: Literal["merged", "enqueued", "failed", "conflict", "timeout", "error"]
    message: str = ""
    uuid: str | None = None
    sha: str | None = None


def _run(cmd: list[str]) -> subprocess.CompletedProcess[str]:
    return subprocess.run(cmd, check=False, capture_output=True, text=True)


def _request(runner: Callable, cmd: list[str]) -> tuple[int | None, dict, str]:
    try:
        response = runner(cmd)
    except OSError as exc:
        return None, {}, str(exc)
    output = response.stdout or ""
    headers, separator, body = output.replace("\r\n", "\n").partition("\n\n")
    try:
        code = int(headers.splitlines()[0].split()[1]) if separator else None
        payload = json.loads(body) if separator else None
        if not isinstance(payload, dict):
            raise TypeError("response is not an object")
    except (ValueError, IndexError, TypeError):
        return None, {}, response.stderr or "Malformed GitHub API response"
    return code, payload, response.stderr or ""


def direct_merge(
    owner: str,
    repo: str,
    pull_number: int,
    merge_method: str,
    sha: str,
    *,
    runner: Callable = _run,
    poll_budget: int = 10,
) -> MergeResult:
    """Submit once and poll at most *poll_budget* times; never retry submission."""
    if not sha or not sha.strip():
        raise ValueError("an expected head SHA is required")
    if poll_budget < 0:
        raise ValueError("poll_budget must be nonnegative")
    endpoint = f"repos/{quote(owner, safe='')}/{quote(repo, safe='')}/pulls/{pull_number}/merge-async"
    common = [
        "gh",
        "api",
        "--include",
        "-H",
        "Accept: application/vnd.github+json",
        "-H",
        "X-GitHub-Api-Version: 2026-03-10",
    ]
    submit = common + [
        "--method",
        "PUT",
        endpoint,
        "-f",
        "merge_action=direct_merge",
        "-f",
        f"merge_method={merge_method}",
        "-f",
        f"sha={sha}",
        "-F",
        "bypass_rules=false",
    ]
    code, payload, error = _request(runner, submit)
    details = payload.get("details")
    if not isinstance(details, dict):
        details = {}
    message = details.get("message") or payload.get("message") or error
    if not isinstance(message, str):
        message = "Malformed GitHub API response"
    status = payload.get("status")
    if code == 200 and status in ("merged", "enqueued"):
        return MergeResult(status, message, sha=details.get("sha"))
    if code not in (202, 409):
        return MergeResult("error", message or f"Unexpected HTTP status: {code}")
    request_id = details.get("uuid")
    if code == 409 and (
        details.get("expected_head_sha") != sha
        or details.get("merge_action") != "direct_merge"
        or details.get("merge_method") != merge_method
        or details.get("bypass_rules") is not False
    ):
        return MergeResult(
            "conflict", message or "Existing merge request does not match"
        )
    if not isinstance(request_id, str) or not request_id or "/" in request_id:
        return MergeResult("error", message or "Missing merge request UUID")
    for _ in range(poll_budget):
        code, payload, error = _request(
            runner,
            common + ["--method", "GET", f"{endpoint}/{quote(request_id, safe='')}"],
        )
        details = payload.get("details")
        if code != 200 or not isinstance(details, dict):
            return MergeResult("error", error or "Malformed merge result", request_id)
        status = payload.get("status")
        message = details.get("message", "")
        if not isinstance(message, str):
            return MergeResult("error", "Malformed merge result message", request_id)
        if status in ("merged", "enqueued", "failed"):
            return MergeResult(status, message, request_id, details.get("sha"))
        if status != "pending":
            return MergeResult("error", "Malformed merge result status", request_id)
    return MergeResult("timeout", "Merge request is still pending", request_id)
