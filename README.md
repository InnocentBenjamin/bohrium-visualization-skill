# research-data-visualization

玻尔挑战赛北化分站第二期「科研数据可视化」参赛 Skill 包（v3）。

把陌生 schema 的科研表格数据变成完整、可审计的出版级图组，两步走：
**第一步一条命令安全打底**（`--deliver`：按规则选目标列/分组列/关键
变量 → 多面板规格（分布 / 关键关系 / 分组比较 / 质量缺失 / 相关热力
图）+ 汇总统计表 + 带强制统计行图注 → 逐值复算审计 → 绘图 → 复制代码
→ 按 output_contract 填 result.json → 交付校验；任何失败也写诚实
partial/no_chart 的 result.json 不崩）；**第二步强制精修核对**（对照
题面/数据字典核 target/group/标题/单位、目检 PNG、核图注统计行与
warnings，不符用 override 重跑同一命令，结论记入 assumptions——
打底输出未经核对不算完成）。
全程不手抄数值：checksum、分组聚合、分箱计数、汇总统计全部由脚本从
源数据生成并复算。

## 结构

- `SKILL.md` — Skill 本体（完整交付定义、变量选择规则、选图决策表、
  spec v2 schema、图注模板、result.json 映射与 status 判定表、异常处理、
  Harbor 精确命令序列）
- `SUBMISSION.md` — 参赛说明（好任务/好作品/好效果、v3 验证状态）
- `scripts/chart_audit.py` — 零依赖（标准库）五合一：审计 / `--profile`
  剖析 / `--make-spec` 生成规格 / `--extract` SQLite 抽表 / `--deliver`
  一条命令安全打底（调用同目录 plot.py/validate_output.py）
- `scripts/make_spec.py` — `--make-spec` 的独立入口（等价转发）
- `scripts/plot.py` — matplotlib 绘图（多面板、聚合柱±SD、箱线抖动、
  直方图、热力图、transform、datetime、SQLite 输入、字形检查、PNG/PDF/
  SVG 独立导出降级）；交付时与 chart_audit.py 一并放入 output
- `scripts/validate_output.py` — 零依赖交付校验（文件齐全、result 字段
  与 output_contract、PNG dpi、audit ok、图注统计行；不齐生成
  partial_note.md 并判定 status 必须为 partial）
- `examples/` — 合成示例：线图+SD、iris 散点（分组着色、无聚合）、分组
  箱线、聚合柱 mean±SD、多面板完整规格、result.json 模板
  （合成数据，不是平台正式测试案例）
- `LICENSE` — MIT

## 快速验证

```bash
python3 scripts/chart_audit.py --self-test        # 54 个正/负例
python3 scripts/chart_audit.py --deliver --data examples/iris_synthetic.csv \
  --out-dir /tmp/viz-output        # 第一步打底；随后第二步精修核对
python3 scripts/validate_output.py --self-test    # 完整交付 + 5 个负例
python3 scripts/chart_audit.py --profile --data examples/iris_synthetic.csv
python3 scripts/make_spec.py --data examples/iris_synthetic.csv \
  --out /tmp/chart_spec.json --summary-out /tmp/summary_table.md \
  --caption-out /tmp/caption.md
python3 scripts/chart_audit.py --data examples/iris_synthetic.csv \
  --spec examples/iris_panels_spec.json            # 多面板审计
python3 scripts/plot.py --data examples/iris_synthetic.csv \
  --spec examples/iris_panels_spec.json --out /tmp/figure
python3 scripts/validate_output.py --output-dir /app/output \
  --case /input/case.json
```

SQLite 输入：先 `--extract --data case.db --table <表> --out data.csv`
（记录表名/行数/sha256），或审计/绘图直接 `--data case.db --table <表>`。
Excel 不直接读：先导出 CSV 再审计，保证数值原样。

## 完整示例产出（每案例最低交付）

`figure.png`（300 dpi 多面板：a 分布直方图、b 关键关系散点/折线、
c 分组箱线或 mean±SD 聚合柱、d 缺失质量柱、e 相关热力图）+
`figure.pdf` + `chart_spec.json`（panels[] 逐面板可审计）+ `plot.py` +
`chart_audit.py` + `caption.md`（每面板强制统计行：n、均值±SD 或
中位数/IQR、关键相关 r+n、缺失/重复数；无检验名+统计量禁止显著性）+
`summary_table.md` + `audit_report.json`（含输入 hash/n/命令元数据）+
`result.json`（全部 output_contract 字段 + case_id + status/sources/
uncertainty/change_records）。缺任一 ⇒ status=partial 并列 limits，
由 validate_output.py 机械判定。

## 题面契约（已核实）

固定 3 案例：UCI Concrete（1030 行）、Iris（150 行，bezdek 变体）、
Wine（178 行）完整快照 + SQLite 数据库，A/B 白板对照评分。Harbor 契约：
Skill 在 /skills/weekly-skill，输入 /input/case.json + task.md，工作
/app/work，结果 /app/output；资源至多 50 个 UTF-8 文本文件、单文件
500KB、总 2MB。GITHUB_URL.txt 为真实公开仓库链接
https://github.com/InnocentBenjamin/bohrium-visualization-skill 。
正式提交走 Playground CLI 并附本地智能体真实 trace。
