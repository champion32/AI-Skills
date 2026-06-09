# ============================================================================
# 2_trace_filter.py — Perfetto Trace 六步 SQL 分析管线
# ============================================================================
#
# 【这个脚本是干什么的？】
#   输入：一个 .perfetto-trace 二进制文件
#   输出：一个 JSON 字符串（打印到 stdout），包含卡顿帧的诊断特征
#
#   脚本内部用 Perfetto 的 Python 库打开 trace 文件，然后执行 6 步 SQL 查询，
#   从海量原始数据中层层筛选出"导致卡顿的嫌疑方法"，最终组装成结构化 JSON。
#
# 【最简六步分析法】
#   步骤 1: 进程决议 —— 利用 package_list 表基于包名和 UID 推导真实的冷/热启动 PID
#   步骤 2: 帧级筛选 —— 找到最卡的 Top 3 帧（Choreographer#doFrame > 16.6ms）
#   步骤 3: OS 调度状态 —— 看看卡顿时主线程在干嘛（跑着/等 CPU/被 I/O 卡住/睡眠）
#   步骤 4: 调用栈下探 —— 在最差帧的子 slice 中找到真正耗时的业务方法
#   步骤 5: Frame Timeline —— Android 12+ 的帧级归因（App 的锅还是系统的锅）
#   步骤 6: Callstack Sampling —— Android 15+ 的函数级 CPU 热点（精确到哪个方法最耗 CPU）
#
# 【输出 JSON 的三种 status】
#   "perfect"          —— 没有检测到任何卡顿帧，系统很流畅
#   "error"            —— 脚本运行出错（文件损坏、环境缺失等）
#   "anomaly_detected" —— 检测到卡顿，附带完整诊断数据
#
# 【运行方式】
#   python3 .cursor/skills/performance-profiler/scripts/2_trace_filter.py ./temp_issue.perfetto-trace com.example.app
# ============================================================================

import sys, json
from perfetto.trace_processor import TraceProcessor

def perform_deep_dive(trace_path, package_name):
    """
    核心分析函数：接收 trace 文件路径和目标应用包名，执行八步 SQL 分析。
    所有进度信息打印到 stderr（不影响 JSON 输出的解析）。

    参数：
      trace_path:    .perfetto-trace 文件路径
      package_name:  目标应用包名（如 com.example.app）
                     脚本内部通过左外连接 trace 文件的 process 和 package_list 表自动决议 PID。
    """
    sys.stderr.write(f"[Python 引擎层] 正在装载 Perfetto 解析器 (若出现进度条属于首次下载环境，请耐心等待)...\n")
    sys.stderr.flush()

    try:
        tp = TraceProcessor(trace=trace_path)
    except Exception as e:
        sys.stderr.write(f"\n[运行异常] TraceProcessor 启动失败！若因网络导致下载超时，请参考上一节手册挂载终端代理后重试。\n错误堆栈: {str(e)}\n")
        print(json.dumps({"status": "error", "message": "内核解析引擎拉起异常，请检查网络下载或文件权限。"}, ensure_ascii=False))
        sys.exit(1)

    sys.stderr.write(f"[Python 引擎层] 引擎挂载成功，正在剥离分析异常调用栈...\n")
    sys.stderr.flush()

    # ========== 步骤 1/8: 智能通过包名寻找目标进程 PID ==========
    sys.stderr.write(f"\n[Python 引擎层] [步骤 1/8] 正在通过 UID 层级特征推断目标进程 PID...\n")
    target_pids = []

    # 进行系统级的大规模 SQL 特征检索 (通过 android.packages_list 映射及其它特征兜底)
    try:
        query_pid = f"""
            SELECT DISTINCT process.pid
            FROM process
            LEFT JOIN package_list ON process.uid = package_list.uid
            WHERE process.name = '{package_name}'
               OR package_list.package_name = '{package_name}'
        """
        for r in tp.query(query_pid):
            if r.pid is not None and r.pid > 0 and r.pid not in target_pids:
                target_pids.append(r.pid)
                
        if not target_pids:
            sys.stderr.write(f"\n[运行异常] Trace 中未找到包名 '{package_name}' 相关的任何进程。请确认记录期间该应用是否处于活跃状态。\n")
            print(json.dumps({"status": "error", "message": f"未能在 Trace 中定位到目标应用 ({package_name})。请确保采集期间应用已被正确启动。"}, ensure_ascii=False))
            sys.exit(1)
            
        sys.stderr.write(f"[Python 引擎层] [OK] 智能解析包名 '{package_name}' 命中以下 PID: {target_pids}\n")
    except Exception as e:
        sys.stderr.write(f"\n[运行异常] PID 决议查询失败: {str(e)}\n")
        print(json.dumps({"status": "error", "message": f"基于包名推导进程标识过程异常。"}, ensure_ascii=False))
        sys.exit(1)

    # ========== 步骤 2/8: 帧级筛选（Top 3 卡顿帧） ==========
    #
    # 【原理】Android 的每一帧都由 Choreographer#doFrame 驱动。
    # 正常情况下一帧应在 16.6ms 内完成（60fps）。超过 16.6ms 说明这一帧"卡了"。
    # 我们找出最卡的 3 帧（按耗时降序），最差的那帧作为后续所有分析的焦点。
    #
    # 【查询模式】
    #   指定 PID 模式：SQL 中直接用 process.pid IN (...) 过滤目标进程的卡顿帧

    # 【SQL 解读】
    #   - slice 表存储了所有 trace event（可以理解为"时间段"）
    #   - thread_track 和 thread 表用于关联到具体线程
    #   - process 表用于关联到进程，获取进程名和 upid
    #   - is_main_thread = 1 确保只看主线程（UI 线程）
    #   - dur > 16600000 纳秒 = 16.6 毫秒（一帧的预算时间）
    sys.stderr.write(f"\n[Python 引擎层] [步骤 2/8] 正在提取 UI 线程超时重绘帧 (Top 3)...\n")
    sys.stderr.flush()

    # ---- 指定 PID 模式：SQL 层直接用 process.pid 限定目标进程 ----
    pid_list = ','.join(str(p) for p in target_pids)
    sys.stderr.write(f"[Python 引擎层] 检索卡顿: 针对已决议 PID ({pid_list}) 进行帧序拉取\n")
    query_jank = f"""
        SELECT slice.id, slice.name, slice.dur AS dur_ns, slice.dur / 1000000.0 AS ms,
               thread.utid, slice.ts, process.name AS process_name, process.upid
        FROM slice
        JOIN thread_track ON slice.track_id = thread_track.id
        JOIN thread ON thread_track.utid = thread.utid
        JOIN process ON thread.upid = process.upid
        WHERE slice.name LIKE 'Choreographer#doFrame%'
          AND slice.dur > 16600000
          AND thread.is_main_thread = 1
          AND process.pid IN ({pid_list})
        ORDER BY slice.dur DESC LIMIT 3;
    """
    jank_frames = list(tp.query(query_jank))

    if not jank_frames:
        sys.stderr.write(f"[Python 引擎层] [分析完成] 目标 PID ({pid_list}) 在 trace 中无卡顿帧！系统极其平滑。\n")
        sys.stderr.flush()
        print(json.dumps({"status": "perfect"}))
        return

    # target_process 直接使用外层传入的精准 target_package_name
    target_process = package_name

    # 此时 jank_frames 确定
    jank = jank_frames[0]
    sys.stderr.write(f"[Python 引擎层] [OK] 该进程 Top {len(jank_frames)} 卡顿帧，最差帧: {jank.name} (耗损 {round(jank.ms,2)}ms)\n")
    for i, f in enumerate(jank_frames):
        display_name = package_name if not f.process_name or f.process_name in ["<pre-initialized>", "zygote64"] else f.process_name
        sys.stderr.write(f"  -> [Top {i+1}]: {f.name} ({round(f.ms,2)}ms) [进程: {display_name}]\n")

    # ========== 步骤 3/8: OS 调度状态分析 ==========
    #
    # 【原理】线程卡住不一定是在"跑代码"，也可能是在"等资源"。
    # thread_state 表记录了线程在每个时刻的 CPU 调度状态：
    #   - Running：线程正在 CPU 上执行代码（真正在干活）
    #   - R（Runnable）：线程想跑但 CPU 被其他线程占了（在排队）
    #   - R+（Preempted）：线程正在跑但被更高优先级的线程抢走了 CPU
    #   - S（Sleeping）：线程主动睡眠（等锁、等信号、等 I/O 完成通知）
    #   - D（Uninterruptible Sleep）：不可中断睡眠，通常是磁盘 I/O 阻塞
    #
    # 如果卡顿期间大量时间花在 D 状态 + io_wait=1，说明主线程在做磁盘读写。
    # 如果大量时间花在 R 状态，说明 CPU 太忙，主线程抢不到时间片。
    # HAVING SUM(dur)/1000000.0 > 0.1 过滤掉不到 0.1ms 的微量状态，减少噪音。
    sys.stderr.write(f"\n[Python 引擎层] [步骤 3/8] 计算卡顿区间的 OS 调度内幕 (I/O 阻塞/线程抢夺)...\n")
    sys.stderr.flush()

    query_state = f"""
        SELECT state, SUM(dur)/1000000.0 AS ms, io_wait, IFNULL(GROUP_CONCAT(DISTINCT blocked_function), 'none') as kernel_blocks
        FROM thread_state
        WHERE utid = {jank.utid}
          AND ts >= {jank.ts}
          AND ts <= {jank.ts + jank.dur_ns}
        GROUP BY state, io_wait
        HAVING SUM(dur)/1000000.0 > 0.1;
    """

    state_map = {"Running": "有效算力调用", "R": "等 CPU 分配", "R+": "被抢占后等 CPU", "S": "软挂起睡眠态", "D": "不中断型 I/O 阻塞"}
    blocking_states = []
    blocked_functions = []   # 独立记录内核阻塞函数（blocked_function 字段有值时）
    sys.stderr.write("[Python 引擎层] 提取到的 OS 调度底层挂起向量行数据:\n")
    for r in tp.query(query_state):
        sys.stderr.write(f"  -> [步骤 3 SQL 原始返回行]: {r.__dict__}\n")
        info = f"CPU内核调度向量: '{state_map.get(r.state, r.state)}', 细分耗时 {round(r.ms,2)} ms"
        if hasattr(r, 'kernel_blocks') and r.kernel_blocks is not None and str(r.kernel_blocks) != "none":
            info += f" [底层内核诊断：探测到阻塞函数链 -> {r.kernel_blocks}]"
            # blocked_function 记录了线程被阻塞时 CPU 停在哪个内核函数上
            # 例如 binder_thread_read（等 Binder 返回）、SyS_futex（等锁）、
            # do_page_fault（内存页错误）、__wait_rcu_gp（等 RCU 同步）等
            # 这个信息对诊断 I/O 阻塞和锁竞争非常有价值
            for bf in str(r.kernel_blocks).split(','):
                bf = bf.strip()
                if bf and bf != 'none':
                    blocked_functions.append(f"{bf} ({r.state}, {round(r.ms,2)}ms)")
        elif r.io_wait == 1:
            info += " [底层内核诊断：监测到重度 I/O_WAIT 同步等待]"
        blocking_states.append(info)

    if blocked_functions:
        sys.stderr.write(f"[Python 引擎层] [OK] 发现 {len(blocked_functions)} 个内核阻塞函数:\n")
        for bf in blocked_functions:
            sys.stderr.write(f"  -> [blocked_function]: {bf}\n")
    sys.stderr.write(f"[Python 引擎层] [OK] 成功解析底层微状态，排队被剥夺占用 {len(blocking_states)} 条特征\n")

    # ========== 步骤 4/8: 调用栈下探 + args 关联 ==========
    #
    # 【原理】步骤 1 找到了卡顿帧（Choreographer#doFrame），但这只是"外壳"。
    # 真正导致卡顿的代码藏在 doFrame 的子 slice 里面。
    #
    # descendant_slice(jank.id) 是 Perfetto 内置函数，返回指定 slice 的所有后代节点。
    # 我们从中筛选出耗时超过阈值（帧总耗时的 5%，至少 1ms）的子节点。
    #
    # 过滤掉 Android 框架自身的通用方法（traversal/measure/layout/draw/inflate 等），
    # 这些方法虽然耗时但不是用户可控的，我们要找的是业务代码。
    #
    # 同时关联 slice 的 args 表，提取附加上下文（如 view type、adapter position），
    # 帮助 AI 更精确地定位问题。
    sys.stderr.write(f"\n[Python 引擎层] [步骤 4/8] 下探调用栈，锁定真实肇事的业务代码树节点...\n")
    sys.stderr.flush()

    threshold_ns = max(1000000, int(jank.ms * 1000000 * 0.05))
    query_children = f"""
        SELECT id, name, dur/1000000.0 AS ms FROM descendant_slice({jank.id})
        WHERE dur > {threshold_ns}
          AND name NOT IN ('traversal', 'measure', 'layout', 'draw', 'inflate', 'Record View#draw()', 'animation', 'animator', 'ViewRootImpl#draw')
          AND name NOT LIKE 'Choreographer#%'
          AND name NOT LIKE '%android.widget.%'
          AND name NOT LIKE '%android.view.%'
          AND name NOT LIKE '%androidx.%'
          AND name NOT LIKE '%com.android.%'
          AND name NOT LIKE 'DrawFrame%'
          AND name NOT LIKE 'syncFrameState%'
          AND name NOT LIKE 'flush commands%'
          AND name NOT LIKE 'eglSwap%'
        ORDER BY dur DESC LIMIT 12;
    """

    children_rows = list(tp.query(query_children))
    sys.stderr.write("[Python 引擎层] 提取到的下探调用栈原始行数据:\n")
    for r in children_rows:
        sys.stderr.write(f"  -> [步骤 4 SQL 原始返回行]: {r.__dict__}\n")

    # 关联 slice args，提取嫌疑切片的附加上下文（如 view type、adapter position 等）
    slice_args_map = {}
    if children_rows:
        ids_str = ','.join(str(r.id) for r in children_rows)
        query_args = f"""
            SELECT s.id AS slice_id, a.key, a.string_value, a.int_value, a.real_value
            FROM slice s
            JOIN args a ON s.arg_set_id = a.arg_set_id
            WHERE s.id IN ({ids_str})
              AND s.arg_set_id IS NOT NULL
        """
        try:
            for a in tp.query(query_args):
                val = a.string_value if a.string_value else (a.int_value if a.int_value is not None else a.real_value)
                if val is not None:
                    slice_args_map.setdefault(a.slice_id, []).append(f"{a.key}={val}")
        except Exception as e:
            sys.stderr.write(f"[Python 引擎层] [WARN] args 表关联查询失败: {str(e)}\n")

    if slice_args_map:
        sys.stderr.write(f"[Python 引擎层] [OK] 成功关联 {len(slice_args_map)} 个切片的 args 附加上下文\n")
        for sid, args_list in slice_args_map.items():
            sys.stderr.write(f"  -> slice {sid}: {', '.join(args_list)}\n")

    # 组装嫌疑方法列表（附带 args 上下文）
    suspect_methods = []
    for r in children_rows:
        entry = f"{r.name} (耗时: {round(r.ms,2)}ms)"
        if r.id in slice_args_map:
            entry += f" [args: {', '.join(slice_args_map[r.id])}]"
        suspect_methods.append(entry)

    # ========== 步骤 5/6: Frame Timeline 卡顿归因（Android 12+，可选） ==========
    #
    # 【原理】Frame Timeline 是 Android 12+ 引入的帧级归因机制。
    # 它能区分一帧的卡顿到底是谁导致的：
    #   - App Deadline Missed：应用自己没在截止时间前画完（最常见，业务代码问题）
    #   - SurfaceFlinger Deadline Missed：系统合成器来不及合成（系统问题，应用无责）
    #   - Display HAL / Composition：硬件合成或显示层问题
    #
    # 如果 jank_type = "App Deadline Missed"，配合步骤 4 的嫌疑方法，就能确认
    # 是应用自己的代码导致了卡顿，而不是系统或硬件的问题。
    sys.stderr.write(f"\n[Python 引擎层] [步骤 5/6] 尝试提取 Frame Timeline 卡顿归因 (需 Android 12+ 且采集时开启)...\n")
    sys.stderr.flush()

    frame_jank_info = []
    try:
        # 【关键改进】按目标进程的 layer_name 过滤
        # actual_frame_timeline_slice 是全局帧数据，时间窗口内可能有多个应用的帧。
        # layer_name 格式通常是 "TX - <package>/<activity>#<id>"，用目标进程名做模糊匹配。
        # 同时也查不带进程过滤的数据作为补充（某些系统合成帧没有应用 layer_name）。
        query_ft = f"""
            SELECT layer_name, jank_type, present_type, on_time_finish, dur/1000000.0 AS ms
            FROM actual_frame_timeline_slice
            WHERE ts >= {jank.ts}
              AND ts <= {jank.ts + jank.dur_ns}
              AND jank_type != 'None'
              AND (layer_name LIKE '%{target_process}%' OR layer_name LIKE 'TX -%')
            ORDER BY dur DESC LIMIT 5;
        """
        ft_rows = list(tp.query(query_ft))
        for r in ft_rows:
            sys.stderr.write(f"  -> [步骤 5 Frame Timeline]: layer={r.layer_name}, jank_type={r.jank_type}, present={r.present_type}, on_time={r.on_time_finish}, {round(r.ms,2)}ms\n")
            jank_desc = f"{r.layer_name}: {r.jank_type}"
            if hasattr(r, 'present_type') and r.present_type and r.present_type != 'On-time Present':
                jank_desc += f" (present: {r.present_type})"
            jank_desc += f" ({round(r.ms,2)}ms)"
            frame_jank_info.append(jank_desc)
        if ft_rows:
            sys.stderr.write(f"[Python 引擎层] [OK] 成功提取 {len(ft_rows)} 条 Frame Timeline 卡顿归因\n")
        else:
            sys.stderr.write("[Python 引擎层] [INFO] Frame Timeline 无卡顿记录（该帧未被 SurfaceFlinger 标记为 jank）\n")
    except Exception as e:
        sys.stderr.write(f"[Python 引擎层] [SKIP] Frame Timeline 数据不可用: {str(e)}\n")

    # ========== 步骤 6/6: Callstack Sampling 函数级热点（Android 15+，可选） ==========
    # 解析 linux.perf 给出的 CPU 采样快照，回溯主线程调用链并过滤掉系统 C/C++ 库与 ART 虚拟机跳板代码。
    sys.stderr.write(f"\n[Python 引擎层] [步骤 6/6] 尝试提取 Callstack Sampling 函数级热点 (需 Android 15+ 且采集时开启 linux.perf)...\n")
    sys.stderr.flush()

    callstack_hotspots = []

    # -------- 过滤规则定义 --------
    #
    # 【背景】linux.perf 做的是 CPU 指令级采样。对于 Java/Kotlin 应用，CPU 绝大多数
    # 时间在执行 ART 虚拟机的 C++ 代码（JIT编译、解释器、GC），而非用户的业务方法。
    # 因此需要回溯完整调用链，从叶子帧（CPU 正在执行的原生代码）沿 parent_id 往上走，
    # 找到调用链中属于应用自身包名的 Java/Kotlin 方法。
    #
    # 过滤策略分三层：
    #   1. SYSTEM_PREFIXES: Java/Kotlin/Android 框架包名前缀，这些是系统代码，直接跳过
    #   2. ART_NOISE: ART 虚拟机内部的跳板函数（出现在 JIT cache 中但不是真正的业务逻辑）
    #   3. ACTIONABLE_PATTERNS: 虽然属于系统前缀，但对性能诊断有实际价值的框架调用
    #      例如 android.database.* 出现在主线程说明有数据库操作卡主线程

    # 系统/框架/运行时包名前缀——匹配到这些前缀的方法视为"系统代码"，默认过滤
    SYSTEM_PREFIXES = (
        'java.', 'javax.', 'sun.', 'jdk.',         # Java 标准库
        'kotlin.', 'kotlinx.',                     # Kotlin 标准库和协程
        'android.', 'androidx.',                   # Android SDK 和 Jetpack 库
        'dalvik.', 'libcore.',                     # Dalvik/ART 运行时
        'com.android.', 'android.', 'system.',     # Android 平台内部实现
        # --- OEM 厂商系统框架前缀（不属于应用业务代码）---
        'oplus.', 'com.oplus.', 'oppo.', 'com.oppo.', 'coloros.', 'com.coloros.', 'oneplus.', 'com.oneplus.',
        'miui.', 'com.miui.', 'com.xiaomi.',
        'com.huawei.', 'com.hihonor.', 'honor.', 'com.honor.',
        'com.samsung.', 'sec.', 'com.sec.',
        'com.vivo.', 'com.iqoo.', 'vivo.', 'iqoo.',
        'flyme.', 'com.meizu.',
    )

    # ART 虚拟机内部跳板/桥接函数——即使出现在 memfd:jit-cache 中也不是业务代码
    # 这些函数是 ART 执行 Java 方法时的底层桩代码，对性能分析无意义
    ART_NOISE = {
        'art_jni_trampoline',                      # JNI 调用跳板
        'art_quick_generic_jni_trampoline',        # 通用 JNI 跳板
        'art_quick_to_interpreter_bridge',         # JIT→解释器桥接
        'artQuickToInterpreterBridge',             # 同上（不同命名风格）
        'art_quick_invoke_stub',                   # 方法调用桩
        'art_quick_resolution_trampoline',         # 方法解析跳板
        'art_quick_imt_conflict_trampoline',       # 接口方法表冲突跳板
        'art_quick_deoptimize',                    # 去优化跳板
        'nterp_op_invoke_virtual',                 # 解释器虚方法调用
        'nterp_op_invoke_interface',               # 解释器接口方法调用
        'nterp_op_invoke_direct',                  # 解释器直接方法调用
        'nterp_op_invoke_static',                  # 解释器静态方法调用
        'nterp_op_invoke_super',                   # 解释器父类方法调用
        'ExecuteSwitchImplAsm',                    # Switch 解释器主循环
        'MterpInvokeVirtual',                      # Mterp 解释器虚调用
        'MterpInvokeInterface',                    # Mterp 解释器接口调用
    }

    # 可操作的框架调用——虽然包名以系统前缀开头，但出现在主线程意味着性能隐患
    # 这些方法不会被过滤，而是标记为 [FWK] 展示在调用链中
    ACTIONABLE_PATTERNS = (
        'android.database.',                       # 数据库游标操作（不应在主线程）
        'ContentResolver',                         # ContentProvider 跨进程查询
        'SharedPreferences',                       # SP 读写（commit/apply）
        'android.graphics.Bitmap',                 # Bitmap 解码/压缩（CPU 密集）
    )

    def _is_app_java_code(name, module):
        """判断是否为应用层的 Java/Kotlin 核心业务代码（根据模块特征产物防误判）"""
        if not name or not module:
            return False
        # 放宽 Module 限制：Java/Kotlin 字节码可能来源于：
        # 1. 'jit-cache' (运行时即时编译)
        # 2. '.apk' (直接解释执行，常见于 Debug 包)
        # 3. '.odex' / '.vdex' / '.oat' (AOT 全量/部分静态编译)
        # 4. 'dalvik-' (Dalvik 内存空间中的动态代码)
        # 如果都不是，且属于系统 native 层（如 /system/libxx, [kernel.*]），则必定是干扰噪点，直接毙掉
        valid_java_modules = ('jit-cache', '.apk', '.odex', '.vdex', '.oat', '.dex', 'dalvik-')
        if not any(m in module for m in valid_java_modules):
            return False
        # 排除 ART 内部跳板函数
        if name in ART_NOISE:
            return False
        # 排除所有以系统包名前缀开头的方法
        if name.startswith(SYSTEM_PREFIXES):
            return False
        return True

    def _is_interesting(name, module):
        """
        判断一个帧是否值得展示在调用链中。

        分两类：
          1. 应用自身 Java 代码（标记为 [APP]）
          2. 可操作的框架调用（标记为 [FWK]），如 android.database.*
             这些虽然是系统代码，但出现在主线程意味着性能隐患，有诊断价值
        """
        if _is_app_java_code(name, module):
            return True
        return any(p in name for p in ACTIONABLE_PATTERNS)

    # 线程空闲/等待函数——出现在调用链中说明线程在等待而非干活，整条链无分析价值
    IDLE_FUNCS = {
        '__epoll_pwait', 'epoll_pwait', 'SyS_epoll_wait', 'do_epoll_wait',
        '__futex_wait', 'futex_wait', 'syscall',
        '__start_thread', '__pthread_start',
        'SyS_futex', '__rt_sigtimedwait',
    }

    try:
        # -------- 第一步：查询主线程 CPU 采样热点 --------
        sys.stderr.write(f"[Python 引擎层] 正在查询 perf_sample 表 (utid={jank.utid}, 进程='{target_process}', "
                         f"时间窗口={jank.ts}~{jank.ts + jank.dur_ns})...\n")
        query_samples = f"""
            SELECT callsite_id, COUNT(*) AS hits
            FROM perf_sample
            WHERE ts >= {jank.ts} AND ts <= {jank.ts + jank.dur_ns}
              AND callsite_id IS NOT NULL
              AND utid = {jank.utid}
            GROUP BY callsite_id ORDER BY hits DESC LIMIT 50;
        """
        sample_groups = list(tp.query(query_samples))
        sys.stderr.write(f"[Python 引擎层] perf_sample 查询返回 {len(sample_groups)} 组 callsite\n")

        if not sample_groups:
            sys.stderr.write("[Python 引擎层] [INFO] 卡顿帧时间窗口内无 perf_sample 采样数据（可能设备低于 Android 15 或采集未开启 linux.perf）\n")
        else:
            # -------- 第二步：为每个 callsite 回溯完整调用链 --------
            chain_results = []   # 最终结果：[(hits, filtered_frames)]
            seen_chains = set()  # 用于去重：存储已见过的调用链指纹

            for sg in sample_groups:
                query_chain = f"""
                    WITH RECURSIVE chain AS (
                        SELECT spc.frame_id, spc.parent_id, 0 AS depth
                        FROM stack_profile_callsite spc WHERE spc.id = {sg.callsite_id}
                        UNION ALL
                        SELECT spc.frame_id, spc.parent_id, c.depth + 1
                        FROM chain c JOIN stack_profile_callsite spc ON c.parent_id = spc.id
                        WHERE c.depth < 40
                    )
                    SELECT IFNULL(spf.deobfuscated_name, spf.name) AS display_name,
                           spf.name AS func_name,
                           spm.name AS module_name
                    FROM chain c
                    JOIN stack_profile_frame spf ON c.frame_id = spf.id
                    JOIN stack_profile_mapping spm ON spf.mapping = spm.id
                    ORDER BY c.depth DESC;
                """
                # all_frames: [(func_name, display_name, module_name), ...]
                # 排序为：调用者(栈顶) → 被调用者(栈底)
                all_frames = [
                    (f.func_name or '', f.display_name or f.func_name or '', f.module_name or '')
                    for f in tp.query(query_chain)
                ]

                # -------- 第三步：过滤 + 去重 + 链内去重 + 最小长度检查 --------

                # 3-前置. 跳过包含空闲/等待函数（处于阻塞态而非运算态）的整条调用链
                has_idle = any(fn in IDLE_FUNCS for fn, _, _ in all_frames)
                if has_idle:
                    continue

                # 3a. 只保留"有价值"的帧（应用 Java 代码 + 可操作框架调用）
                filtered = [(fn, dn, mod) for fn, dn, mod in all_frames if _is_interesting(fn, mod)]

                # 3b. 链内连续去重（将递归/内联如 [A, A, B] 化简为 [A, B]）
                deduped = []
                for item in filtered:
                    if not deduped or item[0] != deduped[-1][0]:
                        deduped.append(item)
                filtered = deduped

                # 3c. 至少保留 2 个帧的链路以确保拥有上下文
                if len(filtered) < 2:
                    continue

                # 3d. 基于节点序列指纹去重（过滤多出的无用叶子系统调用片段）
                chain_fingerprint = tuple(fn for fn, _, _ in filtered)
                if chain_fingerprint in seen_chains:
                    continue

                # 3e. 子集涵盖去重（长序列涵盖了短序列则丢弃短序列）
                is_subset = False
                for existing in seen_chains:
                    if len(chain_fingerprint) <= len(existing):
                        if existing[:len(chain_fingerprint)] == chain_fingerprint:
                            is_subset = True
                            break
                if is_subset:
                    continue

                seen_chains.add(chain_fingerprint)
                chain_results.append((sg.hits, filtered))

                # 最多输出 5 条不重复的调用链，避免输出过长
                if len(chain_results) >= 5:
                    break

            # -------- 第四步：格式化输出（垂直树形，带 [APP]/[FWK] 标签） --------
            # 输出格式示例：
            #   [调用链 1] 17次采样命中:
            #     ├─ [APP] com.example.loader.LocalMediaPageLoader$3.doInBackground
            #     ├─ [APP] com.example.loader.LocalMediaPageLoader.parseLocalMedia
            #     ├─ [APP] com.example.utils.MediaUtils.getRealPathUri
            #     └─ [FWK] android.database.AbstractCursor.getColumnIndex
            for idx, (hits, filtered) in enumerate(chain_results, 1):
                sys.stderr.write(f"\n  [调用链 {idx}] {hits}次采样命中:\n")
                chain_lines = []
                for i, (fn, dn, mod) in enumerate(filtered):
                    # [APP] = 应用自身 Java 业务代码（来自 JIT cache）
                    # [FWK] = 可操作的框架调用（如数据库操作出现在主线程）
                    tag = "[APP]" if _is_app_java_code(fn, mod) else "[FWK]"
                    # 最后一个帧用 └─，其他用 ├─，形成树形视觉
                    connector = "└─" if i == len(filtered) - 1 else "├─"
                    sys.stderr.write(f"    {connector} {tag} {dn}\n")
                    chain_lines.append(f"{tag} {dn}")
                callstack_hotspots.append({"hits": hits, "chain": chain_lines})

            if callstack_hotspots:
                sys.stderr.write(f"\n[Python 引擎层] [OK] 成功重建 {len(callstack_hotspots)} 条应用级调用链\n")
            elif sample_groups:
                sys.stderr.write("[Python 引擎层] [INFO] 调用链中未发现应用自身代码（业务方法执行过快，CPU 采样未命中）\n")
    except Exception as e:
        sys.stderr.write(f"[Python 引擎层] [SKIP] Callstack Sampling 数据不可用: {str(e)}\n")

    # ========== 组装 JSON 输出 ==========
    #
    # 将八步分析的结果汇总为一个 JSON 对象，打印到 stdout。
    # 只有存在数据的字段才会被加入（避免空数组误导 AI）。
    #
    # 【JSON 字段说明】
    #   status: "anomaly_detected" — 固定值，表示检测到卡顿
    #   anomalous_frame_cost_ms: 最差帧耗时（毫秒）
    #   thread_os_states: 步骤 3 的 CPU 调度状态分析
    #   suspect_root_cause_methods: 步骤 4 的嫌疑方法列表
    #   top_jank_frames: 步骤 2 的 Top 3 帧概览（仅当 >1 帧时才有）
    #   frame_timeline_jank: 步骤 5 的帧级归因（仅 Android 12+ 且有 jank 时才有）
    #   callstack_chains: 步骤 6 的调用链（仅 Android 15+ 且有应用级命中时才有）
    report_context = {
        "status": "anomaly_detected",
        "target_process": target_process,
        "diagnostic_desc": "在关键主线程区捕捉到失帧阻塞段",
        "anomalous_frame_cost_ms": round(jank.ms, 2),
        "thread_os_states": blocking_states,
        "suspect_root_cause_methods": suspect_methods
    }

    # blocked_function 单独输出（对 I/O 阻塞和锁竞争诊断非常有价值）
    if blocked_functions:
        report_context["blocked_functions"] = blocked_functions

    # Top 3 卡顿帧概览（辅助判断是偶发还是持续性卡顿）
    if len(jank_frames) > 1:
        report_context["top_jank_frames"] = [
            f"{f.name} ({round(f.ms,2)}ms) [{f.process_name or '<unknown>'}]" for f in jank_frames
        ]

    if frame_jank_info:
        report_context["frame_timeline_jank"] = frame_jank_info

    if callstack_hotspots:
        report_context["callstack_chains"] = callstack_hotspots

    sys.stderr.write(f"[Python 引擎层] [OK] 引擎数据剖分收官！已成功构建 JSON 特征，正向AI 引擎发起跨传...\n\n")
    sys.stderr.flush()

    print(json.dumps(report_context, ensure_ascii=False))

if __name__ == "__main__":
    if len(sys.argv) != 3:
        sys.stderr.write("用法: python3 2_trace_filter.py <perfetto-trace文件路径> <包名>\n")
        sys.exit(1)

    trace_path = sys.argv[1]
    package_name = sys.argv[2]

    sys.stderr.write(f"[Python 引擎层] 目标应用包名: {package_name}\n")
    perform_deep_dive(trace_path, package_name=package_name)
