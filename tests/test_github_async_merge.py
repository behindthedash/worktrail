import json
import subprocess

import pytest

from worktrail.github_async_merge import direct_merge


class Runner:
    def __init__(self, *responses):
        self.responses = iter(responses)
        self.calls = []

    def __call__(self, cmd):
        self.calls.append(cmd)
        code, payload = next(self.responses)
        body = payload if isinstance(payload, str) else json.dumps(payload)
        return subprocess.CompletedProcess(
            cmd,
            1 if code >= 400 else 0,
            f"HTTP/2 {code}\r\nX-Test: yes\r\n\r\n{body}",
            "",
        )


def response(status, **details):
    return {"status": status, "details": details}


def merge(runner, **kwargs):
    return direct_merge("owner", "repo", 42, "squash", "head", runner=runner, **kwargs)


@pytest.mark.parametrize("status", ["merged", "enqueued"])
def test_immediate(status):
    runner = Runner((200, response(status, message="done", sha="commit")))
    assert merge(runner).status == status
    assert len(runner.calls) == 1
    command = runner.calls[0]
    assert "repos/owner/repo/pulls/42/merge-async" in command
    assert all(
        x in command
        for x in (
            "X-GitHub-Api-Version: 2026-03-10",
            "merge_action=direct_merge",
            "merge_method=squash",
            "sha=head",
            "bypass_rules=false",
        )
    )


@pytest.mark.parametrize("status", ["merged", "enqueued", "failed"])
def test_accepted_then_terminal(status):
    runner = Runner(
        (202, response("pending", uuid="request-id")),
        (200, response("pending")),
        (200, response(status, message="finished")),
    )
    result = merge(runner)
    assert (result.status, result.uuid, result.message) == (
        status,
        "request-id",
        "finished",
    )
    assert len(runner.calls) == 3
    assert runner.calls[1][-1].endswith("/merge-async/request-id")


def test_matching_conflict_is_adopted():
    pending = response(
        "pending",
        uuid="id",
        expected_head_sha="head",
        merge_action="direct_merge",
        merge_method="squash",
        bypass_rules=False,
    )
    runner = Runner((409, pending), (200, response("merged")))
    assert merge(runner).status == "merged"
    assert len(runner.calls) == 2


@pytest.mark.parametrize(
    "key,value",
    [
        ("expected_head_sha", "other"),
        ("merge_action", "default"),
        ("merge_method", "merge"),
        ("bypass_rules", True),
    ],
)
def test_mismatching_conflict_is_not_adopted(key, value):
    details = {
        "uuid": "id",
        "expected_head_sha": "head",
        "merge_action": "direct_merge",
        "merge_method": "squash",
        "bypass_rules": False,
    }
    details[key] = value
    runner = Runner((409, response("pending", **details)))
    assert merge(runner).status == "conflict"
    assert len(runner.calls) == 1


@pytest.mark.parametrize(
    "code,payload",
    [
        (200, "bad json"),
        (200, response("pending")),
        (202, response("pending")),
        (500, {"message": "server error"}),
    ],
)
def test_malformed_or_error_submit(code, payload):
    runner = Runner((code, payload))
    assert merge(runner).status == "error"
    assert len(runner.calls) == 1


def test_malformed_poll_and_budget_exhaustion():
    runner = Runner((202, response("pending", uuid="id")), (200, response("unknown")))
    assert merge(runner).status == "error"
    runner = Runner((202, response("pending", uuid="id")), (200, response("pending")))
    result = merge(runner, poll_budget=1)
    assert (result.status, result.uuid) == ("timeout", "id")
    assert len(runner.calls) == 2


def test_empty_head_never_submits():
    runner = Runner()
    with pytest.raises(ValueError):
        direct_merge("owner", "repo", 42, "merge", "", runner=runner)
    assert not runner.calls
