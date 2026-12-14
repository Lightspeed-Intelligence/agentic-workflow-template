# 本地 PR 协作检查

在推送后或交接前运行 `scripts/check-pr.py`，一次核对指定工作流、自动审查评论和行内审查线程。脚本使用 Python 3.9+ 标准库和已登录的 GitHub CLI（需支持 `gh api --paginate --slurp`）。它只读查询，不发评论、不解决线程、不重跑 CI，也不修改 Git 配置。它不是合并授权，不能取代分支保护或人工审查。

## 用法

在可信的本地检出中运行。账号需要能读取 PR、Actions、评论和审查线程；验证确认回复时还需能查询该用户的仓库权限。

```sh
python3 scripts/check-pr.py
python3 scripts/check-pr.py 42 --workflow ci.yml
python3 scripts/check-pr.py 42 -R OWNER/REPO --wait --expected-sha "$(git rev-parse HEAD)"
```

省略编号时由 `gh pr view` 查当前分支的 PR；指定 `-R` 必须同时给编号。未指定 `--workflow` 时，根据目标仓库的 `is_template` 选择工作流：模板仓库使用 `template-ci.yml`，普通仓库使用 `ci.yml`。无法确认仓库类型时返回 `2`。显式指定文件名或数字 ID 时不查询仓库类型。默认只检查一次。`--wait`（同 `--wait-ci`）每隔 `--interval` 秒轮询，默认间隔 15 秒，`--timeout` 默认 1800 秒。限时针对轮询，单次 `gh` 调用另有 45 秒超时。脚本不等待人工回复。

**刚推送后应传入实际推送的 40 位小写 SHA。** 仅当推送的就是本地 `HEAD` 时才用上面的 `git rev-parse HEAD`。未传 `--expected-sha` 时，首次读取的远端 head 就是本次检查目标，可能仍是旧提交。传入后，远端尚未同步时不会用旧的成功结果放行；一旦锁定目标，中途换头会停止，需重新运行。

## 如何判断

1. 分页读取指定工作流的 `pull_request` 运行，只看关联本 PR 编号和目标 SHA 的记录。按 `run_number` 选最新运行，再看该运行的最新 `run_attempt`。旧运行重跑不会取代新运行。没有匹配记录（包括无法确认 PR 关联）、排队中或运行中都不是成功。只有 `completed` 且 `success` 才通过。终态后读取审查信息，再复查 CI 和 head，降低检查期间重跑或推送造成的误判。各次请求不是原子快照。
2. 分页读取 PR 对话中的全部评论，不以 CI 开始时间或新建评论为界。只识别登录名 `github-actions[bot]`、类型 `Bot`、`performed_via_github_app.slug` 为 `github-actions`，且末行是 `<!-- pr-review-state:v1:<base64-json> -->` 的评论。正文和引用不参与判断。该应用身份由多条工作流共享，不是签名。
3. 旧版标记解码后必须恰有 `version`（整数 1）、`head`、`conclusion`、`critical_count`、`important_count`、`suggestion_count`、`reviewer` 和 `model`。后两者为非空字符串；计数为非负整数。`APPROVE` 要求全零，`REQUEST_CHANGES` 要求前两项至少一项非零，`COMMENT` 要求前两项为零。旧 head、伪造身份或无效格式不作为审查证据。没有当前 head 的有效评论时，不判通过。
   新版标记还包含 `run_number`、`run_id`、`run_attempt` 三个正整数。若当前提交有新版标记，最新标记必须与选中的 CI 运行和重试次数一致，否则返回待确认。只有旧版标记时仍按提交匹配，无法判断它属于哪次运行。
4. 逐条检查当前 head 的 `COMMENT`（含零建议的开放问题）和 `REQUEST_CHANGES`。后发的 `APPROVE` 不会自动消除另一条评论。另用 GraphQL 分页查所有 `isResolved=false` 的审查线程，包括过时但未解决的线程；按输出链接逐条处理。

## 如何确认已处理

需要改代码时正常修复、推送并检查新 SHA。**不要为消除提示创建空提交。** 若已解释、决定暂缓或无需代码修改，由当前具有 `write`、`maintain` 或 `admin` 权限的用户在同一 PR 对话下新发一条评论，复制检查输出的命令作为首行，随后说明依据。例如：

```text
/ack-review 123456789 <完整的当前 head SHA>
已核对该边界条件，现有回归用例覆盖，暂不修改。
```

第一个参数是原评论链接 `#issuecomment-` 后的数字，不是 PR 编号；第二个是完整 head SHA。一次只确认一条。回复创建时间必须严格晚于原评论的创建和最后更新时间；同秒、编辑早先的回复、引用命令、表情反应和机器人回复均不算。原评论后来被更新时需重新确认。确认不覆盖 CI 失败，也不解决行内线程。处理完重新运行即可。

## 退出码

| 码 | 含义 | 下一步 |
| --- | --- | --- |
| `0` | CI 成功，审查已确认且无未解决线程 | 继续人工合入检查 |
| `1` | CI 已结束但未成功，包括取消或跳过 | 检查输出中的运行和尝试编号；同时处理列出的审查项 |
| `2` | 参数、权限、API、分页或数据错误，无法确认 | 修复查询条件后重试，不当作通过 |
| `3` | CI 成功，但缺少有效审查、存在待确认评论或未解决线程 | 等待发布或处理对应项 |
| `4` | head 不匹配或变化、没有匹配运行、CI 未完成或等待超时 | 核对目标 SHA、工作流及触发条件，稍后重试 |

## 可选：推送成功后的本地钩子

Git 没有原生 `post-push` 钩子。可在已有的本地推送工具中，把下面的函数注册为**推送成功后**的回调，传入 PR 编号和本次实际推送的提交 SHA。不要放在 `pre-push` 中等待尚未触发的 CI。只在可信目录使用可信脚本；示例不安装钩子，也不改仓库配置。

```sh
post_push_check() {
    python3 scripts/check-pr.py "$1" --expected-sha "$2" --wait --timeout 900
}
```

回调非零表示需要跟进，不代表推送失败。手动运行与回调使用同一套退出码。

也可以在版本支持 `git hook run --allow-unknown-hook-name` 时，手动把下面两行保存为自己的可执行 `post-push` 钩子，放到本机 Git 使用的 hooks 目录。该名字不会被 Git 自动调用。

```sh
#!/bin/sh
exec python3 scripts/check-pr.py "$1" --wait --expected-sha "$2" --timeout 900
```

然后使用这个 Bash 函数显式调用。它只推当前分支的指定提交，适用于已有 PR 且推送到同名分支的情况。将 PR 编号作为第一个参数，例如 `push_and_check 42`。检查脚本和钩子必须来自可信的本地版本。

```bash
push_and_check() {
  local branch sha
  branch=$(git symbolic-ref --short HEAD) || return 2
  sha=$(git rev-parse --verify HEAD) || return 2
  git push origin "$sha:refs/heads/$branch" || return 1
  git hook run --allow-unknown-hook-name post-push -- "$1" "$sha"
}
```

## 离线自测

```sh
python3 -B scripts/test-check-pr.py
```

测试在子进程入口模拟所有 `gh` 响应和轮询时钟，无需登录、联网或创建测试提交。
