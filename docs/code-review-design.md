# AI Code Review 系统是怎么跑起来的

> 写给不了解背景的同事，帮你在 10 分钟内搞清楚这套东西做了什么、怎么做的。

## 一句话说清楚

我们在 GitHub 上接入了 Codex 和 Claude Code，让它们像团队成员一样自动帮忙干活：PR 提上去由 Claude Code 优先审代码，Claude Code 失败时 Codex 自动接手；Issue 建出来仍可自动分析，评论里喊一声 `/impl` 还能直接写代码交 PR。

本文主要讲 **Code Review** 这部分。

---

## 先看效果

一个典型的流程：

```mermaid
sequenceDiagram
    participant Dev as 开发者
    participant GH as GitHub
    participant CI as GitHub Actions
    participant AI as Codex / Claude Code
    participant Pub as 发布 Job
    participant FS as 飞书群

    Dev->>GH: 提交 PR
    GH->>CI: 触发 pull_request 事件
    CI->>AI: 先启动 Claude Code；失败才启动 Codex
    AI->>AI: 读取本地 PR diff + 代码
    AI->>AI: 按 Skill 规则审查
    AI->>CI: 返回结构化 JSON（不操作 GitHub）
    CI->>Pub: 传递审查结果 artifact
    Pub->>GH: 校验后发表审查评论
    CI->>FS: 推送飞书通知卡片
```

你不需要 @任何人，不需要手动操作，PR 一提就自动跑。

---

## 整体架构

系统分两层：**模板仓库**（提供能力）和 **业务仓库**（使用能力）。

```mermaid
graph TB
    subgraph biz["业务仓库 (tipsy-backend 等)"]
        ci["ci.yml<br/>唯一需要的配置文件"]
        context["llmdoc / 源码<br/>项目上下文"]
    end

    subgraph tpl["模板仓库 (agentic-workflow-template)"]
        subgraph wf["Reusable Workflows"]
            pr["pr-review.yml"]
            dispatch["issue-dispatch.yml"]
            impl["implement.yml"]
            q["question.yml"]
        end
        subgraph actions["Composite Actions"]
            runner["run-agent/<br/>固定版本主备 runner"]
            feishu["feishu-notify/"]
        end
        skills[".claude/skills/*<br/>模板任务规范"]
    end

    ci -->|"uses: ...@main<br/>远程调用"| wf

    style biz fill:#e8f4f8,stroke:#2196F3
    style tpl fill:#fff3e0,stroke:#FF9800
```

为什么这么拆？因为你不想在每个仓库里都维护一套 workflow。**模板仓库改一次，所有接入的业务仓库立刻生效。**

业务仓库只需要做两件事：
1. 放一个 `ci.yml` 当路由入口
2. 维护自己的源码与 llmdoc；模板任务规范随 reusable workflow 的固定 revision 提供

---

## 事件路由：ci.yml 做了什么

`ci.yml` 是整个系统的入口——**根据 GitHub 事件类型，分发到不同的 workflow**：

```mermaid
flowchart LR
    GH["GitHub 事件"] --> PR["pull_request<br/>opened / synchronize / reopened / ready_for_review"]
    GH --> IS["issues<br/>opened"]
    GH --> IC["issue_comment<br/>created"]

    PR --> review["pr-review.yml<br/>自动审查代码"]
    IS --> dispatch["issue-dispatch.yml<br/>分析 Issue 类型"]
    IC --> kw{"评论内容?"}
    kw -->|"/impl 或 ok"| implement["implement.yml<br/>写代码提 PR"]
    kw -->|"/ask 或 /?"| question["question.yml<br/>回答技术问题"]

    style review fill:#c8e6c9,stroke:#4CAF50
    style dispatch fill:#e1bee7,stroke:#9C27B0
    style implement fill:#bbdefb,stroke:#2196F3
    style question fill:#fff9c4,stroke:#FFC107
```

对应的路由逻辑：

```yaml
# PR 事件 → 代码审查
pr-review:
  if: github.event_name == 'pull_request'

# Issue 新建 → 自动分析（Bug? 需求? 问题?）
issue-dispatch:
  if: github.event_name == 'issues'

# Issue 下评论 → 看关键词决定干什么
implement:
  if: github.event_name == 'issue_comment'  # 匹配 /impl, ok 等
question:
  if: github.event_name == 'issue_comment'  # 匹配 /ask, /? 等
```

---

## Code Review 的详细流程

默认跳过草稿；可用 `review_drafts: true` 包含草稿，或用 `same_repo_only: true` 排除 fork。
当一个符合条件的 PR 被 opened / synchronize / reopened / ready_for_review 时，审查流程启动：

```mermaid
flowchart TD
    A["Step 1: 只读 Checkout<br/>固定 PR head/base SHA<br/>可选 PAT 读私有 submodule<br/>不持久化 Git 凭据"]
    B["Step 2: 准备可信输入<br/>template 固定 commit 的单文件审查 Skill<br/>consumer base 的历史准备脚本<br/>选择 full / incremental diff"]
    C["Step 3: Claude Code + Claude Opus 5.5<br/>完整本地执行权限"]
    D{"Claude Code 进程、结构校验<br/>且无软失败信号?"}
    E["Step 4: 独立 runner<br/>Codex + GPT-6.3-Astra fallback"]
    F["Step 5: 上传结构化结果 artifact"]
    G["Step 6: 独立发布 Job<br/>校验 JSON 后代发 PR 评论"]
    H["Step 7: Step Summary + 飞书通知"]

    A --> B --> C --> D
    D -->|是| F
    D -->|否| E --> F
    F --> G --> H

    style C fill:#fff3e0,stroke:#FF9800,stroke-width:2px
    style E fill:#e8eaf6,stroke:#3F51B5,stroke-width:2px
```

其中 **Step 3/4** 是 Agent 实际干活的地方，内部逻辑如下：

```mermaid
flowchart TD
    start["从安全临时目录启动<br/>不自动加载 PR 中的配置/Hook"]
    load["加载 template 固定 commit 的 pr-review/SKILL.md<br/>完整审查与输出规范"]
    full["读取预生成的审查范围和历史结论<br/>Agent 不查询评论、不持有 GitHub token"]
    review["逐文件审查代码<br/>标记高信号问题"]
    json["返回结构化 JSON<br/>包含待发布 comment_body"]
    publish["发布 Job 校验结果<br/>同一提交更新评论，新提交另发"]

    start --> load --> full --> review
    review --> json --> publish

    style review fill:#c8e6c9,stroke:#4CAF50
```

两个 Agent 的权限分成“本地运行环境”和“GitHub 仓库资源”两层：

| 能力 | Agent 权限 | 说明 |
|------|------------|------|
| 本地 Shell / 文件 / 测试工具 | 完整 | runner 是一次性环境，可自由构建、测试和分析 |
| PR head checkout | 本地可读写 | 仅影响临时 runner，不会写回仓库 |
| GitHub contents / pull requests | job token 只读 | GitHub token 供 checkout/输入准备；可选 PAT 仅供 checkout 读私有 submodule |
| `gh pr comment` 等写操作 | 无 | Agent 进程不接收 GitHub token 或 PAT |
| 发布审查评论 | 独立发布 Job | 唯一拥有 `pull-requests: write` 的非 Agent job |

Agent 可以修改临时工作区，但既没有可持久化的 Git 凭据，也没有 GitHub 写 token，因此不能把影响推回仓库。

Claude Code 主审拥有完整本地权限；可选 `extra_allowed_tools` 仅声明仓库子目录中的
只读 Git 工具模式，经过 allowlist 校验，不会扩大 GitHub 权限。
Codex 备用链路使用完整本地权限时会绕过其内置 bubblewrap：GitHub 托管 runner 可能无法让
bubblewrap 配置 loopback，导致沙箱初始化先于审查失败。这里不把本地沙箱当作 GitHub
安全边界；真正的边界是独立 runner、只读 job token、无持久化凭据和单独发布 Job。

---

## 让审查器具备执行项目检查的能力

Agent 有完整本地权限，但 runner 只预装通用工具链。需要特定 JDK 版本、Python 依赖或
预构建上游产物的项目，可以通过 `setup_script` 声明一个准备脚本。审查器因此能运行项目
自身的编译与测试，捕获「声明了输出但没有下游读取」「配置缺少必需键」这类只在编译期
暴露的问题。

主审和备用审查各自使用 `agent_timeout_minutes`（默认 45 分钟），包括安装和上传。准备脚本内部时限由 `setup_timeout_minutes` 指定，步骤额外留 2 分钟。备用审查使用 `codex_reasoning_effort` 和 `codex_service_tier`，默认分别为 `medium` 和 `priority`。参见[工作流的可选配置](agentic-options.md)。

若安装是必要条件，设置 `fail_on_setup_error: true`。已声明的脚本缺失、失败或超时时，不执行该任务的模型，也不会因主任务准备失败而切换到备用模型。以下说明为默认行为。

脚本从 PR 的 base commit 读取，当前 PR 无法修改它。但它读取的数据来自 head 工作树，
`pip install -r requirements.txt` 会执行依赖包的 `setup.py`，所以这个来源限制只阻断
一类直接注入，不是安全边界。审查器本来就会执行 head 里的项目代码，增加准备脚本没有
跨越新的边界；真正的边界仍是只读 job token 与不向 Agent 进程注入 GitHub 凭据。

准备脚本不接收任何 secret，执行失败也不终止审查——退出码和日志末尾作为不可信数据
交给 Agent，由它在评论里说明哪些验证没能进行。这与「单个项目测试因缺少工具而未运行
应记录但不单独使审查失败」是同一条约定。

---

## 核心链路规则与合并门禁

核心链路通用规则直接维护在共享 `pr-review/SKILL.md`，所有调用方使用同一固定版本，
无需新增仓库、组织变量或业务规则文件。依据当前代码、接口契约和仓库已有文档，检查入口
中断、商品/资金/权益错位、事件与归因回归、状态口径及关键流程阻塞；未知业务事实列限制，
不猜内部事件或指标定义。正常可达的条件性故障需按证据报告，合法策略变化不自动计问题。

默认 `fail_on_blocker: true`。设为 `false` 时只报告阻塞意见。默认情况下，publisher 发出评论和通知后，`critical_count > 0` 会使稳定的 `pr-review / review` 检查
失败；仅 MAJOR 仍为告警。该门禁不触发模型 fallback，调用方须在分支保护中要求此检查，
并监听 `ready_for_review`，确保草稿转待审后重新执行审查。跟随 `@main` 的消费者在模板合并
后通过新事件使用新版；固定旧 SHA 或独立工作流仍须一次升级。CR 通过不代表线上验收通过。

## 为什么只对少量小问题做增量

增量审查可以减少重复工作，但不能让 Agent 自己从自由文本评论推断截止点。publisher
会在审查评论末尾追加由确定性代码生成的结构化状态标记；下一次运行的准备步骤使用
job 的只读 token 读取评论，只接受 `github-actions` App 发布的最后一个合法标记，并验证
字段类型、计数和历史 head 对当前 head 的祖先关系。原评论正文作为不可信数据写入
`review-history.json`，token 不会传给 Agent。

只有上一轮没有 BLOCKER/MAJOR、恰有 1–3 个 MINOR/NIT 时，准备步骤才生成
`cutoff..head` 增量 diff。reviewer 必须先逐条验证旧问题，再结合当前完整 checkout
检查回归。上一轮已通过、存在重要问题、超过三个小问题、状态缺失/伪造/过期，或 ancestry
不成立时，全部回退到完整 `base...head`。这既避免小修复被反复全量挖问题，也不让评论
成为未经校验的安全边界。

上述控制流由 `scripts/test-pr-review-contract.py` 的离线真值表覆盖，并由 CI 的
`pr-review-contract` job 在每个 PR 上运行。测试直接调用 workflow 使用的 base-pinned
历史准备脚本，同时验证 schema、publisher gate、fallback/artifact 条件和工具 allowlist，
避免实现与临时 `.code-review/` fixture 漂移。

```mermaid
sequenceDiagram
    participant Dev as 开发者
    participant AI as Codex / Claude Code
    participant Pub as 发布 Job

    Dev->>AI: PR opened → 完整 base...head diff
    AI-->>Pub: 结构化审查结果
    Pub-->>Dev: 代发评论 + 结构化历史状态

    Dev->>AI: PR synchronize → 准备步骤认证历史状态
    alt 前序仅有 1–3 个小问题
        Dev->>AI: cutoff..head 增量 + 历史 finding
    else 其它情况
        Dev->>AI: 完整 base...head diff + 可用历史结论
    end
    AI-->>Pub: 结构化审查结果
    Pub-->>Dev: 代发审查评论
```

---

## Skill 系统：AI 的"工作手册"

Agent 的审查行为受 `.claude/skills/` 目录下的 Markdown 文件约束。为避免 PR 自己篡改规则，审查 workflow 从 template 仓库的固定 commit 读取 Skill；可以把 Skill 理解成给 AI 写的 SOP（标准作业流程）。

```mermaid
graph TD
    base["github-comment/SKILL.md<br/>基础规范：语言、格式、链接"]

    pr["pr-review/SKILL.md<br/>范围、审查方法、严重度与输出契约"]
    bug["bug-analyze/SKILL.md<br/>Bug 分析规则"]
    feat["feature-review/SKILL.md<br/>需求评审规则"]
    impl["implement/SKILL.md<br/>代码实现规则"]
    qa["answer-question/SKILL.md<br/>通用问答规则"]

    base --> pr
    base --> bug
    base --> feat
    base --> impl
    base --> qa

    style base fill:#e8eaf6,stroke:#3F51B5,stroke-width:2px
```

`pr-review/SKILL.md` 单文件集中维护信任/发布边界、full/incremental 范围、审查方法、
风险分级和输出契约，避免运行时只加载部分规范。结构化 finding 计数仍必须与评论正文一致。

### 什么问题值得阻止合并？

审查先判断故障是否由本次改动引入或放大，再判断是否必须在合入前修复。能构造出失败测试，只能说明故障存在，不代表实际调用路径能触发它。专项检查标注的等级只供参考。

每条 BLOCKER 都要列出必要条件和能同时成立的依据，说明实际后果、现有校验或恢复措施为什么不足，以及推迟修复会造成什么不可接受的损失。审查者应先尝试反驳，再给出证据和结论。这里不设触发条件数量或频率的硬阈值：

- 多个独立条件巧合才会导致列表排序短暂过时，系统自行恢复且不影响操作：不报告，也不凑成建议。
- 同一次网络中断引起超时、重连、重试和迟到回调，重放证明会覆盖唯一存档且无法恢复：即使罕见也应阻塞。
- 常用路径失效，备用路径能完成操作但有明显代价：通常是 MAJOR。仅影响提示且有明确改善价值的小问题可列为 MINOR。

主备模型使用同一套规则。证据写入 `comment_body`，发布任务沿用既有计数检查，不自动判断证据是否充分。仅 MAJOR 仍为 `REQUEST_CHANGES`，仅 MINOR 仍为 `COMMENT`；本地确认规则不变。

```mermaid
graph LR
    R["🔴 阻塞问题<br/>不改不能合"] --> O["🟠 重要建议<br/>强烈建议改"] --> G["🟢 小问题<br/>改不改都行"]

    style R fill:#ffcdd2,stroke:#f44336
    style O fill:#ffe0b2,stroke:#FF9800
    style G fill:#c8e6c9,stroke:#4CAF50
```

---

## 结构化输出：JSON 驱动下游

Agent 的审查结果是一份结构化 JSON，评论正文也只是其中的待发布数据：

```json
{
  "review_status": "COMPLETE",
  "conclusion": "COMMENT",
  "description": "代码良好，发现 2 个小问题",
  "critical_count": 0,
  "important_count": 0,
  "suggestion_count": 2,
  "comment_body": "## PR 审查……",
  "reviewer": "claude",
  "model": "claude-opus-5-5"
}
```

这个 JSON 通过 CLI 的 JSON Schema 参数约束，并在发布 Job 中再次用 `jq` 校验完成状态、枚举、计数、正文长度和 reviewer/model 组合。只有 `review_status=COMPLETE` 的结果才允许评论和通知步骤消费；`INCOMPLETE` 即使伴随退出码 0 也会触发 fallback 或使最终审查失败。该状态仅用于核心 diff/工作树不可访问或无法完成有意义审查的情况；单个项目测试因 runner 缺少工具或版本而未运行，应在评论中记录，但不会单独使审查失败。

Agent artifact 内含 `comment_body`；reusable workflow 的公开 `structured_output` 会删除正文，但保留 `reviewer` 和 `model`，便于调用方判断实际使用的主链路或 fallback。

```mermaid
flowchart LR
    AI["Codex / Claude Code 输出 JSON"] --> artifact["短期 artifact<br/>跨权限边界传递"]
    artifact --> jq["发布 Job 用 jq 校验"]
    jq --> comment["同一提交更新评论，新提交另发"]
    jq --> summary["GitHub Step Summary<br/>(给人看的日志)"]
    jq --> color["conclusion → 卡片颜色"]
    jq --> desc["description → 卡片正文"]
    jq --> count["*_count → 问题统计"]
    color --> feishu["飞书群通知"]
    desc --> feishu
    count --> feishu

    style AI fill:#fff3e0,stroke:#FF9800
    style comment fill:#c8e6c9,stroke:#4CAF50
    style feishu fill:#c8e6c9,stroke:#4CAF50
```

---

## 飞书通知

飞书通知根据状态拼一张卡片 JSON，再用 curl 发到 Webhook。PR review 为避免高权限发布 job 动态加载可变代码，直接内联已审计的通知逻辑；其它 workflow 仍可复用 `feishu-notify` Composite Action。所有不可信文本都先经 `env` 传入 shell，再由 `jq --arg` 编码：

```mermaid
flowchart LR
    input["输入:<br/>title / description<br/>link_url / status"]
    color{"status?"}
    green["✅ success → 绿色"]
    red["❌ error → 红色"]
    orange["⚠️ warning → 橙色"]
    blue["ℹ️ info → 蓝色"]
    card["拼飞书卡片 JSON"]
    send["curl POST → 飞书 Webhook"]

    input --> color
    color --> green --> card
    color --> red --> card
    color --> orange --> card
    color --> blue --> card
    card --> send

    style green fill:#c8e6c9,stroke:#4CAF50
    style red fill:#ffcdd2,stroke:#f44336
    style orange fill:#ffe0b2,stroke:#FF9800
    style blue fill:#bbdefb,stroke:#2196F3
```

---

## 权限和安全

```mermaid
graph TD
    subgraph review_jobs["Agent Jobs"]
        local["✅ 完整本地执行权限"]
        read["✅ contents / pull-requests: read"]
        no_pat["❌ Agent 进程获取 PAT_TOKEN"]
        no_write["❌ GitHub 写 token"]
    end

    subgraph publish_job["发布 Job（不运行 Agent）"]
        validate["✅ 校验结构化 artifact"]
        pr_write["✅ pull-requests: write"]
        comment["✅ 代发固定目标 PR 评论"]
    end

    subgraph tokens["其它凭据"]
        pat["PAT_TOKEN（可选）<br/>仅 checkout 私有 submodule"]
        ak["ANTHROPIC_API_KEY<br/>Claude 与 Codex 默认凭据"]
        oak["OPENAI_API_KEY（可选）<br/>Codex 独立凭据"]
        fw["FEISHU_WEBHOOK_TOKEN<br/>发飞书通知"]
    end

    review_jobs -->|结构化 artifact| publish_job

    style no_pat fill:#ffcdd2,stroke:#f44336
    style no_write fill:#ffcdd2,stroke:#f44336
    style read fill:#c8e6c9,stroke:#4CAF50
    style pr_write fill:#c8e6c9,stroke:#4CAF50
```

**Agent 对 runner 是高权限的，对 GitHub 仓库资源是只读的。** 即使 Agent 修改了临时 checkout，也没有凭据推送；评论等外部副作用只能经过独立发布 Job。

---

## 新仓库接入清单

给一个新仓库接入这套能力，只需要两步：

```mermaid
flowchart TD
    A["1️⃣ 添加 ci.yml<br/>从模板创建的仓库自带；已有仓库<br/>把它复制到 .github/workflows/"]
    B["2️⃣ 配置 Secrets<br/>最少只需 ANTHROPIC_API_KEY<br/>组织级 Secrets 已覆盖时可跳过"]
    D["🎉 完成<br/>不需要复制 Skill 或脚本<br/>不需要改项目代码<br/>纯配置，PR 一提就自动审查"]

    A --> B --> D

    style D fill:#c8e6c9,stroke:#4CAF50,stroke-width:2px
```

---

## 不只是 Code Review

虽然本文聚焦 Code Review，但同一套架构还支撑了其他几个能力：

```mermaid
flowchart TD
    subgraph issue_created["Issue 被创建"]
        ic_event["issues: opened"]
        ic_dispatch["issue-dispatch.yml"]
        ic_event --> ic_dispatch
        ic_dispatch --> bug["🐛 bug-analyze<br/>分析根因、评估严重程度<br/>简单 bug 直接提修复 PR"]
        ic_dispatch --> feat["📋 feature-review<br/>评估业务价值、预估成本<br/>列出技术风险和待澄清问题"]
        ic_dispatch --> ans1["💬 answer-question<br/>当一般咨询处理"]
    end

    subgraph issue_comment["Issue 下有人评论"]
        comment_event["issue_comment: created"]
        comment_event --> impl_kw{"/impl 或 ok"}
        comment_event --> ask_kw{"/ask 或 /?"}
        impl_kw --> impl["⚡ implement<br/>读 Issue 讨论，写代码，提 PR"]
        ask_kw --> ans2["💬 answer-question<br/>基于代码库回答问题"]
    end

    subgraph pr_event["PR 被创建或更新"]
        pr_trigger["pull_request:<br/>opened / synchronize / reopened / ready_for_review"]
        pr_trigger --> review["🔍 pr-review<br/>自动审查代码质量"]
    end

    style review fill:#c8e6c9,stroke:#4CAF50,stroke-width:2px
    style bug fill:#ffcdd2,stroke:#f44336
    style feat fill:#e1bee7,stroke:#9C27B0
    style impl fill:#bbdefb,stroke:#2196F3
```

---

## 总结

几个关键的设计决策：

- **模板仓库 + Reusable Workflow** — 改一处，全局生效，多仓库接入成本极低
- **Skill = Markdown SOP** — AI 的行为规则以 Markdown 定义，任何人都能读懂和修改
- **完整范围优先、可信小增量** — 仅经认证的 1–3 个小问题修复走增量，其余覆盖完整 PR diff
- **结构化输出** — JSON Schema 让 AI 的结果可编程，驱动通知和统计
- **权限分层** — Agent 对临时 runner 高权限、对 GitHub 只读；副作用集中到确定性发布 Job
- **主备隔离** — Claude Code 优先，失败时 Codex 在新 runner 上接手，避免环境污染
- **软失败可见** — Claude Code 即使以 0 退出，只要结构化 `review_status` 为 `INCOMPLETE`，也会触发 fallback，不依赖自由文本正则猜测
- **高信号策略** — 宁可漏报也不误报，维护团队对自动审查的信任
