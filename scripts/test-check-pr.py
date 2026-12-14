#!/usr/bin/env python3
"""Offline CLI tests: intercept every gh invocation at the process boundary."""

import base64
import contextlib
import importlib.util
import io
import json
from pathlib import Path
import subprocess
import sys
import unittest
from unittest.mock import patch

sys.dont_write_bytecode = True
spec = importlib.util.spec_from_file_location("check_pr", Path(__file__).with_name("check-pr.py"))
check = importlib.util.module_from_spec(spec)
spec.loader.exec_module(check)

HEAD, OTHER = "a" * 40, "b" * 40
EARLY, EDIT, LATE = (f"2026-01-01T00:00:0{i}Z" for i in (1, 2, 3))
ACK = f"/ack-review 12 {HEAD}"


def review(cid=12, **overrides):
    state = dict(version=1, head=HEAD, conclusion="APPROVE", critical_count=0,
                 important_count=0, suggestion_count=0, reviewer="reviewer", model="model")
    state.update(overrides)
    raw = base64.b64encode(json.dumps(state).encode()).decode()
    return {"id": cid, "created_at": EARLY, "updated_at": EDIT,
            "user": {"login": "github-actions[bot]", "type": "Bot"},
            "performed_via_github_app": {"slug": "github-actions"},
            "body": f"review\n<!-- pr-review-state:v1:{raw} -->\n"}


def reply(body=ACK, created=LATE, kind="User"):
    return {"id": 44, "user": {"login": "writer", "type": kind},
            "body": body, "created_at": created, "updated_at": LATE}


def run(seq=10, **overrides):
    return dict({"id": 100 + seq, "run_number": seq, "run_attempt": 1,
                 "head_sha": HEAD, "event": "pull_request", "pull_requests": [{"number": 7}],
                 "status": "completed", "conclusion": "success"}, **overrides)


def ci(*groups):
    return [{"total_count": sum(map(len, groups)), "workflow_runs": group} for group in groups]


def threads(*resolved, more=False, head=HEAD):
    nodes = [{"id": "thread", "isResolved": value,
              "comments": {"nodes": [{"url": "https://example.invalid/review/1"}]}}
             for value in resolved]
    connection = {"nodes": nodes, "pageInfo": {"hasNextPage": more, "endCursor": "next"}}
    pr = {"headRefOid": head, "reviewThreads": connection}
    return {"data": {"repository": {"pullRequest": pr}}}


class LocalCheck(unittest.TestCase):
    def setUp(self):
        self.heads = [HEAD]
        self.runs = [ci([run()])]
        self.comments = [[review()]]
        self.threads = [threads()]
        self.permission = "write"
        self.permissions_read = 0
        self.ci_reads = 0
        self.repo_reads = 0
        self.template = False
        self.workflow = "ci.yml"
        self.fail = None
        self.clock = 0
        for mock in (patch.object(check.subprocess, "run", side_effect=self.fake_gh),
                     patch.object(check.time, "sleep", side_effect=self.sleep),
                     patch.object(check.time, "monotonic", side_effect=lambda: self.clock)):
            mock.start()
            self.addCleanup(mock.stop)

    def sleep(self, delay):
        self.clock += delay

    def fake_gh(self, cmd, **kwargs):
        self.assertEqual(cmd[0], "gh")
        self.assertNotIn("--method", cmd)
        self.assertFalse(kwargs.get("shell"))
        if cmd[1:] == ["repo", "view", "--json", "nameWithOwner"]:
            data = {"nameWithOwner": "team/repo"}
        elif cmd[1:] == ["pr", "view", "--json", "number"]:
            data = {"number": 7}
        else:
            self.assertEqual(cmd[1], "api")
            if self.fail and any(self.fail in arg for arg in cmd):
                return subprocess.CompletedProcess(cmd, 1, b'[]', b'sensitive')
            if cmd[2:] == ["repos/team/repo"]:
                self.repo_reads += 1
                data = {"is_template": self.template}
            elif cmd[2:] == ["repos/team/repo/pulls/7"]:
                data = {"head": {"sha": self.heads.pop(0) if len(self.heads) > 1 else self.heads[0]}}
            elif cmd[2:] == ["repos/team/repo/collaborators/writer/permission"]:
                self.permissions_read += 1
                data = {"permission": self.permission}
            else:
                self.assertEqual(cmd[2:4], ["--paginate", "--slurp"])
                if cmd[4] == "graphql":
                    self.assertIn("$endCursor", cmd[6])
                    self.assertIn("reviewThreads", cmd[6])
                    self.assertNotIn("mutation", cmd[6])
                    self.assertIn("number=7", cmd)
                    data = self.threads
                elif cmd[4:] == ["repos/team/repo/issues/7/comments?per_page=100"]:
                    data = self.comments
                else:
                    self.assertEqual(cmd[4:], [f"repos/team/repo/actions/workflows/{self.workflow}/runs"
                                              f"?event=pull_request&head_sha={HEAD}&per_page=100"])
                    self.ci_reads += 1
                    data = self.runs.pop(0) if len(self.runs) > 1 else self.runs[0]
        return subprocess.CompletedProcess(cmd, 0, json.dumps(data).encode(), b'')

    def expect(self, code, *args):
        stream = io.StringIO()
        with contextlib.redirect_stdout(stream), contextlib.redirect_stderr(stream):
            actual = check.main(list(args))
        self.assertEqual(actual, code, stream.getvalue())
        return stream.getvalue()

    def test_success(self):
        self.assertIn(HEAD, self.expect(0, "7", "-R", "team/repo"))
        self.assertEqual(self.ci_reads, 2)

    def test_auto_workflow(self):
        self.template, self.workflow = True, "template-ci.yml"
        self.expect(0, "7", "-R", "team/repo")
        self.assertEqual(self.repo_reads, 1)
        self.template, self.workflow = False, "ci.yml"
        self.expect(0)
        self.assertEqual(self.repo_reads, 2)
        self.template = "false"
        self.expect(2)
        self.assertEqual(self.ci_reads, 4)

    def test_explicit_workflow_does_not_need_metadata(self):
        self.template = True
        for self.workflow in ("ci.yml", "custom.yaml", "123"):
            self.expect(0, "--workflow", self.workflow)
        self.assertEqual(self.repo_reads, 0)

    def test_versioned_comments_track_latest_ci(self):
        current = dict(run_number=10, run_id=110, run_attempt=2)
        self.runs = [ci([run(9, run_attempt=5)], [run(10, run_attempt=2)])]
        for fields in (dict(run_number=9, run_id=109, run_attempt=5),
                       dict(current, run_attempt=1), dict(current, run_id=111),
                       dict(current, run_attempt=3)):
            self.comments = [[review(**fields)]]
            self.assertIn("不匹配", self.expect(3))
        self.comments = [[review(**current)]]
        self.expect(0)
        self.comments = [[review(**current, conclusion="REQUEST_CHANGES", important_count=1)]]
        self.assertIn(ACK, self.expect(3))
        self.comments.append([reply()])
        self.expect(0)

    def test_invalid_run_metadata(self):
        for fields in (dict(run_number=1), dict(run_id=110, run_number=10),
                       dict(run_number=10, run_id=110, run_attempt=True),
                       dict(run_number=10, run_id=110, run_attempt=0)):
            self.comments = [[review(**fields)]]
            self.assertIn("尚无", self.expect(3))

    def test_missing_and_wrong_runs(self):
        for group in ([], [run(head_sha=OTHER), run(event="push"), run(pull_requests=[]),
                           run(pull_requests=[{"number": 8}])]):
            self.runs = [ci(group)]
            self.expect(4)

    def test_latest_across_pages_and_reruns(self):
        self.runs = [ci([run(8, run_attempt=5), run(10)], [run(10, run_attempt=2, conclusion="failure")])]
        self.assertIn("attempt 2", self.expect(1))
        self.runs = [ci([run(9, run_attempt=7, conclusion="failure")], [run(10)])]
        self.expect(0)

    def test_wait_for_remote_then_run_then_rerun(self):
        self.heads = [OTHER, HEAD]
        self.runs = [ci([]), ci([run(), run(run_attempt=2, status="queued", conclusion=None)]),
                     ci([run(run_attempt=2)])]
        self.expect(0, "--expected-sha", HEAD, "--wait", "--interval", "1")
        self.assertEqual(self.clock, 3)

    def test_no_run_times_out(self):
        self.runs = [ci([])]
        self.expect(4, "--wait", "--timeout", "3")
        self.assertEqual(self.clock, 3)

    def test_stale_remote_never_uses_old_green(self):
        self.heads = [OTHER]
        self.expect(4, "--expected-sha", HEAD)
        self.assertEqual(self.ci_reads, 0)

    def test_head_moves_during_wait_or_final_read(self):
        self.heads = [HEAD, OTHER]
        self.runs = [ci([run(status="in_progress")])]
        self.expect(4, "--wait")
        self.heads = [HEAD, OTHER]
        self.runs = [ci([run()])]
        self.expect(4)

    def test_run_changes_during_review(self):
        self.runs = [ci([run()]), ci([run(run_attempt=2)])]
        self.expect(4)

    def test_ci_failure_precedes_findings(self):
        self.runs = [ci([run(conclusion="cancelled")])]
        self.comments = [[review(conclusion="REQUEST_CHANGES", important_count=1)]]
        self.assertIn("REQUEST_CHANGES", self.expect(1))

    def test_trust_and_terminal_marker(self):
        good = review()
        for patch_data in ({"user": {"login": "other", "type": "Bot"}},
                           {"user": {"login": "github-actions[bot]", "type": "User"}},
                           {"performed_via_github_app": None},
                           {"performed_via_github_app": {"slug": "other"}},
                           {"body": good["body"] + "text"},
                           {"body": "<!-- pr-review-state:v1:!!!! -->"},
                           {"body": "<!-- pr-review-state:v1:YQ== -->"}):
            self.comments = [[dict(good, **patch_data)]]
            self.expect(3)
        self.comments = [[dict(good, body=review(conclusion="COMMENT")["body"] + good["body"])]]
        self.expect(0)

    def test_invalid_state_and_old_head_cannot_approve(self):
        for patch_data in (dict(version=True), dict(version=2), dict(critical_count=False),
                           dict(important_count=-1), dict(important_count=1), dict(suggestion_count=1),
                           dict(head=OTHER), dict(model=" "), dict(reviewer=None), dict(extra=True),
                           dict(conclusion="REQUEST_CHANGES"), dict(conclusion="IGNORED")):
            self.comments = [[review(**patch_data)]]
            self.assertIn("尚无", self.expect(3))

    def test_all_current_issues_even_before_new_approval(self):
        self.comments = [[review(conclusion="COMMENT"), review(13, head=OTHER, conclusion="COMMENT")],
                         [review(14, conclusion="REQUEST_CHANGES", critical_count=1), review(15)]]
        text = self.expect(3)
        self.assertIn(ACK, text)
        self.assertIn("#issuecomment-14", text)
        self.assertNotIn("#issuecomment-13", text)
        self.comments[-1].append(reply())
        self.assertNotIn(ACK, self.expect(3))

    def test_ack_must_be_explicit_and_newer_than_edit(self):
        for invalid in (reply(created=EARLY), reply(created=EDIT), reply(kind="Bot"),
                        reply("> " + ACK), reply("ok"), reply(ACK.replace(HEAD, OTHER)),
                        reply(ACK.replace("12", "13")), reply(ACK + " maybe")):
            self.comments = [[review(conclusion="COMMENT"), invalid]]
            self.expect(3)
        self.assertEqual(self.permissions_read, 0)

    def test_ack_permissions_and_pagination(self):
        self.comments = [[review(conclusion="COMMENT")], [reply(ACK + "\nReason")]]
        for self.permission in ("none", "read", "triage"):
            self.expect(3)
        for self.permission in ("write", "maintain", "admin"):
            self.expect(0)

    def test_unresolved_threads_are_independent(self):
        self.comments = [[review(conclusion="COMMENT"), reply()]]
        self.threads = [threads(True, more=True), threads(False)]
        self.assertIn("https://example.invalid/review/1", self.expect(3))

    def test_partial_responses_never_pass(self):
        for result in ([], [threads(more=True)], [dict(threads(), errors=[{}])], [threads(head=OTHER)]):
            self.threads = result
            self.expect(2)
        self.threads = [threads()]
        self.runs = [[{"total_count": 2, "workflow_runs": [run()]}]]
        self.expect(2)

    def test_gh_errors_never_pass(self):
        self.comments = [[review(conclusion="COMMENT"), reply()]]
        for self.fail in ("pulls/", "workflows/", "comments?", "permission", "graphql"):
            self.assertNotIn("sensitive", self.expect(2))


if __name__ == "__main__":
    unittest.main()
