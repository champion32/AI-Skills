# AI-Skills

面向 Cursor 等 AI IDE 的 Agent Skill 合集：声明式 `SKILL.md` 编排 + 本地脚本执行，源码与密钥始终留在本地。

| Skill | 说明 |
|-------|------|
| [performance-profiler](./skills/performance-profiler/) | 基于 [Perfetto](https://perfetto.dev/) 的 Android 性能自动化诊断 |

---

## performance-profiler

用户用自然语言描述卡顿场景 → Agent 在真机采集 Trace → Python 脚本提纯 JSON 指纹 → Agent 按需读源码 → 输出带引用的诊断报告与修复建议。

### 核心技术方案

本方案用 **Skill 目录**（`SKILL.md` + `scripts/2_trace_filter.py`）完成「真机采样 → 内核提纯 → 源码定责 → 可执行修复」闭环，**源码与密钥始终留在本地**。

#### 设计原则

| 原则 | 说明 |
|------|------|
| 底座与智能分离 | 确定性工作（adb 命令、SQL 查询）交给脚本/契约；推理与读码交给 IDE Agent |
| 最小文件集 | `skills/performance-profiler/` 含 SKILL 契约与分析脚本 |
| 声明式编排 | 用 `SKILL.md` 规定步骤顺序、禁令与交付格式，无需额外 Shell 管线 |
| 按需读源码 | Agent 按 JSON 线索精准打开相关 `.kt` / `.java` / `.xml`，不全量外传 |
| 可落地修复 | 诊断结论须带文件路径 + 代码片段，并询问是否直接在 IDE 内改码 |

#### 整体架构

```mermaid
flowchart TB
    U[用户自然语言] --> A[IDE Agent + SKILL.md]
    A --> P1[Phase 1: adb 采集 Trace]
    P1 --> P2[Phase 2: scripts/2_trace_filter.py]
    P2 -->|JSON 指纹| P3[Phase 3: 项目内源码溯源]
    P3 --> P4[Phase 4: 诊断报告 + 修复建议]
    P4 --> Q{用户确认}
    Q -->|是| M[Agent 直接修改源码]
    Q -->|否| U
```

一句话：**用户说一句话 → Agent 按 SKILL 在真机采 Trace → Python 脚本 SQL 提纯为 JSON → Agent 顺线索读源码 → 交付带引用的修复方案。**

---

#### Phase 1：Trace 采集（14 步 adb 流程）

由 Agent 逐步执行 `SKILL.md` 中的命令，**不可合并、不可跳过**。本阶段是唯一允许与用户交互的阶段。

**关键机制：**

1. **包名推导**：用户指定 > 扫描 `build.gradle(.kts)` 的 `applicationId`；多模块或动态变量则暂停询问。
2. **采集时长**：从用户话术解析（如「抓 8s」→ 8 秒），默认 10 秒；仅用于 `sleep`，**不写入** Perfetto 配置。
3. **Config 模式（优先）**：生成 `/tmp/trace_config.pbtxt`（不污染工程目录），内含：
   - `linux.ftrace`：11 类 atrace（sched/freq/gfx/view/binder 等）
   - `android.surfaceflinger.frametimeline`：帧级归因（Android 12+）
   - `android.packages_list`：包名 → UID 映射（进程决议必需）
   - `linux.perf` + `target_cmdline`：定向 Callstack Sampling（Android 15+）
   - `duration_ms: 600000`：10 分钟安全上限，实际时长由 `pkill -INT` 控制
4. **降级模式**：`pidof perfetto` 无输出时，改用命令行 atrace 类别采集（无 Frame Timeline / Callstack Sampling）。
5. **用户复现窗口**：探针就绪后**必须**通知用户立刻操作复现卡顿，再静默 `sleep N` 秒，最后 `pkill -INT` 停止并 `adb pull` 到 `./temp_issue.perfetto-trace`。

---

#### Phase 2：协议解析（`scripts/2_trace_filter.py`）

将二进制 `.perfetto-trace` 转为 Agent 可消费的 **结构化 JSON**（stdout）；进度与 SQL 原始行在 stderr，避免污染 JSON 解析。

**六步 SQL 管线：**

| 步骤 | 内容 | 数据表 / 数据源 | 渐进增强 |
|------|------|----------------|----------|
| 1 | 包名 → PID 决议 | `process` + `package_list` | 必需 |
| 2 | Top 3 卡顿帧（`Choreographer#doFrame` > 16.6ms） | `slice` + `thread` | 必需 |
| 3 | 主线程 OS 调度状态（Running / 等 CPU / I/O 阻塞） | `thread_state` | 必需 |
| 4 | 卡顿帧内子 slice 下探，过滤框架噪音，锁定嫌疑业务方法 | `descendant_slice` + `args` | 必需 |
| 5 | Frame Timeline 帧级归因（App / SF / GPU） | `actual_frame_timeline_slice` | Android 12+，不可用则跳过 |
| 6 | Callstack Sampling，输出 `[APP]` / `[FWK]` 调用链 | `perf_sample` + `stack_profile_*` | Android 15+，不可用则跳过 |

**`status` 与后续动作：**

| status | 含义 | Agent 行为 |
|--------|------|-----------|
| `perfect` | 采集窗口内无超时帧 | 告知用户，询问是否重新采集 |
| `error` | Trace 损坏、找不到进程等 | 终止并报告 `message` |
| `anomaly_detected` | 检测到卡顿 | **完整展示 JSON** 供用户核验，再进入 Phase 3 |

**`anomaly_detected` 时 JSON 关键字段：**

| 字段 | 诊断用途 |
|------|----------|
| `anomalous_frame_cost_ms` | 最差帧耗时（ms） |
| `suspect_root_cause_methods` | 主线程嫌疑方法（含 slice args 上下文） |
| `thread_os_states` | 区分「算太多」vs「等太久」（CPU 抢占 / I/O / 锁） |
| `blocked_functions` | 内核阻塞函数（如 Binder、futex） |
| `frame_timeline_jank` | App Deadline Missed 等帧级定责 |
| `callstack_chains` | `[APP]` 标记的 CPU 采样调用链（首要分析对象） |
| `top_jank_frames` | Top 3 帧概览，判断偶发 vs 持续卡顿 |

---

#### Phase 3：源码溯源

Agent 禁止在未读源码前输出结论。根据 Phase 2 JSON，在**当前 Android 工程**内搜索并深度阅读：

- 从 `suspect_root_cause_methods`、`callstack_chains` 提取类名 / 方法名
- 结合 `thread_os_states` 判断是 CPU 密集、I/O 阻塞还是锁竞争
- 结合 `frame_timeline_jank` 确认是否为应用自身 deadline miss
- 可读 `.kt`、`.java`、相关 `.xml` 布局

---

#### Phase 4：诊断交付

读完源码后，报告须包含四部分：

1. **肇事片段** — 文件路径 + 行号 + 代码引用
2. **根因剖析** — Trace 数据与源码逻辑交叉解释
3. **重构建议代码** — 基于真实源码的可直接应用修改
4. **用户确认** — 「需要我帮你直接修改代码吗？」

---

#### Agent 行为禁令（SKILL 强制约束）

1. 解析出 JSON 后**必须**先完整展示给用户核验，**禁止**输出 SQL 中间过程数据。
2. **禁止**未读源码就下诊断结论。
3. **禁止**仅甩 `ui.perfetto.dev` 链接而不给源码级分析与修复代码。
4. Phase 1 步骤 10（通知用户复现卡顿）**不可跳过**；Perfetto 配置**不可**写入项目目录（须用 `/tmp/`）；`duration_ms` **必须**固定 600000。

---

#### 单独运行分析脚本（跳过采集）

若已有 Trace 文件，可直接执行 Phase 2：

```bash
python3 .cursor/skills/performance-profiler/scripts/2_trace_filter.py ./your.trace com.example.app
```

标准输出为 JSON；stderr 为分析进度。

## 仓库结构

```
AI-Skills/
├── skills/
│   └── performance-profiler/
│       ├── SKILL.md                    # Agent 行为契约
│       └── scripts/
│           ├── 2_trace_filter.py       # Trace SQL 分析脚本
│           └── trace_processor_shell   # 本地 TraceProcessor 引擎（可选）
├── requirements.txt                    # Python 依赖
├── .gitignore
└── README.md
```

Trace 采集产物默认落在 **Android 项目根目录** 的 `./temp_issue.perfetto-trace`（已加入 `.gitignore`）。

## 环境依赖

- **adb**：Android SDK Platform Tools
- **python3**：建议 3.8+
- **perfetto** Python 库：`pip3 install -r requirements.txt`
- **真机**：USB 调试已开启；首次运行 TraceProcessor 可能需联网下载解析引擎

## 部署到 Android 项目

### 1. 安装 Skill（项目级，推荐）

将整个 skill 目录复制到 Android 工程的 Cursor skills 路径：

```bash
mkdir -p /path/to/your-android-project/.cursor/skills
cp -R skills/performance-profiler /path/to/your-android-project/.cursor/skills/
```

安装后目录应为：

```
your-android-project/
└── .cursor/
    └── skills/
        └── performance-profiler/
            ├── SKILL.md
            └── scripts/
                └── 2_trace_filter.py
```

**个人级安装**（所有项目可用）：复制到 `~/.cursor/skills/performance-profiler/`，并将 `SKILL.md` 内脚本路径中的 `.cursor/skills/performance-profiler` 替换为 `~/.cursor/skills/performance-profiler`。

| IDE | 项目级路径 | 个人级路径 |
|-----|-----------|-----------|
| Cursor | `.cursor/skills/performance-profiler/` | `~/.cursor/skills/performance-profiler/` |
| Claude Code | `.agent/skills/performance-profiler/` | 按 IDE 文档配置 |

### 2. 安装 Python 依赖

在 Android 项目或本机任意目录执行：

```bash
pip3 install -r /path/to/AI-Skills/requirements.txt
```

### 3. 唤起示例

在 IDE Agent 对话中说：

- 「帮我抓个 8s 的 Trace 诊断下」
- 「抓 5s Trace 看看滑动为啥卡」
- 「帮我抓个 Trace 看看」（默认 10 秒）

## 许可与参考

方案设计与脚本逻辑来源于 **木子予彤** 的公开分享。本仓库仅供学习与个人项目集成。

- [基于 Perfetto 与 AI 的 Android 性能自动化诊断方案](https://juejin.cn/post/7626221360093265929)
- [Android 性能诊断 V2：基于 Agent Skill 的原生 IDE 融合架构](https://juejin.cn/post/7625977138299813898)
