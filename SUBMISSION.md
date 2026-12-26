# 参赛说明：科研数据可视化 Skill

- 赛事：玻尔挑战赛北化分站第二期（科研数据分析方向）
- 题目：科研数据可视化
- GitHub 公开链接：https://github.com/InnocentBenjamin/bohrium-visualization-skill（见 GITHUB_URL.txt）
- 一句话方法：两步走。第一步一条命令安全打底（`--deliver`：按确定性
  规则选目标列/分组列/关键变量 → 完整多面板图组规格（分布/关键关系/
  分组比较/质量缺失/相关热力图）+ 汇总统计表 + 带统计行图注 → 逐值
  复算审计 → 绘图 → 复制代码 → 按 output_contract 实质填充 result.json
  → 交付校验；失败也写 partial/no_chart 不崩）；第二步强制精修核对
  （对照题面/数据字典核变量与标题单位、目检 PNG、核图注与 warnings，
  不符用 override 重跑，结论记入 assumptions）。全程不手抄数值。

## 好任务：它解决什么问题

科研绘图最常见的翻车不是不好看，而是不可信和不完整：只交一张图、
数值抄错、单位对不上、柱状图截断坐标轴、小样本只画均值柱掩盖分布、
误差棒和 n 说不清、缺失/重复不报告、显著性乱写。本 Skill 把「交付
一组可信的科研图」拆成可执行、可机器检查的步骤，让陌生 Agent 面对
陌生 schema（中文列名、缺失值、SQLite、多量纲特征）也能稳定产出
完整、可复算的图组，而不是凭感觉发挥或只交单图。

## 好作品：怎么做到的

评分维度 → 实现对照（实际效果40/使用增益25/创新增益15/可靠体验10/
生态贡献10，另 GitHub 附加 5）：

| 维度 | 本包实现 |
|---|---|
| 完整性 | 每案例最低完整交付：(a)分布直方图 (b)关键关系散点/折线 (c)分组箱线或 mean±SD 聚合柱 (d)缺失质量柱 (e)相关热力图（≥4 数值列）+ 汇总统计表 + 图注 + 审计 + result；validate_output.py 机械判定 ok/partial |
| 数值准确性 | chart_audit.py 复算 checksum/x_checksum/分组聚合/分箱计数/热力矩阵/transform 参数/汇总表；轴覆盖按实际绘制值检查；空数据/对不上/单位不一致/裁剪一律报错 |
| 消灭转录 | `--make-spec` 一条命令生成 panels[] 规格+汇总表+图注草稿，数值全部脚本计算；n>30 默认 checksum，categories 只写唯一水平 |
| 图型与变量选择 | 决策表（只承诺已实现图型）+ 变量选择规则（目标列：名称提示>组间 eta²>末列；分组列：名称提示>首个 2–12 水平类别列；关键变量按 \|r\| 排序），理由与被拒方案写入 spec |
| 统计严谨 | 图注每面板强制统计行（n/组、均值±SD 或中位数/IQR、r+n、缺失/重复数）；无检验名+统计量禁止显著性；profile 含均值/SD/分位数/相关 |
| 异常鲁棒性 | 重复行保留并报告、类别>12 聚合 Other、字体 glyph 检查回退、PNG/PDF/SVG 独立导出降级、中文列名、datetime 轴、小 n、drop>20%/轴跨度>10 倍降为声明 warning（真裁剪仍报错） |
| 可复现 | plot.py + chart_audit.py 一并交付；审计报告含输入 hash/n/命令元数据；SQLite 抽表记录表名+行数+hash |

输入输出契约、规格 schema、精确命令序列见 SKILL.md；合成示例在
`examples/`（明确标注：合成数据，不是平台正式测试案例）。

复现命令：

```bash
python3 scripts/chart_audit.py --self-test
python3 scripts/make_spec.py --data examples/iris_synthetic.csv \
  --out /tmp/chart_spec.json --summary-out /tmp/summary_table.md \
  --caption-out /tmp/caption.md
python3 scripts/chart_audit.py --data examples/iris_synthetic.csv \
  --spec examples/iris_panels_spec.json
python3 scripts/plot.py --data examples/iris_synthetic.csv \
  --spec examples/iris_panels_spec.json --out /tmp/figure
```

## 好效果：验证状态（如实写）

v1 得分 77/100（partial）；v2（完整性/消灭转录/统计严谨等定向修复）
得分 75.33，低于 v1。v3 单一假设定点修：v2 丢分更可能来自自动化
锚定与早停（自动规格+校验通过后未按题面精修）及多命令执行/手写
result.json 的机械失误，而非功能不足（亦不排除评测方差）；故只做
「一条命令只作安全打底 + 强制第二步精修核对」+ 防崩兜底，不堆功能。

已实测（2026-12-25 本地运行）：
- `chart_audit.py --self-test` 54/54 正/负例按预期（新增 3 例 --deliver：
  完整交付+契约字段+PENDING 标记、可恢复错误 partial 不崩、无数值列
  no_chart 不崩）：含聚合柱均值/SD
  复算、分组箱线唯一 categories、直方图分箱计数、standardize/log10
  transform 复算、datetime x 轴、SQLite profile/抽表/make-spec 往返、
  缺失质量面板、相关热力图、类别>12 Other 池化、汇总表复算、
  drop>20% 与轴跨度>10 倍为 warning、真裁剪/截断柱轴/数值对不上报错。
- examples 五个规格审计全过：线图 15 项、iris 散点（已修正 v1 散点挂
  mean 聚合错误模式）16 项、分组箱线 14 项、聚合柱 18 项、多面板
  69 项检查，errors/warnings 均为空；plot.py 出图（单图/箱线/聚合柱/
  多面板+SVG）并逐图目检（修复双标题重叠、热力图字色对比）。
- 模拟 Harbor 全流程（合成 Wine 形 SQLite 120 行 + case.json）：
  extract（表名/行数/sha256）→ profile（target=flavanoids 按 eta²、
  group=class）→ make-spec 五面板 → audit ok（67 项）→ plot →
  result.json → validate_output 判定 ok（PNG 2160×2790、299.9994 dpi）；
  删 figure.pdf+summary_table.md 的 partial 模拟正确判定 partial、
  生成 partial_note.md 并可 --fix-result 修正 status/limits。
- Concrete 形合成数据（无类别列、age 离散水平、strength 目标）：
  自动生成分布/散点/按 age 水平 mean±SD 柱/质量/热力五面板，审计
  68 项全过。中文列名+datetime 合成数据：审计 68 项全过；本机无 CJK
  字体时 glyph 检查正确报警并回退（按设计记入 limits，不静默出豆腐块）。

- v3 模拟 Harbor（2026-12-26 本地）：Wine 形 SQLite 120 行 + case.json
  一条 --deliver 命令产出完整 9 文件、validate ok、契约字段齐全；
  --refinement-note 重跑后 PENDING 标记消失；Concrete 形 CSV 正确选
  strength (MPa) 为 target、age 水平聚合柱；不存在的输入文件写
  partial result.json 退出 1 不崩。

未验证 / 待确认：
- 尚未在平台固定 3 案例真实数据上运行（本地无该数据）；SKILL.md 已按
  Harbor 契约写明绝对路径命令序列与三案例陷阱，变量选择规则为确定性
  规则并允许按数据字典 --target/--group 覆盖。
- GitHub 仓库内容需与 v3 提交包同步更新（协调员处理，本包内
  GITHUB_URL.txt 不变）。

版本：v3（2026-12-26）。v2 为 2026-12-25 版（75.33），v1 为 2026-12-24 版（77/100 partial）。
