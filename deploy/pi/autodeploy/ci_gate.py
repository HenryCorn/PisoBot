#!/usr/bin/env python3
"""Resolve a public branch and check its exact commit's GitHub Actions result.

This is a read-only deployment prerequisite, not a deployment controller.
"""

import argparse
import json
import re
import subprocess
import sys
import urllib.error
import urllib.parse
import urllib.request


SHA = re.compile(r"[0-9a-f]{40}\Z")
REPOSITORY = re.compile(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+\Z")
BRANCH = re.compile(r"[A-Za-z0-9][A-Za-z0-9._/-]*\Z")
MAX_PAGES = 10
TIMEOUT = 20


class GateError(Exception):
    def __init__(self, message, retry_after=300):
        super().__init__(message)
        self.retry_after = retry_after


def api(path, query=None):
    url = "https://api.github.com" + path
    if query:
        url += "?" + urllib.parse.urlencode(query)
    request = urllib.request.Request(
        url,
        headers={
            "Accept": "application/vnd.github+json",
            "User-Agent": "pisobot-autodeploy-ci-gate",
            "X-GitHub-Api-Version": "2022-11-28",
        },
    )
    try:
        with urllib.request.urlopen(request, timeout=TIMEOUT) as response:
            data = json.load(response)
    except urllib.error.HTTPError as exc:
        import time
        try:
            delay = max(int(exc.headers.get("Retry-After", "0")),
                        int(exc.headers.get("X-RateLimit-Reset", "0")) - int(time.time()))
        except ValueError:
            delay = 300
        raise GateError(f"GitHub API returned HTTP {exc.code}", max(300, min(delay, 86400))) from exc
    except (urllib.error.URLError, OSError, ValueError) as exc:
        raise GateError(f"GitHub API unavailable: {exc}") from exc
    if not isinstance(data, dict):
        raise GateError("Unexpected GitHub API response")
    return data


def branch_head(repository, branch):
    if not REPOSITORY.fullmatch(repository):
        raise GateError("Invalid repository")
    if not BRANCH.fullmatch(branch) or ".." in branch or branch.endswith((".", "/")):
        raise GateError("Invalid branch")
    ref = "refs/heads/" + branch
    try:
        result = subprocess.run(
            ["git", "ls-remote", "--heads", "--",
             f"https://github.com/{repository}.git", ref],
            check=True, capture_output=True, text=True, timeout=TIMEOUT,
        )
    except (subprocess.SubprocessError, OSError) as exc:
        raise GateError(f"Cannot resolve branch: {exc}") from exc
    lines = result.stdout.splitlines()
    if len(lines) != 1:
        raise GateError("Branch did not resolve to exactly one commit")
    fields = lines[0].split("\t")
    if len(fields) != 2 or fields[1] != ref or not SHA.fullmatch(fields[0]):
        raise GateError("Invalid branch response")
    return fields[0]


def pages(path, key, query=None):
    query = dict(query or {})
    query["per_page"] = 100
    for page in range(1, MAX_PAGES + 1):
        query["page"] = page
        data = api(path, query)
        items = data.get(key)
        if not isinstance(items, list):
            raise GateError("Unexpected GitHub API page")
        yield from items
        if len(items) < 100:
            return
    raise GateError("GitHub API pagination limit reached")


def passed(repository, branch, sha, workflow="tests.yml", job="unittest"):
    if not REPOSITORY.fullmatch(repository) or not SHA.fullmatch(sha):
        raise GateError("Invalid repository or commit")
    if not re.fullmatch(r"[A-Za-z0-9_.-]+\.ya?ml", workflow):
        raise GateError("Invalid workflow filename")
    base = f"/repos/{repository}/actions"
    workflow_path = f"{base}/workflows/{urllib.parse.quote(workflow, safe='')}"
    info = api(workflow_path)
    workflow_id = info.get("id")
    if (info.get("name") != "Tests" or info.get("state") != "active"
            or type(workflow_id) is not int or workflow_id <= 0):
        raise GateError("Tests workflow is missing or inactive")
    for run in pages(
        workflow_path + "/runs", "workflow_runs",
        {"event": "push", "branch": branch, "head_sha": sha},
    ):
        if not isinstance(run, dict):
            raise GateError("Unexpected workflow run")
        if (
            run.get("head_sha") != sha
            or run.get("head_branch") != branch
            or run.get("event") != "push"
            or run.get("status") != "completed"
            or run.get("conclusion") != "success"
            or run.get("workflow_id") != workflow_id
            or not isinstance(run.get("head_repository"), dict)
            or not isinstance(run["head_repository"].get("full_name"), str)
            or run["head_repository"].get("full_name", "").lower() != repository.lower()
        ):
            continue
        run_id = run.get("id")
        if not isinstance(run_id, int) or isinstance(run_id, bool):
            raise GateError("Invalid workflow run ID")
        jobs = list(pages(f"{base}/runs/{run_id}/jobs", "jobs"))
        matched = [item for item in jobs if isinstance(item, dict) and item.get("name") == job]
        if (len(matched) == 1 and matched[0].get("status") == "completed"
                and matched[0].get("conclusion") == "success"):
            return True
    return False


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("repository", help="public GitHub owner/repository")
    parser.add_argument("--branch", default="main")
    parser.add_argument("--workflow", default="tests.yml")
    parser.add_argument("--job", default="unittest")
    args = parser.parse_args(argv)
    try:
        sha = branch_head(args.repository, args.branch)
        if not passed(args.repository, args.branch, sha, args.workflow, args.job):
            print(f"WAIT {sha}: no successful push workflow and job")
            return 1
        if branch_head(args.repository, args.branch) != sha:
            print("WAIT: branch changed during CI check")
            return 1
        print(f"PASS {sha}")
        return 0
    except GateError as exc:
        print(f"WAIT: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
