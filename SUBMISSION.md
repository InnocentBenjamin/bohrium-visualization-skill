# 参赛说明：科研数据可视化 Skill

- 赛事：玻尔挑战赛北化分站第二期（科研数据分析方向）
- 题目：科研数据可视化
- GitHub 公开链接：https://github.com/InnocentBenjamin/bohrium-visualization-skill（见 GITHUB_URL.txt，仓库与提交包逐文件一致）
- 一句话方法：先剖析陌生数据、按带阈值的决策表选图型、写机器可读图表规格、绘图后用零依赖脚本逐值核对数据与规格，审计不过不交付。

## 好任务：它解决什么问题

科研绘图最常见的翻车不是不好看，而是不可信：数值抄错、单位对不上、
柱状图截断坐标轴夸大差异、小样本只画均值柱掩盖分布、误差棒和 n
说不清。本 Skill 把「画一张可信的科研图」拆成可执行、可检查的步骤，
让陌生 Agent 面对陌生 schema 的数据（中文列名、缺失值、长宽表混合）
也能稳定产出可复算的图，而不是凭感觉发挥。

## 好作品：怎么做到的

评分维度 → 实现对照（按题面评分表：实际效果40/使用增益25/创新增益15/可靠体验10/生态贡献10，另 GitHub 附加 5）：

| 推定维度 | 本包实现 |
|---|---|
| 数值准确性 | `scripts/chart_audit.py` 逐值核对规格声明值与源数据，空数据/对不上/标签缺失/单位不一致一律报错 |
| 图型选择合理性 | SKILL.md 决策表：条件带阈值、首行命中即定，禁用饼图/双轴/彩虹色图/分类连线 |
| 图表规范与诚信 | 柱状图 Y 轴从 0 开始、截断须写 justification；对数/归一化/分箱须声明；不编造单位、n、显著性 |
| 完整性与可复现 | 输出契约固定为规格 JSON + 绘图代码 + PNG/PDF + 图注 + 审计报告 + result.json |
| 异常鲁棒性 | 空数据降级为 no_chart 报告；缺失值默认 error 停报；异常处理表覆盖 7 类情况 |
| 可读性 | 色盲安全配色 + 线型/marker 冗余编码、轴标 `量 (单位)`、中文缺字与负号处理、渲染后视觉 QA |

输入输出契约、规格 schema、最小示例见 SKILL.md；合成示例在
`examples/`（明确标注：合成数据，不是平台正式测试案例）。

复现命令：

```bash
python3 scripts/chart_audit.py --self-test
python3 scripts/chart_audit.py --data examples/example_data.csv --spec examples/example_spec.json
```

## 好效果：验证状态（如实写）

已验证：
- `chart_audit.py --self-test` 17 个正/负例（含 SQLite 读取、空表拒绝、重复行/缺失/类别计数剖析）全部按预期行为：空数据、
  数值不一致、标签缺失、单位缺失/不一致、轴范围裁剪数据、无声明的
  缺失值、未声明理由的截断柱状轴、未知列、非数值、对数轴非正值
  均被拦截报错；正常例与声明 drop/截断理由例通过。
- 合成示例（温度-转化率，带 SD 误差棒）审计 `ok: true`（16 项检查）。

未验证 / 待确认：
- 尚未在平台固定 3 案例（Concrete 1030 行 / Iris 150 行 bezdek 变体 /
  Wine 178 行 + SQLite）上运行；SKILL.md 已按 Harbor 契约写明
  /input/case.json + task.md 输入、/app/output/result.json 输出
  （含全部 output_contract 字段 + case_id）、预算与资源上限。
- 绘图代码示例为 matplotlib 最小实现，未做多面板/热力图等全部图型的
  渲染回归；SKILL.md 已给出规则，执行时按决策表生成对应代码。
- GitHub 公开仓库已建立并回填 GITHUB_URL.txt，仓库内容与提交包逐文件一致。

版本：v1（2026-12-24）。提交节奏建议：第 1 次交完整可跑通版拿基线分，
其后只做归因后的定向改版，5 次配额不堆功能。
