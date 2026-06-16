# dev-reporting-guide

面向开发者的**五类技术汇报** Skill：故障进展、问题复盘、向上同步、阶段任务、人员情况。基于 [掘金文章](https://juejin.cn/post/7650010541706346539) 提炼模板与检查清单，由 Agent 按场景生成可直接发送的汇报正文。

## 适用场景

| 类型 | 示例说法 |
|------|----------|
| 故障进展 | 「帮我写个 P1 故障同步」「线上告警了怎么跟领导说」 |
| 问题复盘 | 「写一份事故复盘」「postmortem 大纲」 |
| 向上同步 | 「申请重构资源怎么汇报」「给领导三个方案选型」 |
| 阶段任务 | 「写周报」「里程碑汇报怎么写」 |
| 人员情况 | 「汇报一下组员状态」「招聘缺口怎么同步」 |

## 部署

```bash
cp -R skills/dev-reporting-guide /path/to/project/.cursor/skills/
# 或
cp -R skills/dev-reporting-guide ~/.cursor/skills/
```

## 文件说明

| 文件 | 作用 |
|------|------|
| `SKILL.md` | 场景识别、模板、检查清单 |
| `examples.md` | 正反例与五问五答复盘示例 |

## 输出约定

Agent 会产出：**十字摘要** + **完整 Markdown 正文**；信息不足时会列出需补充项，不编造数据。
