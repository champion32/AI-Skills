# AI-Skills

面向 Cursor 等 AI IDE 的 **Agent Skill 合集**：每个 Skill 以 `SKILL.md` 声明式编排 Agent 行为，配合本地脚本完成确定性任务，**源码与密钥始终留在本地**。

## 设计原则

| 原则 | 说明 |
|------|------|
| 底座与智能分离 | 确定性工作（命令、查询、解析）交给脚本/契约；推理与读码交给 IDE Agent |
| 最小文件集 | 每个 Skill 独立目录，含 `SKILL.md` 及必要脚本 |
| 声明式编排 | 用 `SKILL.md` 规定步骤顺序、禁令与交付格式 |
| 本地优先 | 按需读项目内源码，不全量外传 |
| 可落地交付 | 结论须带文件路径与代码引用，并询问是否在 IDE 内直接改码 |

## 已收录 Skills

| Skill | 功能 | 文档 |
|-------|------|------|
| performance-profiler | Android 真机 Trace 采集与卡顿诊断：自然语言触发 → Perfetto 采样 → SQL 提纯 JSON 指纹 → 源码定责与修复建议 | [README](./skills/performance-profiler/README.md) |
| dev-reporting-guide | 五类技术汇报模板：故障进展、复盘、向上同步、阶段任务、人员情况；结论先行、选项带推荐、事实与推断分离 | [README](./skills/dev-reporting-guide/README.md) |

## 仓库结构

```
AI-Skills/
├── skills/
│   └── performance-profiler/
│       ├── README.md
│       ├── SKILL.md
│       └── scripts/
├── requirements.txt          # 共享 Python 依赖（按需扩展）
├── .gitignore
└── README.md
```

## 快速部署

将目标 Skill 目录复制到 IDE 的 skills 路径即可：

```bash
# 项目级（推荐）
mkdir -p /path/to/your-project/.cursor/skills
cp -R skills/<skill-name> /path/to/your-project/.cursor/skills/

# 个人级（所有项目可用）
cp -R skills/<skill-name> ~/.cursor/skills/
```

| IDE | 项目级路径 | 个人级路径 |
|-----|-----------|-----------|
| Cursor | `.cursor/skills/<skill-name>/` | `~/.cursor/skills/<skill-name>/` |
| Claude Code | `.agent/skills/<skill-name>/` | 按 IDE 文档配置 |

各 Skill 的环境依赖、安装细节与使用示例见对应目录下的 README。
