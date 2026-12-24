# 合成示例：预期输出

输入：`example_data.csv`（5 个温度点下的转化率，含 SD 列）+ 任务说明
「画转化率随温度变化的图，带误差棒」。

按 SKILL.md 流程应产出：

1. **图表规格** `example_spec.json`：折线图（连续自变量 + 连续因变量），
   x 轴 Temperature (°C) 范围 50–150，y 轴 Conversion (%) 范围 0–100，
   误差棒类型 sd、来源列 `conversion_sd (%)`，缺失值策略 `error`
   （本例无缺失）。
2. **绘图代码**（matplotlib，见 SKILL.md 最小示例）：数据点标记 + 连线 +
   误差棒，轴标签含单位，图题完整，300 dpi 保存 PNG 与 PDF。
3. **核对报告**：运行
   `python3 scripts/chart_audit.py --data examples/example_data.csv --spec examples/example_spec.json`
   预期 `ok: true`、无 errors。规格中声明的 values 与 CSV 逐值一致，
   单位与表头一致，轴范围覆盖全部数据点。
4. **图注草稿**：Figure 1. Conversion as a function of
   reaction temperature. Error bars show ±1 SD (n = not_reported in source data).

注意：示例数据为合成数据，仅用于演示流程与自检，不代表真实实验结果。
