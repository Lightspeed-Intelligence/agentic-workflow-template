# 工作流的可选配置

在现有调用方 job 的 `with` 中增加需要的选项即可。沿用原来的 `uses`、权限与凭据转发，不需要复制共享工作流。使用这些选项前，请先确认 `uses` 指向已经声明它们的版本。

```yaml
# jobs.<审查任务>.with
with:
  review_drafts: true
  same_repo_only: true
  fail_on_blocker: false
  restore_setup_caches: true
  setup_script: .github/agentic/setup.sh
  fail_on_setup_error: true
```

前三项仅用于 `pr-review.yml`。其余选项也可以单独用于 `question`、`issue-dispatch`、`implement` 和 `update-llmdoc`。

| 参数 | 默认值 | 含义 |
| --- | --- | --- |
| `review_drafts` | `false` | 设为 `true` 时也审查草稿。调用方仍须监听相应事件，建议保留 `ready_for_review`。 |
| `same_repo_only` | `false` | 设为 `true` 时，仅当 PR 来源仓库等于当前仓库才运行主审、备用和发布任务。来源不可用也跳过，不检出、不通知。允许 fork 不会改变平台的凭据限制。 |
| `fail_on_blocker` | `true` | 默认发布评论和通知后，阻塞问题使最终检查失败。设为 `false` 仅报告意见，保留结论和计数，执行失败或发布失败仍标红。 |
| `fail_on_setup_error` | `false` | 开启后，已声明的准备脚本缺失、非零退出或超时会终止当前任务，不调用该任务的模型，主任务准备失败也不触发备用。未声明脚本时仍可运行。 |
| `restore_setup_caches` | `false` | 开启时两个模型各自在独立 runner 上只读恢复 1–3 组缓存；需要同时指定可信 `setup_script`。 |
| `setup_timeout_minutes` | `13` | 准备脚本内部时限，整数 1–357 分钟。步骤上限为该值加 2 分钟，默认 15 分钟。 |
| `agent_timeout_minutes` | `45` 或 `60` | 每个 Agent job 的总时限，整数 1–360 分钟。`implement`、`update-llmdoc` 默认 60，其余默认 45。 |
| `codex_reasoning_effort` | `medium` | 可选 `low`、`medium`、`high`、`xhigh`。 |
| `codex_service_tier` | PR 审查 `priority`，其余 `""` | 可设 `priority`，或显式传 `""` 省略 `service_tier`，包括关闭 PR 审查默认的优先服务。 |

## 调整准备时间和模型配置

```yaml
with:
  setup_script: .github/agentic/setup.sh
  fail_on_setup_error: true
  setup_timeout_minutes: 20
  agent_timeout_minutes: 60
  codex_reasoning_effort: high
  codex_service_tier: priority
```

这里脚本运行到 20 分钟会收到终止信号。步骤上限为 22 分钟，给清理和记录失败原因留出时间。脚本自身超时按 `fail_on_setup_error` 处理；步骤或 job 到期会由 runner 终止，不能保证执行后续处理。声明了脚本时，job 总时限必须**大于**脚本时限加 2 分钟。

主备任务各自最多运行 60 分钟，包含检出、缓存恢复、准备、CLI 安装、模型执行、处理结果和上传。前面的步骤耗时会压缩后续可用时间，不保证模型能用满剩余分钟数。独立的输入准备、候选校验和发布任务不计入该时限。

五个工作流都先运行 Claude Code。两项 `codex_*` 参数只写入备用 Codex 的顶层配置，不影响主模型。非法值会在模型执行前被拒绝。实际服务等级取决于所用服务是否支持。

## 复用常规 CI 的缓存

五个共享工作流的主备任务都使用 `actions/cache/restore` v6.1.0（Node.js 24），只恢复、不保存。先在可信分支配置常规 CI 写入缓存。每组独立保存，恢复时使用**相同的路径和缓存键**，平台还会检查分支可见性、压缩方式等。下例用版本标签展示 Linux 缓存的保存方式。正式使用时建议用[共享工作流](../.github/workflows/pr-review.yml)中 `actions/cache/restore` 对应的完整提交号固定同版本的 `save`。更新资源时同时更新键和安装脚本中的校验值。

```yaml
# 常规 CI 的可信构建步骤之后，禁止在执行外部贡献的代码之后保存共享缓存。
- uses: actions/cache/save@v6.1.0
  with:
    path: ~/.cache/build-tools
    key: linux-tools-v3
```

在调用仓库的 `.github/agentic/caches.json` 中声明要读取的组，示例如下。其他两组由常规 CI 分别保存。

```json
[
  {"path": "~/.cache/build-tools", "key": "linux-tools-v3"},
  {"path": "~/.cache/dependencies", "key": "linux-deps-v2", "restore_keys": ["linux-deps-"]},
  {"path": "~/.cache/resources", "key": "linux-resources-v7"}
]
```

### 复用不同目录和动态键

下面的清单同时演示三种路径。路径、键和压缩方式要匹配常规 CI 保存时的配置，不能只比较展开后指向的目录。

```json
[
  {"path": "~/.cache/build-tools", "key": "linux-tools-v3"},
  {"root": "runner.temp", "path": ".tools/v2", "key": "{runner.os}-v2-{hashFiles:deps.lock}", "restore_keys": ["{runner.os}-v2-"]},
  {"root": "github.workspace", "path": ".assets", "relative": true, "key": "resources-{iso_week}"}
]
```

| 保存方 `path` 写法 | 恢复清单写法 |
| --- | --- |
| `~/.cache/build-tools` | 原样写入 `path`，省略 `root` |
| `${{ runner.temp }}/.tools/v2` | `root: runner.temp`，`path: .tools/v2` |
| `${{ github.workspace }}/.assets` | `root: github.workspace`，`path: .assets` |
| `.assets` | 在上一行的基础上设置 `relative: true`，保留相对路径字符串 |

工作区指 GitHub Actions 的工作区根目录；普通任务的源码在其 `consumer/` 下。`relative` 只适用于 `github.workspace`。每组只支持一个子目录，路径段允许英文字母、数字、点、加号、下划线和连字符；不接受绝对路径、空段、`.`、`..`、通配符和符号链接。两个新增根下的第一级目录在恢复前必须不存在，不能使用运行时、检出目录、控制文件等保留名称；各组目标不能重叠。不满足条件时停止恢复，不改写路径去尝试命中别的缓存。仅复用可信 CI 生成的归档，路径检查不验证归档内的每个成员。

`key` 和 `restore_keys` 均可拼接以下占位符。展开后每个键或前缀为 1–512 个英文字母、数字、点、加号、下划线或连字符。最多 9 个回退前缀，不执行 Shell 或 Actions 表达式。

- `{runner.os}`：例如 `Linux`。`{iso_week}`：使用 UTC 的 ISO 周年和周数（`%G-W%V`），例如 2021 年 1 月 1 日属于 `2020-W53`。
- `{hashFiles:deps.lock}`：指定一个可信提交中的普通文件，路径相对于仓库根目录。先对 Git blob 原始字节计算 SHA-256，再对其二进制摘要计算 SHA-256，输出十六进制。与常规 CI 对相同字节使用 `${{ hashFiles('deps.lock') }}` 一致。例如上表的工具键对应 `${{ runner.os }}-v2-${{ hashFiles('deps.lock') }}`。不支持 glob、多个文件合并、符号链接、依赖检出时转换或生成的文件。不存在时直接报错，不读取 PR head 替代。
- 周数、依赖版本、分支可见性、压缩方法或路径字符串变化都可能导致未命中。前缀命中也可能过时，仍应检查内容。

- 审查使用 PR base SHA 的清单和脚本；其余流程使用事件固定的消费仓库版本。先准备任务输入，再恢复缓存，再按原有 `setup_script` 约定执行。未开启时没有新文件要求；开启时缺清单、脚本或配置非法会失败。不要在缓存中放凭据，避免恢复到系统或源码目录。
- 共享工作流只用 `actions/cache/restore`，不保存缓存。即使完全命中也会运行脚本。脚本应先验证，缺失或不匹配时再安装，最后重新验证。不要把缓存本身当作信任依据，也不要从 PR 工作树加载安装器。

以下示例假设常规 CI 缓存了一个固定版本的文件。使用前替换地址和摘要；可为每个必需文件调用一次。校验值须来自可信版本，不能来自下载内容或缓存本身。

```bash
#!/usr/bin/env bash
set -euo pipefail
ensure_file() {
  local target=$1 url=$2 digest=$3
  mkdir -p "$(dirname "$target")"
  if ! printf '%s  %s\n' "$digest" "$target" | sha256sum --check --status; then
    local tmp
    tmp=$(mktemp "$RUNNER_TEMP/resource.XXXXXXXX")
    curl --fail --silent --show-error --location --proto '=https' --output "$tmp" "$url"
    printf '%s  %s\n' "$digest" "$tmp" | sha256sum --check --status
    mv -f -- "$tmp" "$target"
  fi
  printf '%s  %s\n' "$digest" "$target" | sha256sum --check --status
}
ensure_file "$HOME/.cache/resources/data.bin" https://example.invalid/data.bin '<SHA256>'
```

安装脚本按原约定在消费仓库工作区运行。不要改动受跟踪文件或留下未忽略的产物。默认情况下，脚本执行出错或脚本自身超时会把验证限制写入提示词，不会单独触发备用模型。工作区污染或配置错误仍然失败。独立候选验证作业不执行准备脚本，也不恢复这些缓存。

### 仅要求安装成功，不恢复缓存

```yaml
with:
  setup_script: .github/agentic/setup.sh
  fail_on_setup_error: true
```

两个模型所在的 runner 都执行准备检查。若主模型执行失败后进入备用任务，而备用任务安装失败，则不运行备用模型，最终任务失败。路径非法、缓存配置非法或准备脚本污染工作区始终是硬错误。

## 文档更新

`update-llmdoc` 在准备阶段检出目标分支，固定 `base_sha` 并将 `since_period` 解析为 `since_epoch`。主备任务分别下载同一份输入，先读 `task.json`，再读 `recent-commits.txt`，只处理清单中的完整提交 SHA。其他历史只用于理解背景，不按执行时刻重新筛选。准备脚本结束后、调用模型前再次检查基线、元数据和文件摘要。文件缺失、不可读或内容变化时停止这次尝试，不能报告 `NO_CHANGES`；清单完整但为空，或文档已同步时才可报告无须修改。

- `update-llmdoc` 不会用新候选覆盖尚未合入本轮固定基线的不同提交，即使原 PR 带有工作流标记。先合并或人工协调旧变更，再从新基线开始。压缩合并或变基可能改变提交 SHA，不能仅凭内容相同判定旧提交已合入。
- 推送后建 PR 失败时，可以重试发布**同一份已验证产物**。远端 SHA 完全相同且无开放 PR 时补建；远端旧提交已是本轮基线的祖先时也可复用该分支。重新生成候选可能改变 SHA。
- 如有开放 PR，必须唯一、同仓库、来源分支和目标分支匹配，且工作流标记和远端 head 均通过检查。并发更新分支会使本次发布停止。
- 仅任务成功且业务状态为 `success`（`READY` 或 `NO_CHANGES`）时发送成功通知。`BLOCKED` 保留 `blocked` 业务状态并发送警告，执行失败也发送警告。通知仍受 `use_feishu_notify` 控制。

## 如何判断一次运行是否成功

每个模型只有在结果合法、上传成功后才输出 `ready=true`。写入型任务还需要相应的独立校验任务上传成功。主模型执行失败、结构化输出 `INCOMPLETE`、结果不合规、候选验证失败或产物上传失败时，保留原始步骤日志和摘要，备用模型从固定输入重新开始。可恢复的主步骤失败不会单独留下失败检查。检出失败、配置错误、runner 故障或整个 job 超时等基础设施错误不被吞掉。

有效的 `REQUEST_CHANGES`、`BLOCKED` 和 `NO_CHANGES` 不触发回退。两者都没有可用产物时最终发布任务明确失败；调用方应检查 `answer`、`dispatch`、`implement`、`update` 或 `review`，不要只看主模型 job 的颜色。

同一 PR 和 head SHA 的发布按组串行。按 `run_number`、`run_id`、`run_attempt` 依次比较新旧结果，旧运行即使重试也不能覆盖较新运行。过期结果跳过评论、通知和阻塞检查。没有运行信息的旧版标记可由新版覆盖。发布器读取所有评论页，仅更新作者和应用身份均为 GitHub Actions 且末行含相应 v1 状态的最新匹配评论。旧的重复评论不会被批量删除。新提交单独发布，保留历史；增量范围沿用原有的基线脚本和祖先检查。列表读取或更新失败时不会再补发一条。身份校验不区分同一仓库里的不同 Actions 工作流。

本地使用 [推送后检查](local-review-check.md) 查看 CI、审查评论和未解决线程。选择跳过审查的 PR 没有当前提交的评论，严格检查会提示未确认，不会误报通过。
