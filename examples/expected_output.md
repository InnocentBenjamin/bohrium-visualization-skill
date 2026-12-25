# 合成示例：预期输出

全部示例数据为合成数据，仅演示流程与自检，不代表真实实验结果。

## 1. 单面板线图（example_data.csv + example_spec.json）

5 个温度点下的转化率（含 SD 列）→ 折线 + 标记 + SD 误差棒，
x 轴 Temperature (°C) 50–150，y 轴 Conversion (%) 0–100，
`missing_value_policy: error`。审计预期 `ok: true`（15 项检查）；
声明 values 与 CSV 逐值一致，单位与表头一致，轴覆盖全部数据点。
图注须含误差棒定义与 n（源数据未给 n 时写 `not_reported`）。

## 2. iris 散点（iris_synthetic.csv + iris_synthetic_spec.json）

花瓣长 vs 萼片长，原始点按 species 颜色+marker 分组，
`aggregation: "none"`（散点禁止挂 mean 聚合——那会画出不存在的汇总点），
以 checksum + x_checksum + 唯一水平 categories 验证。审计预期
`ok: true`（16 项检查）。

## 3. 分组箱线（grouped_box_spec.json）

花瓣长按 species 箱线 + 确定性抖动原始点，x 轴类别标签 + 图例（含
每组 n）。审计预期 `ok: true`（14 项检查）。

## 4. 聚合柱（grouped_bar_spec.json）

每 species 均值柱 ± SD 误差棒 + 数值/n 标签，y 轴从 0；
group_values/group_sd/group_n 全部由审计复算。审计预期
`ok: true`（18 项检查）。

## 5. 多面板完整交付（iris_panels_spec.json）

由 `scripts/make_spec.py --data examples/iris_synthetic.csv` 生成：
(a) 花瓣长分布直方图、(b) 花瓣长 vs 花瓣宽散点（|r| 最高，按 species
着色）、(c) 花瓣长按 species 箱线、(d) 每列缺失数质量柱、
(e) 数值列 Pearson 相关热力图；附 summary_table 与带统计行图注。
审计预期 `ok: true`（69 项检查）。绘图：
`python3 scripts/plot.py --data examples/iris_synthetic.csv --spec examples/iris_panels_spec.json --out figure`
产出 figure.png（300 dpi）+ figure.pdf。

## 6. result 模板（result_template.json）

result.json 字段模板：output_contract 字段原样保留 + case_id/status/
sources/uncertainty/change_records；status 判定表见 SKILL.md，
`scripts/validate_output.py` 机械校验完整性。
