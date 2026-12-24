# research-data-visualization

玻尔挑战赛北化分站第二期「科研数据可视化」参赛 Skill 包。

把陌生 schema 的科研表格数据变成可审计的出版级图表：决策表选图型 →
机器可读图表规格 → 绘图 → 脚本逐值核对 → 图注与审计报告一并交付。

## 结构

- `SKILL.md` — Skill 本体（frontmatter、输入输出契约、选图决策表、
  数据诚信红线、异常处理、最小示例、自检清单）
- `SUBMISSION.md` — 参赛说明（好任务/好作品/好效果、验证状态）
- `scripts/chart_audit.py` — 零依赖核对脚本（Python 3 标准库）
- `examples/` — 合成示例：数据 CSV + 图表规格 JSON + 预期输出说明
  （合成数据，不是平台正式测试案例）

## 快速验证

```bash
python3 scripts/chart_audit.py --self-test
python3 scripts/chart_audit.py --data examples/example_data.csv --spec examples/example_spec.json
```

自检含 17 个正/负例（含 SQLite）：空数据、数值对不上、标签/单位缺失、单位不一致、
坐标轴裁剪、缺失值未声明、截断柱状轴等必须报错而非通过。

## 题面契约（已核实）

固定 3 案例：UCI Concrete（1030 行）、Iris（150 行，bezdek 变体）、
Wine（178 行）完整快照 + SQLite 数据库，A/B 白板对照评分。Harbor 契约：
输入 /input/case.json + task.md，工作 /app/work，结果 /app/output 含
result.json（全部 output_contract 字段 + case_id）；资源至多 50 个
UTF-8 文本文件、单文件 500KB、总 2MB。GITHUB_URL.txt 为真实公开仓库链接
https://github.com/InnocentBenjamin/bohrium-visualization-skill 。正式提交走 Playground CLI 并附本地智能体
真实 trace。
