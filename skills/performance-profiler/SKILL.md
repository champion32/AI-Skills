---
name: Android 性能靶向诊断 (Performance Trace Profiler)
description: 当用户提出优化 Android 页面滑落卡顿、抓取底层 Trace 查找耗时点等诉求时自动被唤起。触发示例：帮我抓个 5s 的 Trace 看看滑动掉帧、抓 10s 诊断找找卡顿元凶。
---

# 绝对禁令

1. **必须透明化展示核心 JSON 特征**：在解析出最终指纹时，第一时间通过 ```json 向用户毫无保留地展示供其核验，但**严禁**吐出中间过程的繁杂跑库数据。
2. **严禁无源码回话**：在定位并阅读过相关源码之前，禁止输出诊断结论。
3. **严禁建议 ui.perfetto.dev**：除非你同时给出了源码级分析和修复代码，否则禁止提供该链接。

---

# Phase 1: Trace 采集

> 本阶段是唯一允许与用户交互的阶段。每个步骤必须严格按顺序执行，不得合并、不得跳过、不得自行推断"已完成"。
> 每个步骤执行前，须先向用户输出对应的「进度提示」，再执行命令。

**步骤 1：设备检测**
> 进度提示：输出 "🔍 **[1/14] 正在检测 Android 设备连接状态...**"

执行 `adb devices`。若无在线设备直接终止流程并告知用户；若有多台设备，列出序列号并询问用户选定目标。

---

**步骤 2：推导目标包名**
> 进度提示：输出 "📦 **[2/14] 正在推导目标应用包名...**"

按以下优先级确定包名：
1. 如果用户消息中已明确给出包名（如 `com.xxx.xxx`），直接使用。
2. 否则搜索项目中所有 `build.gradle` / `build.gradle.kts`，查找 `applicationId`：
   - 全项目只有 1 个明文 `applicationId`：直接使用。
   - 有多个或使用了动态变量：**立刻停止**，列出找到的信息，询问用户指定包名，等待回复后再继续。

---

**步骤 3：确定采集时长**
> 进度提示：输出 "⏱️ **[3/14] 正在确认采集时长...**"

从用户消息中提取采集时长（如"抓 8s" → 8 秒），未指定时默认 **10 秒**。此时长仅用于步骤 11 的 `sleep`，不写入配置文件。

---

**步骤 4：生成探针配置文件**
> 进度提示：输出 "⚙️ **[4/14] 正在生成 Perfetto 探针配置（包名: <包名>，时长: <时长>s）...**"

将步骤 2 确定的包名填入下方模板的 `target_cmdline` 字段。**其余所有内容一字不改**，写入 **`/tmp/trace_config.pbtxt`**（系统临时目录，不污染项目工程）。

> ⚠️ 以下探针配置模板为固定内容，不得增删任何字段！
> - `duration_ms` 固定 `600000`（10 分钟安全上限），由步骤 12 的 `pkill -INT` 控制实际采集时长。
> - 唯一需要替换的是 `target_cmdline` 的值。

```protobuf
buffers {
    size_kb: 65536
    fill_policy: RING_BUFFER
}
data_sources {
    config {
        name: "linux.ftrace"
        ftrace_config {
            atrace_categories: "sched"
            atrace_categories: "freq"
            atrace_categories: "idle"
            atrace_categories: "am"
            atrace_categories: "wm"
            atrace_categories: "gfx"
            atrace_categories: "view"
            atrace_categories: "binder_driver"
            atrace_categories: "hal"
            atrace_categories: "dalvik"
            atrace_categories: "memory"
            ftrace_events: "sched/sched_switch"
        }
    }
}
data_sources {
    config {
        name: "android.surfaceflinger.frametimeline"
    }
}
data_sources {
    config {
        name: "android.packages_list"
    }
}
data_sources {
    config {
        name: "linux.perf"
        perf_event_config {
            timebase {
                counter: SW_CPU_CLOCK
                frequency: 500
                timestamp_clock: PERF_CLOCK_MONOTONIC
            }
            callstack_sampling {
                kernel_frames: false
            }
            target_cmdline: "<替换为步骤2的包名>"
        }
    }
}
data_sources {
    config {
        name: "linux.process_stats"
        process_stats_config {
            scan_all_processes_on_start: true
            record_thread_names: true
        }
    }
}
duration_ms: 600000
```

---

**步骤 5：清理设备旧数据**
> 进度提示：输出 "🧹 **[5/14] 正在清理设备端旧 Trace 文件...**"

执行：`adb shell rm -f /data/misc/perfetto-traces/app.trace`

---

**步骤 6：推送配置文件到设备**
> 进度提示：输出 "📤 **[6/14] 正在将探针配置推送到设备...**"

通过 stdin 重定向将配置写入设备：
`adb shell "cat > /data/local/tmp/trace_config.pbtxt" < /tmp/trace_config.pbtxt`

写入成功后，立即删除本地临时文件（不留垃圾）：`rm -f /tmp/trace_config.pbtxt`

---

**步骤 7：在后台启动 perfetto**
> 进度提示：输出 "🚀 **[7/14] 正在启动 Perfetto 性能探针...**"

执行（`>/dev/null 2>&1 &` 在引号外部，将 adb 进程放到本机后台）：
`adb shell "cat /data/local/tmp/trace_config.pbtxt | perfetto --txt -c - -o /data/misc/perfetto-traces/app.trace" >/dev/null 2>&1 &`

> 由于 `duration_ms: 600000`，perfetto 会持续运行最长 10 分钟，不会自动退出。

---

**步骤 8：等待 perfetto 初始化**
> 进度提示：输出 "⏳ **[8/14] 等待探针初始化（2秒）...**"

执行：`sleep 2`

---

**步骤 9：检查 perfetto 进程是否存活**
> 进度提示：输出 "🔎 **[9/14] 正在验证探针进程存活状态...**"

执行：`adb shell pidof perfetto`

- **有 PID 输出**：记录为 **Config 模式**，继续步骤 10。
- **无 PID 输出**：记录为**降级模式**，先清理再启动降级命令：
  1. `adb shell rm -f /data/misc/perfetto-traces/app.trace`
  2. `adb shell "perfetto -o /data/misc/perfetto-traces/app.trace sched freq idle am wm gfx view binder_driver hal dalvik memory" >/dev/null 2>&1 &`
  3. `sleep 1`
  然后继续步骤 10。

---

**步骤 10：【必须执行】通知用户开始复现卡顿**
> ⚠️ 此步骤是整个流程最关键的用户交互节点。
> **必须完整输出以下内容后，才能继续步骤 11。不得跳过，不得与任何步骤合并。**

向用户输出：

```
🟢 [10/14] 性能探针已就绪！

• 采集模式：Config 模式（含 Frame Timeline + Callstack Sampling）/ 命令行降级模式
• 目标应用：<包名>
• ⏱️ 采集倒计时：<步骤3的时长> 秒

👉 请 立刻 在手机上操作，复现您想诊断的卡顿场景！
   （如：快速滑动列表、打开目标页面、触发卡顿动作等）

采集将在 <时长> 秒后自动停止，无需手动操作。
```

---

**步骤 11：等待采集结束**
> 此步骤静默等待，不得输出任何内容。

执行：`sleep <步骤3的时长（秒）>`

---

**步骤 12：停止 perfetto**
> 进度提示：输出 "🛑 **[12/14] 采集窗口结束，正在停止探针...**"

执行：`adb shell pkill -INT perfetto`

---

**步骤 13：等待数据落盘**
> 进度提示：输出 "💾 **[13/14] 正在等待性能数据写入磁盘（2秒）...**"

执行：`sleep 2`

清理设备端临时配置文件：`adb shell rm -f /data/local/tmp/trace_config.pbtxt`

---

**步骤 14：拉取 Trace 文件**
> 进度提示：输出 "📥 **[14/14] 正在将 Trace 文件拉取到本地...**"

执行：`adb pull /data/misc/perfetto-traces/app.trace ./temp_issue.perfetto-trace`

---

# Phase 2: 协议解析

> 进度提示：输出 "🔬 **[Phase 2] 正在运行六步 SQL 分析管线，提取性能指纹...**"

执行以下命令（包名换成步骤 2 推导出的实际包名）：
```bash
python3 .cursor/skills/performance-profiler/scripts/2_trace_filter.py ./temp_issue.perfetto-trace "<包名>"
```

根据返回 JSON 的 `status` 字段处理：
- `perfect`：告知用户本次窗口未检测到卡顿帧，询问是否重新采集。
- `error`：终止流程，报告错误信息。
- `anomaly_detected`：**立即使用 ```json 代码块将完整 JSON 输出给用户核验**，并告知："这是从内核中提纯的卡顿指纹，我正在顺这些指纹下潜至最深层的代码网寻找原凶..."，随后进入 Phase 3。

---

# Phase 3: 源码溯源

> 进度提示：输出 "🕵️ **[Phase 3] 正在深度溯源相关业务代码，请稍候...**"
> 本阶段禁止向用户输出任何未经证实的猜测或半成品推演。

基于 JSON 中以下字段，自主在项目中搜索并深度阅读所有相关源码（`.kt` / `.java` / `.xml`）：

| JSON 字段 | 线索类型 | 诊断价值 |
|-----------|---------|---------|
| `suspect_root_cause_methods` | 主线程耗时方法名 | 定位卡顿函数 |
| `thread_os_states` | CPU 调度微状态 | 判断 I/O 阻塞 / 锁等待 / CPU 抢占 |
| `callstack_chains` | 函数级 CPU 调用链 | `[APP]` 标记的调用链是首要分析对象 |
| `frame_timeline_jank` | 帧级卡顿归因 | App / GPU / SurfaceFlinger 定责 |
| `top_jank_frames` | Top 3 卡顿帧 | 偶发 vs 持续性卡顿 |

---

# Phase 4: 诊断交付

完成 Phase 3 全部源码阅读后，输出诊断报告：

1. **肇事片段**：精确引用源码，标注文件路径和行号。
2. **根因剖析**：结合 Trace 数据和源码逻辑，分析为什么这些代码构成瓶颈。
3. **重构建议代码**：基于真实源码给出可直接应用的修改方案。
4. **用户确认**："需要我帮你直接修改代码吗？"

---

# 失败准则

满足以下任一条件即判定为失败，必须立即纠正：

- 未完整输出步骤 10 的复现通知，就直接执行步骤 11 的 sleep。
- 自行推断 perfetto "已完成"或"已退出"而跳过步骤 10-13 中的任何步骤。
- 将配置文件写入项目目录而非 `/tmp/` 系统临时目录。
- 修改了配置模板中除 `target_cmdline` 以外的任何字段。
- 将 `duration_ms` 设为用户指定的采集时长（必须固定为 `600000`）。
- 未在项目中搜索和阅读源码就输出了诊断结论。
- 未将 JSON 特征展示给用户核验就直接进入源码分析。
- 诊断报告中未包含真实源码引用（文件路径 + 代码片段）。
