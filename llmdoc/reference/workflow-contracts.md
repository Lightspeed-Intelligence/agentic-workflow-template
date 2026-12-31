# Workflow Contracts

## Reusable Workflows

| Workflow | Local routing | GitHub authority | Agent behavior |
|---|---|---|---|
| `issue-dispatch.yml` | Issue opened | Agents contents read; `dispatch` issues write | Claude primary/Codex fallback analyzes only; authenticated publisher comments |
| `implement.yml` | Issue comment matches implementation keyword | candidates/validators contents read; `implement` contents/issues/PR write | Agent produces a local commit bundle; validator gates deterministic push/PR/comment |
| `question.yml` | Issue comment starts question keyword | Agents contents read; `answer` issues write | Claude primary/Codex fallback returns JSON; authenticated publisher comments |
| `pr-review.yml` | PR events; drafts excluded by default | reviewers read-only; publisher PR write | Claude primary, isolated Codex fallback, artifact publication |
| `update-llmdoc.yml` | External reusable caller only. Scheduled calls from Lightspeed-Intelligence skip every job, including publication and notification | candidates/validators contents read; `update` contents/PR write | Agent produces an llmdoc-only bundle; validator gates deterministic PR publication |

## Callers

`.github/workflows/ci.yml` and `.github/workflows/template-ci.yml` listen to Issue `opened`,
Issue-comment `created`, and PR `opened/synchronize/reopened/ready_for_review`. Neither calls
`update-llmdoc.yml`.

| File | Runs when | Calls |
|---|---|---|
| `ci.yml` | `github.event.repository.is_template` is false | `Lightspeed-Intelligence/agentic-workflow-template/.github/workflows/<name>.yml@main` |
| `template-ci.yml` | `is_template` is true | `./.github/workflows/<name>.yml`, plus the `pr-review-contract` job |

## Template Cleanup

- Trigger: `push`, or `workflow_dispatch` with input `confirm` equal to `cleanup`.
- Job condition: not a template, not a fork, ref is the default branch.
- Automatic `push` cleanup additionally requires exactly one commit on the branch.
- Authority: `contents: write` only; no secret is referenced.
- Kept files: `.github/workflows/ci.yml`, `.gitignore`, `.llmdoc-tmp/.gitignore`. `README.md` is replaced
  by `.github/template/README.md` with `{{REPO_NAME}}` substituted. Everything else tracked is removed.

Reusable workflow refs are resolved when a caller run is created. A rerun retains that resolved
revision; after updating a moving ref, use a fresh matching event/run to consume the new revision.

## Secrets

- Required model credential: `ANTHROPIC_API_KEY`.
- `ANTHROPIC_BASE_URL` 用于 Claude Code；Codex 优先用 `OPENAI_BASE_URL`，为空时复用前者。没有可用端点时，相应模型不执行。
- Optional: `OPENAI_API_KEY`, `OPENAI_BASE_URL`, `FEISHU_WEBHOOK_TOKEN`.
- Every Codex job resolves optional `OPENAI_API_KEY` and `OPENAI_BASE_URL` independently, falling back
  per field to the corresponding `ANTHROPIC_*` secret, and uses `gpt-6.3-astra` with an explicit
  `model_reasoning_effort = "medium"` by default. Every Claude primary job uses
  `claude-opus-5-5` and receives only `ANTHROPIC_*`.
- `PAT_TOKEN` is for private-submodule checkout and, in code-writing workflows, the isolated publisher.
  Checkouts disable credential persistence and Agent processes never receive PAT or GitHub tokens.

## Shared Result and Publication Semantics

- 五个流程均以 `steps.artifact.outcome` 产生的 `ready` 输出选择主备。模型执行、结果校验和候选校验等可恢复错误使用步骤级容错，后续步骤检查原始 `outcome`，缺少产物不能视为成功。写入型任务必须同时满足候选和校验作业的 `ready`。两条路径均无可发布结果时，最终作业失败。
- `.github/scripts/agentic/cache-plan.py` 随共享运行时固定版本检出。清单可复用 `~/.cache/`、`runner.temp` 和 `github.workspace` 下的受限子目录；动态键仅展开运行系统、UTC ISO 周和可信提交中单个清单文件的 `hashFiles` 摘要。
- `restore_setup_caches` 默认关闭。启用时使用可信版本的 `.github/agentic/caches.json` 和 `setup_script`，只恢复、不保存；详见 `docs/agentic-options.md`。
- 五个工作流各固定 3 处 `actions/cache/restore` v6.1.0（Node.js 24），备用任务通过 YAML 别名复用。完整提交号由 `scripts/test-agentic-options.py` 的 `CACHE_RESTORE` 校验。升级时不能只看步骤是否成功：命中时核对恢复文件内容并确认未重复安装，未命中时确认准备脚本能完成安装，且安装后的文件可用。

- `question` Agent output has exactly `description`, `result_status` and `comment_body` before the
  normalizer adds reviewer/model identity. `issue-dispatch` additionally requires exactly
  `issue_type`, `severity`, `cost` and boolean `auto_fix_eligible`; enum/type/extra-field failures occur
  in the Agent job and trigger fallback.
- Pure-answer Agent artifacts require `result_status=COMPLETE`; `INCOMPLETE` triggers the fresh Codex fallback.
- Code-writing results are `READY`, `NO_CHANGES`, `BLOCKED` or `INCOMPLETE`. Only technical/schema/
  validation failure or `INCOMPLETE` triggers fallback; valid `NO_CHANGES` and `BLOCKED` are published as-is.
- `NO_CHANGES` requires a clean root worktree, no untracked files and clean recursive submodule
  worktrees. Dirty state is a candidate failure, not a successful empty artifact.
- `READY` transfers a one-commit Git bundle tied to the frozen base SHA. A no-write validator checks
  checksum, ancestry, paths and an optional base-pinned consumer validator before re-uploading it.
- Any gitlink add/change/delete or dirty submodule worktree becomes `BLOCKED`; the workflow never
  publishes a bundle that silently omits cross-repository work. `update-llmdoc` additionally rejects
  every changed path outside `llmdoc/`.
- Publishers receive validated artifacts but no model key. They do not execute consumer code and use
  stable markers/branches to create or update one comment/PR idempotently.
- Existing Issue comments are updated only when their marker belongs to `github-actions[bot]` acting
  through the `github-actions` App. The publisher alone owns branch names, marker text, `Closes`, push,
  PR creation/editing and Issue comments.
- Final job names remain `answer`, `dispatch`, `implement`, `update` and `review` for downstream rulesets.

## Shared Runtime Pin

All five workflows obtain their runner, scripts, Skills, reviewer policy and publisher from one
immutable template commit. Consumers do not copy these files. Runtime authoring changes land first; a
following commit advances all workflow refs. Both contract tests require one 40-character ref per
workflow and byte-for-byte equality between every pinned runtime path and the current tree.

## 文档分支与通知

`update-llmdoc` 只向不存在的分支、同一候选 SHA 或旧 head 已包含在本轮固定基线中的分支发布，并使用精确的 `--force-with-lease`。同一候选可补建 PR；已有开放 PR 必须唯一且通过标记、来源仓库、分支和 SHA 校验。`implement` 不使用该复用策略。文档通知要求作业结果与发布状态均为 `success`；`blocked` 或执行失败为 `warning`。

## Environment Setup Hook

五个工作流在主备任务开始时检查参数。`setup_timeout_minutes` 为 1–357 的整数，`agent_timeout_minutes` 为 1–360 的整数。声明脚本时，后者必须大于前者加 2。`codex_reasoning_effort` 允许 `low`、`medium`、`high`、`xhigh`，默认 `medium`；`codex_service_tier` 允许 `priority` 或空字符串，仅 PR 审查默认 `priority`。空值不写入 TOML。详见[调用示例](../../docs/agentic-options.md)。

五个工作流均支持 `fail_on_setup_error`（默认 `false`）。设为 `true` 时，已声明的脚本缺失、非零退出或超时会使准备步骤失败，不运行该模型；主任务准备失败也不会触发备用。未声明脚本时保持空操作。

Every workflow accepts optional `setup_script`, a normalized repository-relative path of
`[A-Za-z0-9._/-]` characters. Empty is a no-op; by default a missing declared file warns and continues; an
existing file runs bounded by the script's default 13-minute `timeout` (default step-level `timeout-minutes: 15` is
a wider backstop) with no secret in its environment.

`pr-review` reads it from the PR base SHA through `.trusted-base`; the other four read it from the
event-pinned consumer checkout. By default, runtime failure appends the exit code and truncated log tail to the
prompt as untrusted data and does not fail the job or change `INCOMPLETE`/`READY` validation.
Path-validation failure fails the job. Every workflow rejects dirty state the hook itself introduced, so
setup artifacts must be gitignored. The check diffs `git status` porcelain lines against a baseline taken
just before the hook runs, so a calling workflow's own directories inside `repo_dir` (`pr-review`'s
`.trusted-base`/`.trusted-policy`) are not blamed on the hook. Exemption is by status line, not by path
name: a modification to a consumer-**tracked** file under those same paths still fails.

The baseline is captured only after the hook is known to exist, so a repository that leaves `setup_script`
empty runs no `git` command at all — otherwise an unrelated unusable gitlink would fail a job that does not
use the feature.

Known limits, all bounded by the same trust model as the rest of the hook — owner-maintained configuration,
not a security boundary.

Inherent to `git status` porcelain:

- A directory containing a nested `.git` is reported as a single folded entry (`?? .trusted-policy/`).
  Anything the hook adds, deletes or rewrites **inside** such a directory produces no new porcelain line and
  is therefore undetected. This is the live case in `pr-review`, because `actions/checkout` with `path:`
  creates that nested `.git`. Folding stops if the directory also holds index entries.
- A porcelain line does not encode content, so rewriting a file that was already listed — untracked
  individually, or tracked but already modified — yields the same line and is undetected.

Inherent to the baseline comparison itself:

- Only *added* status entries are reported, so a hook that **deletes** an entry present in the baseline is
  not reported. In a fresh checkout the only such entries are the calling workflow's own directories.
  Deleting a consumer-**tracked** file still produces a new ` D` line and fails.

What remains guarded: any change that produces a *new* status entry, including modification of a
consumer-tracked file anywhere in the tree (exemption keys on status lines, not path names).

`implement` and `update-llmdoc` additionally steer the Agent toward `BLOCKED` when preparation prevented
verification.

## Submodules

Recursive checkout and `scripts/init.sh`, `scripts/status.sh`, `scripts/update-all.sh` support optional
consumer submodules. Every Agent/validator checkout that needs consumer context uses recursive
submodules with `persist-credentials: false`. This template currently has no tracked `.gitmodules`.

PR-review private cross-repository submodules require `PAT_TOKEN` with read access. The token is used
only by PR-head `actions/checkout`, with credential persistence disabled, and is absent from Agents.
The other four workflows likewise restrict PAT use to consumer checkout and, for code-writing tasks,
the isolated publisher; template-runtime checkout continues to use the job token.

## Sources of Truth

- `.github/workflows/ci.yml`: consumer triggers and forwarded secrets.
- `.github/workflows/template-ci.yml`: this repository's triggers and forwarded secrets.
- `.github/workflows/template-cleanup.yml` and `.github/template/cleanup.sh`: template bootstrap.
- Each reusable workflow's `on.workflow_call` and job permissions: callable interface and authority.
- `README.md`: consumer examples; reconcile it when executable contracts change.
