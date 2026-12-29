# PR Review Contract

## Fixed Runtime

- 主审： `@anthropic-ai/claude-code@2.1.346` package wrapper, model `claude-opus-5-5`.
- 备用： `@openai/codex@0.177.4`, model `gpt-6.3-astra`, 默认 `model_reasoning_effort = "medium"`、`service_tier = "priority"`。可用 `codex_reasoning_effort`、`codex_service_tier` 覆盖；空字符串表示省略服务等级。
- `pr-review.yml` installs both CLIs inline instead of through `run-agent`; its versions must equal
  `.github/actions/run-agent/action.yml`, which `scripts/test-agentic-workflow-contract.py` asserts.
- `agent_timeout_minutes` 默认 45 分钟，主备分别计时，包含准备、安装、执行和上传。`setup_timeout_minutes` 默认 13 分钟，步骤上限再加 2 分钟。发布任务等待审查结束。

## Inputs and Secrets

- `review_drafts` 默认 `false`；`same_repo_only` 默认 `false`。三个作业在检出前使用同一范围判断。
- `fail_on_blocker` 默认 `true`。关闭后仍发布阻塞意见和计数，不因意见本身标红检查。
- `restore_setup_caches` 默认 `false`。启用时从 PR base 读取缓存清单，见 `docs/agentic-options.md`。

- `use_feishu_notify` boolean, default `true`.
- `extra_allowed_tools` comma-separated Claude tool patterns; only normalized repository-relative
  `git -C` plus `diff`, `log`, `show`, `status`, `rev-parse`, `merge-base` or `ls-files`.
- `setup_script` optional repository-relative path of `[A-Za-z0-9._/-]` characters, read from the PR
  base SHA. Empty is a no-op; by default a missing declared file warns and continues. Runs after review inputs are
  frozen and before CLI installation, bounded by the script's own configurable `timeout` with a step-level
  `timeout-minutes: 15` backstop, and with no secret in scope.
- `ANTHROPIC_API_KEY` required; `ANTHROPIC_BASE_URL` 是 Claude Code 运行所需的端点。
- `OPENAI_API_KEY` and `OPENAI_BASE_URL` optional. Codex resolves each independently as
  `OPENAI_*` first, then the corresponding `ANTHROPIC_*` value; Claude always uses `ANTHROPIC_*`.
- Feishu webhook optional.
- `PAT_TOKEN` optional for PR-head checkout of cross-repository private submodules. Both reviewer
  checkouts resolve `PAT_TOKEN || github.token`, disable credential persistence, and never inject
  PAT into an Agent process.

主备各自检查最终端点，缺失或仅含空白、斜杠时停止该次尝试，不使用内置地址。Claude Code 缺少端点时，若 Codex 有独立端点，仍可按原有规则接手。

## Artifact Schema

```text
description        non-empty single line, <= 500 characters
review_status      COMPLETE | INCOMPLETE
conclusion         APPROVE | REQUEST_CHANGES | COMMENT
critical_count     non-negative integer
important_count    non-negative integer
suggestion_count   non-negative integer
comment_body       non-empty Markdown, <= 60000 characters
reviewer/model     codex/gpt-6.3-astra | claude/claude-opus-5-5
```

`APPROVE` requires all counts zero. `REQUEST_CHANGES` requires critical or important nonzero.
`COMMENT` requires critical and important zero; suggestions may be zero for an open question.
Only `COMPLETE` is publishable. `INCOMPLETE` is a structured soft failure even when the Agent process exits zero.

## 阻塞问题的判定

主备模型均按固定版本 `pr-review/SKILL.md` 的「严重度与计数」复核所有专项建议。BLOCKER 须在 `comment_body` 说明触发条件及共同成立的依据、实际影响、现有保护不足之处和合入前必须修复的理由。不能仅按条件数量或理论最坏后果定级。极端组合下会自行恢复的轻微影响不报告；罕见但有证据的严重损失仍可阻塞。发布器按原有计数和结论校验，不解析自然语言证据。

## Review Range and History

- 发布作业按仓库、PR 和 head SHA 串行化。遍历整个 PR 的评论，只更新末行含同一 head 且身份、格式有效的最新机器人评论。新 head 单独发布，保留增量审查所需的 v1 标记。
- 同一 head 的新版标记按 `(run_number, run_id, run_attempt)` 比较；较旧的运行不更新评论、不发送通知，也不对过期结果执行阻塞检查。旧版标记没有这三个字段，按早于所有新版标记处理。

- The complete reviewer policy comes from the single `pr-review/SKILL.md` at the immutable template
  revision pinned by `.github/workflows/pr-review.yml`, not from the consumer repository. That revision
  is the same single shared runtime pin the four agentic workflows use; read the current value from the
  workflow rather than from this document, which must not duplicate a SHA that can go stale.
  Consumer bases need no matching reviewer-policy layout.
- History preparation uses only the base-SHA script. When base has no copy, deterministic workflow
  commands generate full `base...head` inputs with reason `trusted_preparation_unavailable`; PR-head
  preparation code is never executed.
- Publisher appends `<!-- pr-review-state:v1:<base64-json> -->` after the model comment, containing
  head SHA, conclusion, counts, reviewer and model.
- Preparation accepts only the latest marker from a `github-actions[bot]` comment whose GitHub App
  slug is `github-actions`, validates marker schema/counts and requires cutoff to be a strict ancestor.
- Incremental mode requires prior `critical_count=0`, `important_count=0` and
  `1 <= suggestion_count <= 3`; it reviews `cutoff..head` and reconciles every prior finding.
- Missing, malformed, stale, current-head, non-ancestor, zero-finding, important-finding or more-than-three-small-finding state selects full `base...head` review.
- The historical body remains untrusted data. The Agent receives `review-history.json`, never the GitHub token.

## Reusable Workflow Resolution

- A new caller run that references `@main` resolves the then-current template commit.
- Re-running an existing Actions run reuses the template commit resolved by its original attempt;
  it does not pick up later changes to `main`.
- Validate a merged template fix with a fresh PR event/new run, not with **Re-run jobs** on the old run.

## Artifacts and Output

- Reviewer artifacts: `review-result-claude` or `review-result-codex`, path `review-output/review.json`, overwrite enabled, one-day retention.
- Public reusable output deletes `comment_body` and preserves review status, description, conclusion, counts, reviewer and model.
- Publication uses a body file; model/PR text is not interpolated into shell commands.

## Failure Semantics

- 主审查仅在有效产物上传后输出 `ready=true`。未完成、模型执行或上传失败时，由备用任务接手；主动取消不启动备用。
- `INCOMPLETE` means core diff/worktree/context is inaccessible or meaningful code review cannot be
  performed. A project-specific test unavailable because of runner tooling is disclosed, not alone fatal.
- Findings are successful review results; `REQUEST_CHANGES` does not trigger fallback. After comment
  and notification, with `fail_on_blocker=true`, validated `critical_count > 0` fails the stable publisher `review` job; MAJOR-only
  findings remain warnings. Consumers must require this check and listen for `ready_for_review`.
- If neither reviewer succeeds, notification may run but the publisher job ultimately fails.
- Feishu is best effort and cannot turn a failed review into success or a successful review into failure.
- `fail_on_setup_error` 默认为 `false`。开启后已声明脚本缺失、失败或超时均停止该审查任务；主审准备失败不会触发备用审查。
- By default, `setup_script` runtime failure or its own internal `timeout` is non-fatal: the exit code (124 for a
  timeout) and truncated log tail are appended to the prompt as untrusted data and the reviewer discloses
  the limitation. It alone does not justify `INCOMPLETE` and does not trigger fallback. Path-validation
  failure fails the reviewer job. The default step-level `timeout-minutes: 15` is a wider backstop only; if it
  ever fires, the runner kills the step and the degradation path does not run.

## Sources of Truth

- `.github/workflows/pr-review.yml`
- `.github/scripts/pr-review/prepare-review-history.sh`
- `.github/scripts/agentic/run-setup-hook.sh`
- `scripts/test-pr-review-contract.py`
- `.claude/skills/pr-review/SKILL.md`
