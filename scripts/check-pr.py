#!/usr/bin/env python3
"""Read-only local PR check. Requires Python 3.9+ and an authenticated gh CLI."""

import argparse
import base64
import json
import re
import subprocess
import sys
import time
from datetime import datetime
from urllib.parse import quote

CI_FAILED, ERROR, REVIEW_PENDING, CI_PENDING = 1, 2, 3, 4
SHA = re.compile(r"[0-9a-f]{40}")
MARKER = re.compile(r"^<!-- pr-review-state:v1:([A-Za-z0-9+/=]+) -->\Z", re.M)
THREADS = """query($owner:String!, $repo:String!, $number:Int!, $endCursor:String) {
  repository(owner:$owner, name:$repo) {
    pullRequest(number:$number) {
      headRefOid
      reviewThreads(first:100, after:$endCursor) {
        nodes { id isResolved comments(first:1) { nodes { url } } }
        pageInfo { hasNextPage endCursor }
      }
    }
  }
}"""


def gh(*args):
    result = subprocess.run(["gh", *args], capture_output=True, timeout=45)
    if result.returncode:
        # Do not echo response bodies, credentials or comment text to the terminal.
        raise ValueError(f"gh {args[0]} 查询失败（退出码 {result.returncode}），请检查权限和网络")
    return json.loads(result.stdout)


def pages(endpoint, *args):
    data = gh("api", "--paginate", "--slurp", endpoint, *args)
    if not isinstance(data, list) or not data:
        raise ValueError("缺少 API 分页结果")
    return data


def positive(value):
    if type(value) is not int or value < 1:
        raise ValueError("无效的编号")
    return value


def head_sha(repo, number):
    head = gh("api", f"repos/{repo}/pulls/{number}")["head"]["sha"]
    if not SHA.fullmatch(head):
        raise ValueError("无效的 PR head")
    return head


def default_workflow(repo):
    is_template = gh("api", f"repos/{repo}")["is_template"]
    if type(is_template) is not bool:
        raise ValueError("无法判断目标仓库是否为模板")
    return "template-ci.yml" if is_template else "ci.yml"


RUN_FIELDS = ("run_number", "run_id", "run_attempt")


def latest_ci(repo, number, workflow, head):
    endpoint = (f"repos/{repo}/actions/workflows/{quote(workflow, safe='')}/runs"
                f"?event=pull_request&head_sha={head}&per_page=100")
    runs = []
    results = pages(endpoint)
    for page in results:
        if not isinstance(page["workflow_runs"], list):
            raise ValueError("无效的 workflow_runs")
        runs.extend(page["workflow_runs"])
    # Filtered Actions searches can be capped even with --paginate.
    if any(page["total_count"] != len(runs) for page in results):
        raise ValueError("CI 分页结果不完整或已变化，请重试")
    candidates = []
    for run in runs:
        if run["head_sha"] != head or run["event"] != "pull_request":
            continue
        if not any(pr["number"] == number for pr in run["pull_requests"]):
            continue
        # Rerunning an older run changes updated_at, not its workflow sequence.
        key = (positive(run["run_number"]), positive(run["id"]), positive(run["run_attempt"]))
        candidates.append((key, run))
    if not candidates:
        return CI_PENDING, "未找到与此 PR 和 head 匹配的 CI", None
    sequence, run = max(candidates, key=lambda pair: pair[0])
    _, run_id, attempt = sequence
    label = f"CI run {run_id} / attempt {attempt}"
    if run["status"] != "completed":
        return CI_PENDING, f"{label} 尚未完成", sequence
    conclusion = run["conclusion"]
    if not re.fullmatch(r"[a-z_]+", conclusion):
        raise ValueError("无效的 CI 结论")
    return (0 if conclusion == "success" else CI_FAILED), f"{label}: {conclusion}", sequence


def review_state(comment):
    user = comment["user"] or {}
    if (user.get("login") != "github-actions[bot]" or user.get("type") != "Bot"
            or (comment.get("performed_via_github_app") or {}).get("slug") != "github-actions"):
        return None
    match = MARKER.search(comment["body"].rstrip())
    if not match:
        return None
    try:
        state = json.loads(base64.b64decode(match[1], validate=True).decode("utf-8"))
        fields = {
            "version", "head", "conclusion", "critical_count", "important_count",
            "suggestion_count", "reviewer", "model",
        }
        if not isinstance(state, dict) or set(state) not in (fields, fields.union(RUN_FIELDS)):
            return None
        if "run_id" in state and not all(type(state[k]) is int and state[k] > 0 for k in RUN_FIELDS):
            return None
        if type(state["version"]) is not int or state["version"] != 1 or not SHA.fullmatch(state["head"]):
            return None
        if not all(isinstance(state[k], str) and state[k].strip() for k in ("reviewer", "model")):
            return None
        counts = [state[k + "_count"] for k in ("critical", "important", "suggestion")]
        if any(type(n) is not int or n < 0 for n in counts):
            return None
        blocking = any(counts[:2])
        valid = {"APPROVE": not any(counts), "COMMENT": not blocking, "REQUEST_CHANGES": blocking}
        return state if valid.get(state["conclusion"]) else None
    except (TypeError, ValueError, RecursionError):
        return None


def timestamp(value):
    parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if parsed.tzinfo is None:
        raise ValueError("缺少时间戳时区")
    return parsed


def pending_comments(repo, number, head, sequence):
    comments = []
    for page in pages(f"repos/{repo}/issues/{number}/comments?per_page=100"):
        if not isinstance(page, list):
            raise ValueError("无效的评论列表")
        comments.extend(page)

    # Scan all comments, not just those created during this CI attempt.
    found = False
    newest = None
    pending = {}
    for comment in comments:
        state = review_state(comment)
        if state and state["head"] == head:
            found = True
            if "run_id" in state:
                order = tuple(state[k] for k in RUN_FIELDS)
                newest = max(newest, order) if newest else order
            if state["conclusion"] != "APPROVE":
                changed = max(timestamp(comment[k]) for k in ("created_at", "updated_at"))
                pending[positive(comment["id"])] = (changed, state["conclusion"])
    if not found:
        return ["当前 head 尚无有效的自动审查评论"]

    if newest is not None and newest != sequence:
        return ["审查评论与最新 CI 运行或重试次数不匹配，请核对审查结果"]

    # A quoted command, a reaction or an edit to a pre-existing reply is not an ack.
    writers = {}
    for comment in comments:
        user = comment["user"] or {}
        if user.get("type") != "User":
            continue
        first = (comment["body"] or "").partition("\n")[0].rstrip()
        match = re.fullmatch(rf"/ack-review ([1-9][0-9]{{0,19}}) {head}", first)
        if not match:
            continue
        target = int(match[1])
        if target not in pending or timestamp(comment["created_at"]) <= pending[target][0]:
            continue
        login = user["login"]
        if not re.fullmatch(r"[A-Za-z0-9_-]+", login):
            continue
        if login not in writers:
            permission = gh("api", f"repos/{repo}/collaborators/{login}/permission")["permission"]
            writers[login] = permission in ("write", "maintain", "admin")
        if writers[login]:
            del pending[target]
    return [f"{conclusion} #issuecomment-{cid}，待处理或确认：/ack-review {cid} {head}"
            for cid, (_, conclusion) in pending.items()]


def pending_threads(repo, number, head):
    owner, name = repo.split("/")
    results = pages("graphql", "-f", f"query={THREADS}", "-f", f"owner={owner}",
                    "-f", f"repo={name}", "-F", f"number={number}")
    pending = []
    for i, page in enumerate(results):
        if page.get("errors"):
            raise ValueError("GraphQL 返回错误，无法确认审查线程")
        pr = page["data"]["repository"]["pullRequest"]
        if pr["headRefOid"] != head:
            raise ValueError("检查线程时 PR head 已变化，请重新检查")
        threads = pr["reviewThreads"]
        if (threads["pageInfo"]["hasNextPage"] is not (i + 1 < len(results))
                or not isinstance(threads["nodes"], list)):
            raise ValueError("审查线程分页不完整")
        for thread in threads["nodes"]:
            if type(thread["isResolved"]) is not bool:
                raise ValueError("无效的线程状态")
            if not thread["isResolved"]:
                comments = thread["comments"]["nodes"]
                link = comments[0]["url"] if comments else thread["id"]
                pending.append(f"未解决的审查线程：{link!r}")
    return pending


def check(args):
    repo = args.repo or gh("repo", "view", "--json", "nameWithOwner")["nameWithOwner"]
    if not re.fullmatch(r"[\w-]+/[\w.-]+", repo, re.ASCII) or repo.split("/")[1] in (".", ".."):
        raise ValueError("请使用 OWNER/REPO 格式")
    number = positive(args.pr if args.pr is not None else gh("pr", "view", "--json", "number")["number"])
    workflow = args.workflow or default_workflow(repo)
    deadline = time.monotonic() + args.timeout
    pinned = None
    while True:
        head = head_sha(repo, number)
        if pinned and head != pinned:
            print("PR head 已变化，请重新检查")
            return CI_PENDING
        if args.expected_sha and head != args.expected_sha:
            status, message = CI_PENDING, f"远端 head {head} 尚不匹配预期 {args.expected_sha}"
        else:
            if not pinned:
                pinned = head
                print(f"{repo} #{number} @ {head}", flush=True)
            status, message, sequence = latest_ci(repo, number, workflow, head)
            if status != CI_PENDING:
                pending = pending_comments(repo, number, head, sequence) + pending_threads(repo, number, head)
                # A newer run or rerun can appear while the reviews are being read.
                if latest_ci(repo, number, workflow, head) != (status, message, sequence):
                    status, message = CI_PENDING, "CI 状态已变化，需要重新检查"
                elif head_sha(repo, number) != head:
                    print("PR head 已变化，请重新检查")
                    return CI_PENDING
                else:
                    print(message)
                    for item in pending:
                        print(item)
                    if not status and not pending:
                        print("检查通过")
                    return status or (REVIEW_PENDING if pending else 0)
        print(message, flush=True)
        remaining = deadline - time.monotonic()
        if not args.wait or remaining <= 0:
            return CI_PENDING
        time.sleep(min(args.interval, remaining))


def main(argv=None):
    parser = argparse.ArgumentParser(description="只读检查 PR 的 CI、自动审查评论和未解决线程")
    parser.add_argument("pr", nargs="?", type=int, help="PR 编号，默认使用当前分支")
    parser.add_argument("-R", "--repo", help="指定 OWNER/REPO，需同时提供 PR 编号")
    parser.add_argument("--workflow", help="CI 工作流文件名或 ID（默认按目标仓库是否为模板选择）")
    parser.add_argument("--expected-sha", help="预期的完整 PR head SHA")
    parser.add_argument("--wait", "--wait-ci", action="store_true", help="等待预期 head 和最新 CI 完成")
    parser.add_argument("--timeout", type=int, default=1800, help="轮询时限（秒，默认 1800）")
    parser.add_argument("--interval", type=int, default=15, help="轮询间隔（秒，默认 15）")
    args = parser.parse_args(argv)
    if args.repo is not None and args.pr is None:
        parser.error("指定仓库时请提供 PR 编号")
    if args.expected_sha is not None and not SHA.fullmatch(args.expected_sha):
        parser.error("--expected-sha 需要 40 位小写十六进制 SHA")
    if args.workflow is not None and not re.fullmatch(r"[\w.-]+\.ya?ml|[0-9]+", args.workflow, re.ASCII):
        parser.error("--workflow 需要工作流文件名或 ID")
    if args.interval < 1 or args.timeout < 0:
        parser.error("--interval 必须为正，--timeout 不能为负")
    try:
        return check(args)
    except (OSError, subprocess.TimeoutExpired, ValueError, LookupError, TypeError,
            AttributeError, RecursionError) as exc:
        print(f"无法确认检查结果：{exc}", file=sys.stderr)
        return ERROR


if __name__ == "__main__":
    sys.exit(main())
