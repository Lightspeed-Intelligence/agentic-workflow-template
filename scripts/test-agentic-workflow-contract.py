#!/usr/bin/env python3
"""Offline contract tests for Claude-primary agentic workflows."""

from __future__ import annotations

import json
import hashlib
import os
import re
import shutil
import subprocess
import tempfile
import tomllib
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
WORKFLOWS = {
    name: ROOT / f".github/workflows/{name}.yml"
    for name in ("question", "issue-dispatch", "implement", "update-llmdoc")
}
ACTION = ROOT / ".github/actions/run-agent/action.yml"
SCRIPTS = ROOT / ".github/scripts/agentic"
CALLER = ROOT / ".github/workflows/ci.yml"
TEMPLATE_CI = ROOT / ".github/workflows/template-ci.yml"
TEMPLATE_CLEANUP = ROOT / ".github/workflows/template-cleanup.yml"
TEMPLATE_CLEANUP_SCRIPT = ROOT / ".github/template/cleanup.sh"


def run(
    args: list[str],
    *,
    cwd: Path | None = None,
    env: dict[str, str] | None = None,
    input_text: str | None = None,
    check: bool = True,
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        args,
        cwd=cwd,
        env=env,
        input=input_text,
        text=True,
        capture_output=True,
        check=check,
    )


def git(repo: Path, *args: str) -> str:
    return run(["git", *args], cwd=repo).stdout.strip()


def job_block(workflow: str, job: str) -> str:
    match = re.search(rf"^  {re.escape(job)}:\n(.*?)(?=^  [A-Za-z0-9_-]+:|\Z)", workflow, re.M | re.S)
    assert match, f"job {job} not found"
    return match.group(0)


def embedded_run_blocks(text: str) -> list[str]:
    lines = text.splitlines()
    blocks: list[str] = []
    for index, line in enumerate(lines):
        if line.lstrip() != "run: |":
            continue
        indent = len(line) - len(line.lstrip())
        body: list[str] = []
        for candidate in lines[index + 1 :]:
            candidate_indent = len(candidate) - len(candidate.lstrip())
            if candidate.strip() and candidate_indent <= indent:
                break
            body.append(candidate[indent + 2 :] if candidate else "")
        blocks.append("\n".join(body))
    return blocks


def test_embedded_shell() -> None:
    paths = [*WORKFLOWS.values(), ACTION, TEMPLATE_CI, TEMPLATE_CLEANUP]
    for path in paths:
        for script in embedded_run_blocks(path.read_text()):
            sanitized = re.sub(r"\$\{\{[^\n]*?\}\}", "EXPRESSION", script)
            result = run(["bash", "-n"], input_text=sanitized, check=False)
            assert result.returncode == 0, f"{path}: {result.stderr}"
    for path in [*SCRIPTS.glob("*.sh"), TEMPLATE_CLEANUP_SCRIPT]:
        run(["bash", "-n", str(path)])


def test_retired_llmdoc_schedule() -> None:
    workflow = WORKFLOWS["update-llmdoc"].read_text()
    # A skipped preparation normally skips its dependents. The publisher and notifier
    # use always() to report real failures, so they must distinguish a skipped run.
    gates = {
        "prepare": "github.event_name != 'schedule' || github.repository_owner != 'Lightspeed-Intelligence'",
        "update": "always() && needs.prepare.result != 'skipped'",
        "notify": "always() && needs.update.result != 'skipped' && inputs.use_feishu_notify",
    }
    for name, condition in gates.items():
        assert f"    if: {condition}" in job_block(workflow, name).splitlines()
    assert "needs.prepare.result == 'success'" in job_block(workflow, "codex_candidate")


def test_final_job_names() -> None:
    expected = {
        "question": "answer",
        "issue-dispatch": "dispatch",
        "implement": "implement",
        "update-llmdoc": "update",
    }
    for workflow_name, final_job in expected.items():
        text = WORKFLOWS[workflow_name].read_text()
        block = job_block(text, final_job)
        assert re.search(rf"^    name: {re.escape(final_job)}$", block, re.M)
        assert "uses: ./runtime/.github/actions/run-agent" not in block


def test_provider_and_permission_boundaries() -> None:
    contract_job = job_block(TEMPLATE_CI.read_text(), "pr-review-contract")
    assert "fetch-depth: 0" in contract_job
    for caller in (CALLER.read_text(), TEMPLATE_CI.read_text()):
        assert "id-token: write" not in caller
        assert caller.count("OPENAI_API_KEY: ${{ secrets.OPENAI_API_KEY }}") == 4
        assert caller.count("OPENAI_BASE_URL: ${{ secrets.OPENAI_BASE_URL }}") == 4

    final_jobs = {
        "question": "answer",
        "issue-dispatch": "dispatch",
        "implement": "implement",
        "update-llmdoc": "update",
    }
    for name, path in WORKFLOWS.items():
        text = path.read_text()
        assert re.search(r"^      OPENAI_API_KEY:\n        required: false$", text, re.M)
        assert re.search(r"^      OPENAI_BASE_URL:\n        required: false$", text, re.M)
        assert text.count("uses: ./runtime/.github/actions/run-agent") == 2
        assert text.count("api_key: ${{ secrets.OPENAI_API_KEY || secrets.ANTHROPIC_API_KEY }}") == 1
        assert text.count("base_url: ${{ secrets.OPENAI_BASE_URL || secrets.ANTHROPIC_BASE_URL }}") == 1
        assert text.count("api_key: ${{ secrets.ANTHROPIC_API_KEY }}") == 1
        assert text.count("model: claude-opus-5-5") == 1
        assert text.count("model: gpt-6.3-astra") == 1
        assert "gpt-5.6-sol" not in text
        assert "gpt-6-sol" not in text
        assert "gpt-6.1-sol" not in text
        assert not re.search(r"claude-opus-5(?![-.\w])", text)
        assert "fable-5" not in text.lower()
        assert "github_token:" not in text
        assert "id-token:" not in text

        publisher = job_block(text, final_jobs[name])
        assert "OPENAI_API_KEY" not in publisher
        assert "ANTHROPIC_API_KEY" not in publisher
        for match in re.finditer(r"^  ([A-Za-z0-9_-]+):\n", text, re.M):
            job = match.group(1)
            block = job_block(text, job)
            if "uses: ./runtime/.github/actions/run-agent" in block:
                assert "contents: read" in block
                assert "contents: write" not in block
                assert "issues: write" not in block
                assert "pull-requests: write" not in block

    assert "issues: write" in job_block(WORKFLOWS["question"].read_text(), "answer")
    dispatch = job_block(WORKFLOWS["issue-dispatch"].read_text(), "dispatch")
    assert "issues: write" in dispatch
    assert "contents: write" not in dispatch
    for name, final in (("implement", "implement"), ("update-llmdoc", "update")):
        publisher = job_block(WORKFLOWS[name].read_text(), final)
        assert "contents: write" in publisher
        assert "pull-requests: write" in publisher
    assert WORKFLOWS["update-llmdoc"].read_text().count("submodules: recursive") == 5

    action = ACTION.read_text()
    install_block = action.split("    - name: Install pinned agent CLI without model credentials", 1)[1]
    install_block = install_block.split("    - name: Run pinned agent CLI", 1)[0]
    assert "inputs.api_key" not in install_block
    assert "API_KEY" not in install_block
    assert "--ignore-scripts --no-audit --no-fund" in install_block

    # pr-review 内联安装同一对 CLI；只升级其中一处会让主链路与 fallback 跑在不同版本上。
    pr_review = (ROOT / ".github/workflows/pr-review.yml").read_text()
    for package in ("@openai/codex", "@anthropic-ai/claude-code"):
        versions = set(re.findall(rf"{re.escape(package)}@([0-9][0-9A-Za-z.+-]*)", action + pr_review))
        assert len(versions) == 1, (package, versions)
    for install_dir in set(re.findall(r"\$RUNNER_TEMP/((?:codex|claude-code)-[0-9][0-9.]*)", action + pr_review)):
        name, version = install_dir.rsplit("-", 1)
        package = "@openai/codex" if name == "codex" else "@anthropic-ai/claude-code"
        assert f"{package}@{version}" in action, install_dir


def test_fallback_and_artifact_flow() -> None:
    routes = {
        "question": ("answer", "answer"),
        "issue-dispatch": ("analyze", "dispatch"),
        "implement": ("candidate", "implement"),
        "update-llmdoc": ("candidate", "update"),
    }
    for name, (role, final) in routes.items():
        text = WORKFLOWS[name].read_text()
        primary, fallback = f"claude_{role}", f"codex_{role}"
        publisher = job_block(text, final)
        assert text.index(f"  {primary}:") < text.index(f"  {fallback}:") < text.index(f"  {final}:")
        assert "    needs: prepare\n" in job_block(text, primary)
        failed = f"needs.{primary}.outputs.ready != 'true'"
        deps = f"prepare, {primary}"
        if role == "candidate":
            failed = f"({failed} || needs.validate_claude.outputs.ready != 'true')"
            deps += ", validate_claude"
            assert "validated-candidate" in publisher and "publish-change.sh" in publisher
            assert "candidate-codex" not in publisher and "candidate-claude" not in publisher
        else:
            assert '.result_status == "COMPLETE"' in publisher
        backup = job_block(text, fallback)
        assert f"    needs: [{deps}]\n" in backup
        assert (f"    if: always() && !cancelled() && needs.prepare.result == 'success' && {failed}"
            f" && needs.{primary}.outputs.setup_outcome != 'failure'"
            f" && (!inputs.fail_on_setup_error || inputs.setup_script == '' || needs.{primary}.outputs.setup_outcome == 'success')\n") in backup

        for provider, model in (("codex", "gpt-6.3-astra"), ("claude", "claude-opus-5-5")):
            job = f"{provider}_{role}"
            agent = job_block(text, job)
            assert f"provider: {provider}\n          model: {model}\n" in agent
            assert f"            {provider} {model} {name}\n" in agent
            invocation = agent.split("uses: ./runtime/.github/actions/run-agent", 1)[1].split("      - name:", 1)[0]
            assert ("secrets.OPENAI_API_KEY" in invocation) == (provider == "codex")
            assert ("secrets.OPENAI_BASE_URL" in invocation) == (provider == "codex")
            condition = f"needs.{job}.outputs.ready == 'true'"
            producer = agent
            kind = "result"
            if role == "candidate":
                producer = job_block(text, f"validate_{provider}")
                assert f"    needs: [prepare, {job}]\n" in producer
                assert f"name: {name}-candidate-{provider}\n" in agent
                assert f"name: {name}-candidate-{provider}\n" in producer
                condition += f" && needs.validate_{provider}.outputs.ready == 'true'"
                kind = "validated"
            if provider == "codex":
                condition = f"{failed} && {condition}"
            artifact = f"name: {name}-{kind}-{provider}\n"
            assert artifact in producer
            downloads = [step for step in publisher.split("      - name: ") if artifact in step]
            assert len(downloads) == 1 and f"        if: {condition}\n" in downloads[0], (name, provider)


def test_issue_dispatch_is_analysis_only() -> None:
    workflow = WORKFLOWS["issue-dispatch"].read_text()
    skill = (ROOT / ".claude/skills/bug-analyze/SKILL.md").read_text()
    assert "contents: write" not in workflow
    assert "pull-requests: write" not in workflow
    assert "auto_fix_eligible" in workflow
    assert "不得编辑文件、提交、push" in skill
    assert "简单 Bug 可直接创建 PR 修复" not in skill
    assert "自动修复分支" not in skill


def test_issue_comment_markers_are_authenticated() -> None:
    sources = [
        WORKFLOWS["question"].read_text(),
        WORKFLOWS["issue-dispatch"].read_text(),
        (SCRIPTS / "publish-change.sh").read_text(),
    ]
    for source in sources:
        assert '.user.login == \\"github-actions[bot]\\"' in source
        assert '.performed_via_github_app.slug == \\"github-actions\\"' in source
    implement = WORKFLOWS["implement"].read_text()
    publisher = (SCRIPTS / "publish-change.sh").read_text()
    assert "COMMENT_TOKEN: ${{ github.token }}" in implement
    assert 'GH_TOKEN="$COMMENT_TOKEN" gh issue comment' in publisher


def test_answer_normalizers() -> None:
    normalizer = SCRIPTS / "normalize-answer-result.sh"
    with tempfile.TemporaryDirectory(prefix="answer-normalizer-") as tmp_name:
        root = Path(tmp_name)

        def accepts(value: dict[str, object], mode: str) -> bool:
            source = root / "source.json"
            output = root / "output.json"
            source.write_text(json.dumps(value))
            return run([
                str(normalizer), str(source), str(output), "codex", "gpt-6.3-astra", mode,
            ], check=False).returncode == 0

        common = {
            "description": "complete",
            "result_status": "COMPLETE",
            "comment_body": "body",
        }
        assert accepts(common, "question")
        assert not accepts(common | {"extra": True}, "question")

        dispatch = common | {
            "issue_type": "bug",
            "severity": "high",
            "cost": "n/a",
            "auto_fix_eligible": False,
        }
        assert accepts(dispatch, "issue-dispatch")
        assert not accepts(common, "issue-dispatch")
        assert not accepts(dispatch | {"auto_fix_eligible": "false"}, "issue-dispatch")
        assert not accepts(dispatch | {"extra": True}, "issue-dispatch")


def test_untrusted_text_is_not_shell_source() -> None:
    forbidden = (
        "${{ github.event.issue.title }}",
        "${{ github.event.issue.body }}",
        "${{ github.event.comment.body }}",
    )
    for path in WORKFLOWS.values():
        for block in embedded_run_blocks(path.read_text()):
            assert not any(value in block for value in forbidden), (path, block)


def init_repo(path: Path) -> str:
    path.mkdir()
    run(["git", "init", "-q", "-b", "main"], cwd=path)
    git(path, "config", "user.name", "Contract Test")
    git(path, "config", "user.email", "contract@example.invalid")
    git(path, "config", "commit.gpgsign", "false")
    (path / "file.txt").write_text("base\n")
    git(path, "add", "file.txt")
    git(path, "commit", "-q", "-m", "base")
    return git(path, "rev-parse", "HEAD")


def change_result(outcome: str = "READY") -> dict[str, object]:
    return {
        "description": "candidate ready",
        "outcome": outcome,
        "commit_message": "fix: contract fixture",
        "pr_title": "Fix contract fixture",
        "pr_body": "Fixture body",
        "comment_body": "Fixture comment",
    }


def test_change_artifact_scripts() -> None:
    package = SCRIPTS / "package-change-result.sh"
    validate = SCRIPTS / "validate-change-artifact.sh"
    with tempfile.TemporaryDirectory(prefix="agentic-contract-") as tmp_name:
        root = Path(tmp_name)
        repo = root / "repo"
        runner_temp = root / "runner"
        runner_temp.mkdir()
        base = init_repo(repo)
        (repo / "file.txt").write_text("base\nchange\n")
        raw = root / "result.json"
        raw.write_text(json.dumps(change_result()))
        artifact = root / "artifact"
        run([
            str(package), str(raw), str(repo), str(artifact), base,
            "codex", "gpt-6.3-astra", "implement",
        ])
        git(repo, "reset", "-q", "--hard", base)
        env = os.environ.copy()
        env["RUNNER_TEMP"] = str(runner_temp)
        run([str(validate), str(artifact), str(repo), "implement"], env=env)
        manifest = json.loads((artifact / "manifest.json").read_text())
        assert manifest["base_sha"] == base
        assert manifest["outcome"] == "READY"
        assert manifest["changed_files"] == ["file.txt"]

        no_change_repo = root / "no-change"
        no_change_base = init_repo(no_change_repo)
        no_change_raw = root / "no-change.json"
        no_change_raw.write_text(json.dumps(change_result("NO_CHANGES")))
        no_change_artifact = root / "no-change-artifact"
        run([
            str(package), str(no_change_raw), str(no_change_repo), str(no_change_artifact),
            no_change_base, "claude", "claude-opus-5-5", "implement",
        ])
        run([str(validate), str(no_change_artifact), str(no_change_repo), "implement"], env=env)
        assert not (no_change_artifact / "candidate.bundle").exists()

        dirty_no_change_repo = root / "dirty-no-change"
        dirty_no_change_base = init_repo(dirty_no_change_repo)
        (dirty_no_change_repo / "file.txt").write_text("dirty tracked\n")
        dirty_no_change_raw = root / "dirty-no-change.json"
        dirty_no_change_raw.write_text(json.dumps(change_result("NO_CHANGES")))
        assert run([
            str(package), str(dirty_no_change_raw), str(dirty_no_change_repo),
            str(root / "dirty-no-change-artifact"), dirty_no_change_base,
            "codex", "gpt-6.3-astra", "implement",
        ], check=False).returncode != 0

        git(dirty_no_change_repo, "reset", "-q", "--hard", dirty_no_change_base)
        (dirty_no_change_repo / "untracked.txt").write_text("dirty untracked\n")
        assert run([
            str(package), str(dirty_no_change_raw), str(dirty_no_change_repo),
            str(root / "untracked-no-change-artifact"), dirty_no_change_base,
            "codex", "gpt-6.3-astra", "implement",
        ], check=False).returncode != 0

        docs_repo = root / "docs-repo"
        docs_base = init_repo(docs_repo)
        (docs_repo / "file.txt").write_text("invalid docs update\n")
        docs_raw = root / "docs.json"
        docs_raw.write_text(json.dumps(change_result()))
        rejected = run([
            str(package), str(docs_raw), str(docs_repo), str(root / "docs-artifact"),
            docs_base, "codex", "gpt-6.3-astra", "update-llmdoc",
        ], check=False)
        assert rejected.returncode != 0

        subrepo = root / "subrepo"
        init_repo(subrepo)

        add_repo = root / "gitlink-add"
        add_base = init_repo(add_repo)
        run([
            "git", "-c", "protocol.file.allow=always", "submodule", "add", str(subrepo), "module",
        ], cwd=add_repo)
        add_raw = root / "gitlink-add.json"
        add_raw.write_text(json.dumps(change_result()))
        add_artifact = root / "gitlink-add-artifact"
        run([
            str(package), str(add_raw), str(add_repo), str(add_artifact), add_base,
            "codex", "gpt-6.3-astra", "implement",
        ])
        assert json.loads((add_artifact / "manifest.json").read_text())["outcome"] == "BLOCKED"
        assert not (add_artifact / "candidate.bundle").exists()

        gitlink_repo = root / "gitlink-existing"
        init_repo(gitlink_repo)
        run([
            "git", "-c", "protocol.file.allow=always", "submodule", "add", str(subrepo), "module",
        ], cwd=gitlink_repo)
        git(gitlink_repo, "commit", "-q", "-am", "add gitlink")
        gitlink_base = git(gitlink_repo, "rev-parse", "HEAD")

        git(gitlink_repo / "module", "config", "user.name", "Contract Test")
        git(gitlink_repo / "module", "config", "user.email", "contract@example.invalid")
        git(gitlink_repo / "module", "config", "commit.gpgsign", "false")

        (gitlink_repo / "module/file.txt").write_text("base\ndirty\n")
        dirty_submodule_no_change = root / "dirty-submodule-no-change.json"
        dirty_submodule_no_change.write_text(json.dumps(change_result("NO_CHANGES")))
        assert run([
            str(package), str(dirty_submodule_no_change), str(gitlink_repo),
            str(root / "dirty-submodule-no-change-artifact"), gitlink_base,
            "codex", "gpt-6.3-astra", "implement",
        ], check=False).returncode != 0

        (gitlink_repo / "file.txt").write_text("base\ntop-level\n")
        dirty_raw = root / "gitlink-dirty.json"
        dirty_raw.write_text(json.dumps(change_result()))
        dirty_artifact = root / "gitlink-dirty-artifact"
        run([
            str(package), str(dirty_raw), str(gitlink_repo), str(dirty_artifact), gitlink_base,
            "codex", "gpt-6.3-astra", "implement",
        ])
        assert json.loads((dirty_artifact / "manifest.json").read_text())["outcome"] == "BLOCKED"
        assert not (dirty_artifact / "candidate.bundle").exists()

        git(gitlink_repo, "reset", "-q", "--hard", gitlink_base)
        git(gitlink_repo / "module", "reset", "-q", "--hard")
        (gitlink_repo / "module/file.txt").write_text("base\nchanged\n")
        git(gitlink_repo / "module", "commit", "-qam", "change submodule")
        modify_raw = root / "gitlink-modify.json"
        modify_raw.write_text(json.dumps(change_result()))
        modify_artifact = root / "gitlink-modify-artifact"
        run([
            str(package), str(modify_raw), str(gitlink_repo), str(modify_artifact), gitlink_base,
            "codex", "gpt-6.3-astra", "implement",
        ])
        assert json.loads((modify_artifact / "manifest.json").read_text())["outcome"] == "BLOCKED"

        git(gitlink_repo, "reset", "-q", "--hard", gitlink_base)
        git(gitlink_repo, "rm", "-q", "-f", "module")
        delete_raw = root / "gitlink-delete.json"
        delete_raw.write_text(json.dumps(change_result()))
        delete_artifact = root / "gitlink-delete-artifact"
        run([
            str(package), str(delete_raw), str(gitlink_repo), str(delete_artifact), gitlink_base,
            "codex", "gpt-6.3-astra", "implement",
        ])
        assert json.loads((delete_artifact / "manifest.json").read_text())["outcome"] == "BLOCKED"

        # Bypass the packager to prove the independent validator rejects a deletion bundle too.
        git(gitlink_repo, "reset", "-q", "--hard", gitlink_base)
        if (gitlink_repo / "module").exists():
            run(["git", "rm", "-q", "-f", "module"], cwd=gitlink_repo)
        else:
            git(gitlink_repo, "update-index", "--force-remove", "module")
        git(gitlink_repo, "commit", "-q", "-m", "delete gitlink")
        delete_candidate = git(gitlink_repo, "rev-parse", "HEAD")
        bypass = root / "gitlink-bypass"
        bypass.mkdir()
        run(["git", "bundle", "create", str(bypass / "candidate.bundle"), "HEAD", f"^{gitlink_base}"], cwd=gitlink_repo)
        bundle_sha = hashlib.sha256((bypass / "candidate.bundle").read_bytes()).hexdigest()
        changed_files = git(gitlink_repo, "diff", "--name-only", f"{gitlink_base}..{delete_candidate}").splitlines()
        bypass_result = change_result()
        bypass_result.update({"reviewer": "codex", "model": "gpt-6.3-astra"})
        (bypass / "result.json").write_text(json.dumps(bypass_result))
        (bypass / "manifest.json").write_text(json.dumps({
            "version": 1,
            "outcome": "READY",
            "base_sha": gitlink_base,
            "candidate_sha": delete_candidate,
            "bundle_sha256": bundle_sha,
            "changed_files": changed_files,
            "reviewer": "codex",
            "model": "gpt-6.3-astra",
        }))
        git(gitlink_repo, "reset", "-q", "--hard", gitlink_base)
        validator_rejected = run([
            str(validate), str(bypass), str(gitlink_repo), "implement",
        ], env=env, check=False)
        assert validator_rejected.returncode != 0

        detector = 'substr($1, 2) == "160000" || $2 == "160000"'
        assert detector in package.read_text()
        assert detector in validate.read_text()
        assert detector in (SCRIPTS / "publish-change.sh").read_text()


def test_closes_is_publisher_owned() -> None:
    skill = (ROOT / ".claude/skills/implement/SKILL.md").read_text()
    publisher = (SCRIPTS / "publish-change.sh").read_text()
    assert "publisher 会统一追加一次关闭语句" in skill
    assert "pr_body` 必须包含 `Closes" not in skill
    assert publisher.count("Closes #%s") == 1


def test_setup_hook_wiring() -> None:
    # 写代码链路必须用 change 模式，它会在准备脚本之后强制工作树洁净，避免准备产物
    # 被 package-change-result.sh 的 git add -A 静默打包进候选提交。
    expected_mode = {
        "question": "review",
        "issue-dispatch": "review",
        "implement": "change",
        "update-llmdoc": "change",
    }
    for name, path in WORKFLOWS.items():
        text = path.read_text()
        assert text.count("setup_script:\n        description:") == 1, name
        assert text.count("SETUP_SCRIPT: ${{ inputs.setup_script }}") == 2, name

        # 捕获到下一个步骤（或 job）边界，而不是到第一个空行：YAML 块标量允许内部空行，
        # `\n\n` 截断会让空行之后的内容逃过本函数的全部断言。
        steps = re.findall(
            r"      - name: Run repository setup script\n(.*?)"
            r"(?=^      - |^  [A-Za-z0-9_-]+:|\Z)",
            text, re.S | re.M,
        )
        assert len(steps) == 2, name

        # 步骤级切片看不到 job 级或 workflow 级 env：那里放一个 secret 同样会被 hook
        # 步骤继承。当前所有 workflow 都没有 env，直接断言其不存在。
        assert not re.search(r"^env:", text, re.M), name
        for job in re.findall(r"^  ([A-Za-z0-9_-]+):$", text, re.M):
            block = job_block(text, job)
            if "- name: Run repository setup script" not in block:
                continue
            header = block.split("    steps:", 1)[0]
            assert not re.search(r"^    env:", header, re.M), (name, job)
        for step in steps:
            # 准备脚本不得收到任何 secret：它能写 GITHUB_ENV，从而把凭据泄漏给持有
            # 模型密钥的后续步骤，破坏「Agent 进程不接收 GitHub/PAT 凭据」不变量。
            assert "secrets." not in step, (name, step)
            # 步骤级兜底必须挂在这个步骤上，而不是文件里任意位置。
            assert "timeout-minutes: ${{ fromJSON(steps.options.outputs.setup_step) }}" in step, name
            assert "SETUP_HOOK_TIMEOUT: ${{ inputs.setup_timeout_minutes }}m" in step, name
            # 断言完整参数序列。只查存在性时，把 SOURCE_DIR 与 REPO_DIR 换位、或给
            # PROMPT_FILE 换成不会被读取的路径，都能通过而语义已被改坏。
            assert re.search(
                r'bash runtime/\.github/scripts/agentic/run-setup-hook\.sh \\\n'
                r'\s+"\$SETUP_SCRIPT" \\\n'
                r'\s+"\$GITHUB_WORKSPACE/consumer" \\\n'
                r'\s+"\$GITHUB_WORKSPACE/consumer" \\\n'
                r'\s+"\$RUNNER_TEMP/prompt\.txt" \\\n'
                rf'\s+{expected_mode[name]}\s*$',
                step,
            ), (name, step)

        # 位置必须在任务输入冻结之后、Agent 启动之前。必须逐 job 切片后再比较位置：
        # 在整份 workflow 文本上用 str.index 只会命中主链路那一处，fallback job 的顺序
        # 实际不会被检查。
        primary, fallback = {
            "question": ("claude_answer", "codex_answer"),
            "issue-dispatch": ("claude_analyze", "codex_analyze"),
            "implement": ("claude_candidate", "codex_candidate"),
            "update-llmdoc": ("claude_candidate", "codex_candidate"),
        }[name]
        for job in (primary, fallback):
            block = job_block(text, job)
            agent_steps = re.findall(
                r"      - name: ((?:Answer|Analyze|Implement|Update llmdoc) with [^\n]+)", block,
            )
            assert agent_steps, (name, job)
            # 每个位置都独立从块首查找。若用 index(..., contract_at) 定位 hook，搜索起点
            # 就已经排除了「hook 在 Prepare 之前」这种要防的错误，断言将永远不会失败。
            contract_at = block.index("- name: Prepare")
            hook_at = block.index("- name: Run repository setup script")
            assert contract_at < hook_at, (name, job, "hook must run after inputs are frozen")
            for agent_step in agent_steps:
                agent_at = block.index(f"- name: {agent_step}")
                assert hook_at < agent_at, (name, job, agent_step)

    # 每个运行 hook 的 job 都必须检出脚本所在目录。少写或写错时 CI 仍然通过，但运行时
    # 找不到脚本：hook 步骤没有 continue-on-error，Agent job 会直接失败，非致命降级设计
    # 覆盖不到这种情况。
    for name, path in WORKFLOWS.items():
        text = path.read_text()
        hook_jobs = [
            job for job in re.findall(r"^  ([A-Za-z0-9_-]+):$", text, re.M)
            if "- name: Run repository setup script" in job_block(text, job)
        ]
        assert len(hook_jobs) == 2, (name, hook_jobs)
        for job in hook_jobs:
            block = job_block(text, job)
            assert "            .github/scripts/agentic\n" in block, (name, job)

    # 两条写代码链路的提示词都要引导 Agent 在无法验证时选择 BLOCKED，而不是推出未验证
    # 的改动。公开文档同时宣称 implement 与 update-llmdoc 都有这条指引，因此两者都断言。
    for name in ("implement", "update-llmdoc"):
        text = WORKFLOWS[name].read_text()
        assert text.count("倾向输出 BLOCKED") == 2, name

    # 步骤级 timeout-minutes 到期时 runner 直接杀掉进程树并判定步骤失败，脚本的降级分支
    # 不会执行。脚本必须自行用 timeout 限时，才能让超时变成可披露的非零退出码。
    hook = (SCRIPTS / "run-setup-hook.sh").read_text()
    assert "timeout --signal=TERM" in hook
    assert "-eq 124" in hook, "必须识别 GNU timeout 的超时退出码"


def extract_dedented(text: str, start: str, end: str) -> str:
    begin = text.index(start)
    block = text[begin:text.index(end, begin)]
    lines = block.splitlines()
    indent = min(len(line) - len(line.lstrip()) for line in lines if line.strip())
    return "\n".join(line[indent:] for line in lines)


def test_provider_endpoints() -> None:
    review = (ROOT / ".github/workflows/pr-review.yml").read_text()
    shared, = [b for b in embedded_run_blocks(ACTION.read_text()) if 'export CODEX_HOME=' in b]
    claude, = [b for b in embedded_run_blocks(review) if 'export ANTHROPIC_BASE_URL=' in b]
    codex, = [b for b in embedded_run_blocks(review) if 'export CODEX_HOME=' in b]
    # Actions logs the entire run block, even branches that never execute.
    for script in (shared, claude, codex):
        assert not re.search(r"https?://", script, re.I), "Model steps must not embed endpoint URLs"

    preflight = shared.split('case "$PROVIDER" in', 1)[0]
    for provider in ("claude", "codex"):
        if provider == "claude":
            start = shared.index("export ANTHROPIC_BASE_URL=")
            shared_setup = preflight + shared[start:shared.index("\n", start)]
            review_setup = claude.split("CLAUDE_WRAPPER=", 1)[0]
            output = "ANTHROPIC_BASE_URL"
        else:
            shared_setup = preflight + shared[shared.index("export CODEX_HOME="):shared.index('case "$CODEX_EFFORT"')]
            review_setup = codex.split('case "$CODEX_EFFORT"', 1)[0]
            output = "endpoint"
        for source, variable, setup in (("shared", "BASE_URL", shared_setup),
                                        ("review", "ANTHROPIC_BASE_URL" if provider == "claude" else "OPENAI_BASE_URL", review_setup)):
            with tempfile.TemporaryDirectory() as tmp:
                fixture = Path(tmp) / "fixture"
                fixture.write_text("{}")
                env = dict(PATH="/usr/bin:/bin", RUNNER_TEMP=tmp, PROVIDER=provider, API_KEY="fixture",
                           CONSUMER_WORKSPACE=tmp, PROMPT_FILE=str(fixture), SCHEMA_FILE=str(fixture),
                           RESULT_FILE=str(Path(tmp) / "result.json"))
                for value in (None, "", "  \t", "/", "https://gateway.invalid/service/", "https://gateway.invalid/v1/"):
                    args = env if value is None else {**env, variable: value}
                    script = setup + '\n[[ "$' + output + '" == "$EXPECTED" ]]'
                    expected = (value or "").rstrip("/")
                    if provider == "codex" and not expected.endswith("/v1"):
                        expected += "/v1"
                    result = run(["bash", "-eu", "-c", script], cwd=Path(tmp),
                                 env={**args, "EXPECTED": expected}, check=False)
                    if value and value.startswith("https://"):
                        assert result.returncode == 0, (source, provider)
                        assert value.rstrip("/") not in result.stdout + result.stderr
                    else:
                        assert result.returncode != 0 and "::error::Missing" in result.stdout, (source, provider)


def test_claude_failure_diagnostics() -> None:
    # CLI 失败原因（如网关的渠道限制）只在 stdout JSON 的 result 里，stderr 为空。两处调用都必须
    # 把它打印成恰好一行 workflow 命令：result 可能含不可信文本，未转义的 CR/LF 会另起一行伪造命令。
    workflow = (ROOT / ".github/workflows/pr-review.yml").read_text()
    snippets = {
        "run-agent": extract_dedented(
            ACTION.read_text(), "            set +e\n            (\n", "            jq -c '\n"
        ),
        "pr-review": extract_dedented(
            workflow,
            '          set +e\n          node "$CLAUDE_WRAPPER"',
            '          mkdir -p "$GITHUB_WORKSPACE/review-output"',
        ),
    }
    gateway_error = "API Error: 400 专用渠道限制: 接口仅可用于CC官方客户端"
    cases = {
        "gateway": (1, json.dumps({"is_error": True, "api_error_status": 400, "result": gateway_error}),
                    [gateway_error, "api_error_status=400"]),
        "injection": (1, json.dumps({"is_error": True, "result": "a 100%\n::warning::x\r\n::add-mask::y"}),
                      ["a 100%25%0A::warning::x%0D%0A::add-mask::y"]),
        "not-json": (1, "boom\n::error::x", ["CLI 输出不是 JSON：boom%0A::error::x"]),
        "empty": (1, "", ["CLI 未输出结果"]),
        "exit-zero-is-error": (0, json.dumps({"is_error": True, "result": "soft"}), ["（退出码 0）", "result=soft"]),
    }
    for name, snippet in snippets.items():
        for case, (code, output, expected) in [*cases.items(), ("success", (0, json.dumps({"is_error": False}), None))]:
            with tempfile.TemporaryDirectory() as temp:
                tmp = Path(temp)
                (tmp / "output").write_text(output)
                (tmp / "review-prompt.txt").write_text("prompt")
                fake = tmp / "node"
                fake.write_text(f"#!/usr/bin/env bash\ncat > /dev/null\ncat '{tmp}/output'\nexit {code}\n")
                fake.chmod(0o755)
                script = (
                    f"set -e\nCLAUDE_WRAPPER=x wrapper=x SCHEMA=s schema=s MODEL=m EXTRA_TOOL_ARGS=()\n"
                    f"RUNNER_TEMP='{tmp}' PROMPT_FILE='{tmp}/review-prompt.txt' CONSUMER_WORKSPACE='{tmp}'\n"
                    f"RAW_RESULT='{tmp}/raw.json' raw_result='{tmp}/raw.json'\n{snippet}\necho SUCCESS-PATH\n"
                )
                result = run(["bash", "-c", script], env={"PATH": f"{tmp}:/usr/bin:/bin"}, check=False)
            lines = result.stdout.splitlines()
            if expected is None:
                assert result.returncode == 0 and lines == ["SUCCESS-PATH"], (name, result)
                continue
            assert result.returncode == 1, (name, case, result)
            assert len(lines) == 1 and lines[0].startswith("::error::Claude Code 调用失败"), (name, case, lines)
            for fragment in expected:
                assert fragment in lines[0], (name, case, fragment, lines[0])


def test_model_ids_are_consistent() -> None:
    # 模型 ID 同时写在 workflow 输入、normalize/package 参数、发布端白名单和两个运行时脚本里。
    # 只封一个具体的旧字面量挡不住下一次换模型时漏改一处，所以从 workflow 的 run-agent 输入推出
    # 唯一的 Codex/Claude 模型，再要求每个来源里出现的模型 ID 都与之相等。
    pr_review = (ROOT / ".github/workflows/pr-review.yml").read_text()
    sources = {
        **{path.name: path.read_text() for path in WORKFLOWS.values()},
        "pr-review.yml": pr_review,
        **{path.name: path.read_text() for path in sorted(SCRIPTS.glob("*.sh"))},
        "run-agent/action.yml": ACTION.read_text(),
    }
    codex_models = set(re.findall(r"^          model: (gpt-\S+)$", "".join(
        sources[path.name] for path in WORKFLOWS.values()), re.M))
    claude_models = set(re.findall(r"^          model: (claude-\S+)$", "".join(
        sources[path.name] for path in WORKFLOWS.values()), re.M))
    assert len(codex_models) == 1 and len(claude_models) == 1, (codex_models, claude_models)
    codex_model, claude_model = codex_models.pop(), claude_models.pop()
    for name, text in sources.items():
        # 不区分大小写：页脚与 step 名用 GPT-6.1-sol 这种展示写法，同样必须指向唯一的模型。
        for found in re.findall(r"gpt-[0-9][0-9A-Za-z.-]*", text, re.I):
            assert found.lower() == codex_model, (name, found, codex_model)
        for found in re.findall(r"claude-(?:opus|sonnet|haiku)-[0-9A-Za-z.-]*", text, re.I):
            assert found.lower() == claude_model, (name, found, claude_model)
    # 白名单若混入不像 gpt-/claude- 的 ID（例如 o5-sol），上面的扫描看不到它，
    # 所以对每个 IN(...) 模型列表做集合相等断言。
    for name in ("publish-change.sh", "validate-change-artifact.sh"):
        lists = re.findall(r"\(\.model \| IN\(([^)]*)\)\)", sources[name])
        assert lists, name
        for listed in lists:
            assert set(re.findall(r'"([^"]+)"', listed)) == {codex_model, claude_model}, (name, listed)
        pairs = re.findall(r'\.reviewer == "(\w+)" and \.model == "([^"]+)"', sources[name])
        assert all(pair in {("codex", codex_model), ("claude", claude_model)} for pair in pairs), (name, pairs)
    assert f'model = "{codex_model}"' in pr_review
    assert f"--model {claude_model}" in pr_review

    action = sources["run-agent/action.yml"]
    for name, text in (("run-agent/action.yml", action), ("pr-review.yml", pr_review)):
        assert text.count("CODEX_EFFORT: ${{ inputs.codex_reasoning_effort }}") == 1, name
        assert text.count("CODEX_TIER: ${{ inputs.codex_service_tier }}") == 1, name
        body, = [block for block in embedded_run_blocks(text) if 'export CODEX_HOME=' in block]
        script = body[body.index('export CODEX_HOME='):body.index("\nEOF\n") + len("\nEOF\n")]
        assert re.findall(r"^model_reasoning_effort = (.*)$", script, re.M) == ['"$CODEX_EFFORT"'], name
        for effort in ("medium", "low", "high", "xhigh", "", "other", "high\n"):
            for tier in ("", "priority", "other", "priority\n"):
                with tempfile.TemporaryDirectory() as tmp:
                    endpoint = "https://gateway.invalid/v1/"
                    result = run(["bash", "-eu", "-c", script], cwd=Path(tmp), check=False, env={
                        "RUNNER_TEMP": tmp, "PATH": "/usr/bin:/bin", "MODEL": codex_model,
                        "BASE_URL": endpoint, "OPENAI_BASE_URL": endpoint,
                        "CODEX_EFFORT": effort, "CODEX_TIER": tier,
                    })
                    path = Path(tmp) / "codex-home/config.toml"
                    if effort not in {"low", "medium", "high", "xhigh"} or tier not in {"", "priority"}:
                        assert result.returncode != 0 and not path.exists(), (name, effort, tier)
                        continue
                    assert result.returncode == 0, name
                    config = tomllib.loads(path.read_text())
                    assert config["model"] == codex_model and config["model_provider"] == "gateway", name
                    assert config["model_reasoning_effort"] == effort, name
                    assert config.get("service_tier", "") == tier and ("service_tier" in config) == bool(tier), name
                    gateway = config["model_providers"]["gateway"]
                    assert gateway["base_url"] == endpoint.rstrip("/") and gateway["wire_api"] == "responses", name
                    tables = [v for v in config.values() if isinstance(v, dict)]
                    while tables:
                        table = tables.pop()
                        assert not {"model_reasoning_effort", "service_tier"}.intersection(table), name
                        tables.extend(v for v in table.values() if isinstance(v, dict))

    # config.toml 之外，exec 的 -c/--config/--profile/-m 也能覆盖模型和推理强度（CLI 参数优先于
    # config）。固定两处 exec 的完整参数序列，任何新增参数都必须先更新这里。
    expected_exec_args = {
        "run-agent/action.yml": [
            '--cd "$CONSUMER_WORKSPACE"', "--skip-git-repo-check", "--ephemeral",
            "--dangerously-bypass-approvals-and-sandbox", '--output-schema "$SCHEMA_FILE"',
            '--output-last-message "$RESULT_FILE"', '- < "$PROMPT_FILE"',
        ],
        "pr-review.yml": [
            '--cd "$SAFE_ROOT"', '--add-dir "$GITHUB_WORKSPACE"', "--skip-git-repo-check", "--ephemeral",
            "--ignore-rules", "--dangerously-bypass-approvals-and-sandbox",
            '--output-schema "$RUNNER_TEMP/review-schema.json"', '--output-last-message "$LAST_MSG"',
            '- < "$RUNNER_TEMP/review-prompt.txt"',
        ],
    }
    for name, text in (("run-agent/action.yml", action), ("pr-review.yml", pr_review)):
        invocations = re.findall(r'^\s*"\$(?:codex_path|CODEX_PATH)" exec \\\n((?:.*\\\n)*.*)$', text, re.M)
        assert len(invocations) == 1, (name, invocations)
        args = [line.strip().removesuffix("\\").strip() for line in invocations[0].splitlines()]
        assert args == expected_exec_args[name], (name, args)

    # 执行 publish-change.sh 真实的前两段校验，而不是只做文本检查：白名单若与 workflow
    # 传入的模型不一致，Agent 与 validator 都会成功，直到发布阶段才被拒。
    publisher = (SCRIPTS / "publish-change.sh").read_text()
    gate = publisher[publisher.index("jq -e '"):publisher.index("outcome=$(jq -r '.outcome' \"$manifest\")")]
    with tempfile.TemporaryDirectory(prefix="agentic-publish-gate-") as tmp_name:
        root = Path(tmp_name)
        manifest, result = root / "manifest.json", root / "result.json"
        script = f'set -euo pipefail\nmanifest="{manifest}"\nresult="{result}"\n{gate}'
        base = {"version": 1, "outcome": "READY", "base_sha": "0" * 40}
        for reviewer, model, accepted in (
            ("codex", codex_model, True),
            ("claude", claude_model, True),
            ("codex", claude_model, False),
            ("claude", codex_model, False),
            ("codex", "gpt-0-unknown", False),
        ):
            manifest.write_text(json.dumps(base | {"reviewer": reviewer, "model": model}))
            result.write_text(json.dumps(change_result() | {"reviewer": reviewer, "model": model}))
            outcome = run(["bash", "-c", script], check=False)
            assert (outcome.returncode == 0) == accepted, (reviewer, model, outcome.stderr)


def test_template_bootstrap() -> None:
    # 从模板创建的新仓库只应留下调用方 workflow。GITHUB_TOKEN 可以删除 workflow 文件，但不能新建或
    # 修改，所以 ci.yml 在模板里就必须是消费仓库要用的最终内容；模板仓库自身改由 template-ci.yml
    # 调用本地版本，两者靠 is_template 条件互斥。
    caller = CALLER.read_text()
    template_ci = TEMPLATE_CI.read_text()
    jobs = ["issue-dispatch", "implement", "question", "pr-review"]
    guard = "github.event.repository.is_template"

    def job_names(text: str) -> list[str]:
        return re.findall(r"^  ([A-Za-z0-9_-]+):\n", text[text.index("\njobs:\n"):], re.M)

    def body(text: str, job: str) -> list[str]:
        return [
            line for line in job_block(text, job).splitlines()
            if line.strip() and not line.lstrip().startswith("#")
        ]

    assert job_names(caller) == jobs
    assert job_names(template_ci) == ["pr-review-contract", *jobs]
    assert "./.github/" not in caller and "runs-on:" not in caller
    assert job_block(template_ci, "pr-review-contract").count(f"&& {guard}\n") == 1

    for job in jobs:
        remote, local = body(caller, job), body(template_ci, job)
        remote_uses = f"    uses: Lightspeed-Intelligence/agentic-workflow-template/.github/workflows/{job}.yml@main"
        local_uses = f"    uses: ./.github/workflows/{job}.yml"
        assert remote.count(remote_uses) == 1 and local.count(local_uses) == 1, job
        remote_if = [line for line in remote if line.startswith("    if: ")]
        local_if = [line for line in local if line.startswith("    if: ")]
        assert len(remote_if) == 1 and remote_if[0].endswith(f" && !{guard}"), (job, remote_if)
        assert len(local_if) == 1 and local_if[0].endswith(f" && {guard}"), (job, local_if)
        # 除调用目标和互斥条件外，两份 job 必须逐行相同，否则模板仓库的自测覆盖不到消费仓库的写法。
        normalized = [
            local_uses if line == remote_uses
            else line.removesuffix(f" && !{guard}") + f" && {guard}" if line == remote_if[0]
            else line
            for line in remote
        ]
        assert normalized == local, job

    readme = (ROOT / "README.md").read_text()
    assert (
        "https://raw.githubusercontent.com/Lightspeed-Intelligence/agentic-workflow-template/main/"
        ".github/workflows/ci.yml"
    ) in readme
    # README 不再内嵌第二份调用方 YAML，避免与 ci.yml 漂移。
    assert "/.github/workflows/issue-dispatch.yml@main" not in readme

    cleanup = TEMPLATE_CLEANUP.read_text()
    cleanup_job = job_block(cleanup, "cleanup")
    condition = cleanup_job.split("    runs-on:", 1)[0]
    for needle in (
        f"!{guard}",
        "!github.event.repository.fork",
        "github.event.repository.default_branch",
        "github.event_name == 'push' || inputs.confirm == 'cleanup'",
    ):
        assert needle in condition, needle
    assert re.findall(r"^    permissions:\n((?:      .*\n)+)", cleanup_job, re.M) == ["      contents: write\n"]
    assert "secrets." not in cleanup
    # 自动清理只针对模板创建时的单个初始提交；镜像或已有后续提交的仓库必须手动确认。
    assert '"$EVENT_NAME" == push && "$commits" != 1' in cleanup_job

    kept = [".github/workflows/ci.yml", ".gitignore", ".llmdoc-tmp/.gitignore"]
    tracked = run(["git", "ls-files", "-co", "--exclude-standard"], cwd=ROOT).stdout.splitlines()
    with tempfile.TemporaryDirectory(prefix="agentic-template-") as tmp_name:
        repo = Path(tmp_name) / "my-project"
        for relative in tracked:
            if (ROOT / relative).is_file():
                (repo / relative).parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(ROOT / relative, repo / relative)
        run(["git", "init", "-q", "-b", "main"], cwd=repo)
        git(repo, "config", "user.name", "Contract Test")
        git(repo, "config", "user.email", "contract@example.invalid")
        git(repo, "config", "commit.gpgsign", "false")
        git(repo, "add", "-A")
        git(repo, "commit", "-q", "-m", "Initial commit")
        env = {"PATH": os.environ["PATH"], "GITHUB_REPOSITORY": "acme/my-project"}
        script = ["bash", ".github/template/cleanup.sh"]

        (repo / "llmdoc/index.md").write_text("dirty\n")
        assert run(script, cwd=repo, env=env, check=False).returncode != 0
        git(repo, "checkout", "-q", "--", "llmdoc/index.md")
        assert run(script, cwd=repo, env={"PATH": os.environ["PATH"]}, check=False).returncode != 0
        assert git(repo, "status", "--porcelain") == ""

        # 缺少任何一个应保留的文件，就不是完整的模板副本：必须整体拒绝，不能照常删除其余文件。
        git(repo, "checkout", "-q", "-b", "partial")
        git(repo, "rm", "-q", ".llmdoc-tmp/.gitignore")
        git(repo, "commit", "-q", "-m", "partial copy")
        assert run(script, cwd=repo, env=env, check=False).returncode != 0
        assert git(repo, "status", "--porcelain") == "" and (repo / "llmdoc/index.md").exists()
        git(repo, "checkout", "-q", "main")

        run(script, cwd=repo, env=env)
        assert sorted(git(repo, "ls-files").splitlines()) == sorted([*kept, "README.md"])
        # 所有改动都已暂存，且没有遗留未跟踪文件。
        status = run(["git", "status", "--porcelain", "--untracked-files=all"], cwd=repo).stdout.splitlines()
        assert status and all(line[:2] in ("D ", "M ") for line in status), status
        for relative in kept:
            assert (repo / relative).read_bytes() == (ROOT / relative).read_bytes(), relative
        skeleton = (repo / "README.md").read_text()
        assert skeleton.startswith("# my-project\n") and "{{" not in skeleton
        git(repo, "commit", "-q", "-m", "cleanup")
        # 清理后的仓库不再是模板副本，再次运行必须拒绝，而不是删掉项目自己的文件。
        (repo / "src.txt").write_text("project file\n")
        git(repo, "add", "src.txt")
        git(repo, "commit", "-q", "-m", "project")
        assert run(script, cwd=repo, env=env, check=False).returncode != 0
        assert (repo / "src.txt").exists()


def test_runtime_is_immutable() -> None:
    all_refs: set[str] = set()
    for path in WORKFLOWS.values():
        text = path.read_text()
        blocks = re.findall(
            r"repository: Lightspeed-Intelligence/agentic-workflow-template\n"
            r"\s+ref: ([^\s#]+)",
            text,
        )
        assert blocks, path
        assert all(re.fullmatch(r"[0-9a-f]{40}", ref) for ref in blocks), (path, blocks)
        all_refs.update(blocks)
    assert len(all_refs) == 1, all_refs

    runtime_ref = next(iter(all_refs))
    runtime_paths = [
        ".github/actions/run-agent/action.yml",
        ".github/actions/feishu-notify/action.yml",
        *[str(path.relative_to(ROOT)) for path in sorted(SCRIPTS.glob("*.sh"))],
        ".github/scripts/agentic/cache-plan.py",
        *[
            str(path.relative_to(ROOT))
            for path in sorted((ROOT / ".claude/skills").glob("*/SKILL.md"))
            if path.parent.name in {
                "answer-question", "bug-analyze", "feature-review", "github-comment",
                "implement", "update-llmdoc",
            }
        ],
    ]
    for relative in runtime_paths:
        pinned = run(["git", "show", f"{runtime_ref}:{relative}"], cwd=ROOT).stdout
        assert pinned == (ROOT / relative).read_text(), f"runtime pin is stale for {relative}"


def main() -> None:
    test_embedded_shell()
    test_final_job_names()
    test_retired_llmdoc_schedule()
    test_provider_and_permission_boundaries()
    test_fallback_and_artifact_flow()
    test_issue_dispatch_is_analysis_only()
    test_issue_comment_markers_are_authenticated()
    test_answer_normalizers()
    test_untrusted_text_is_not_shell_source()
    test_change_artifact_scripts()
    test_closes_is_publisher_owned()
    test_setup_hook_wiring()
    test_provider_endpoints()
    test_claude_failure_diagnostics()
    test_model_ids_are_consistent()
    test_template_bootstrap()
    test_runtime_is_immutable()
    print("agentic workflow contract fixtures passed")


if __name__ == "__main__":
    main()
