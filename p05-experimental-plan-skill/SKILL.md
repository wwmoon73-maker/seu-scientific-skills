---
name: experimental-plan-generator
description: 面向“实验方案生成与优化”的可复用 Skill（v6）：读取 /input/case.json、task.md 与科研材料，构建零手抄原文索引，执行确定性算术/候选比较/预算时间与修订校验，覆盖六大科学要素（假设与变量、对照、设备材料、时间成本、参数范围、风险与异常），可选触发多设备容量排程，并经独立审计输出 result.json。
---

# 实验方案生成与优化 Skill（v6 · 精简高密度版）

本 Skill 仅依赖 Python 3.9+ 标准库（解析 PDF 调用环境自带 `pdftotext -layout`）。它不预制案例答案，不替代真实安全、伦理、采购或设备预约审批。

## 6 步执行流水线（预算：64 req / 900s，留足最后 20% 做核验）

### 1. 探测输入合同 + 建立原文索引（零手抄）
先一次看清 `case_id`、`output_contract` 必需字段和挂载材料，再把 PDF/文本材料按页/节切成精确原文索引，避免大段塞入上下文或凭记忆编造数值与引用：

```bash
python3 /skills/weekly-skill/scripts/schema_probe.py \
  --input /input/case.json --task /input/task.md --out /app/work/schema_summary.md

python3 /skills/weekly-skill/scripts/ingest_sources.py \
  --input-dir /input --out /app/work/sources_index.json
```

若 `python3` 不可用改用 `python`。若 `/input` 下存在 `interface-example*`、`execution-contract*`，优先读取校准字段名。扫描 PDF 解析失败时先尝试 OCR，仍失败则标注 `blocked`，严禁补造数据。

### 2. 运行确定性评估与算术引擎
```bash
python3 /skills/weekly-skill/scripts/solve_case.py \
  --input /input/case.json --task /input/task.md \
  --out /app/output --work /app/work --pretty
```

产出 `/app/output/result.json`、`result.md`、`validation_report.json`、`evidence.json`、`arithmetic_trace.json`、`change_log.json`。若输入包含显式排程合同（或带明确预约窗/并发槽与整数分钟步骤），引擎自动调用 `scripts/resource_scheduler.py`；排程细则仅在此时按需查阅 `references/scheduling_spec.md`。

### 3. 从原文索引精准补齐未填充字段与引文定位
检查 `result.json` 中的 `contract_field_status`：
- `unpopulated_requires_agent` 必须依据真实材料补全，不得保留占位符。
- 用关键词检索精准取原文短引文（`source_id`、`locator`、`quote`）：

```bash
python3 /skills/weekly-skill/scripts/ingest_sources.py \
  --index /app/work/sources_index.json --search "参数 单位 设备 对照" --top 12

python3 /skills/weekly-skill/scripts/ingest_sources.py \
  --index /app/work/sources_index.json --get S1:p2
```

- 找不到原文依据的数值/阈值一律写入 `uncertainties` 或 `missing_information`，推理内容标注 `derived` 或 `needs_expert_confirmation: true`。

### 4. 六大科学要素质量硬门槛
逐项核查 `/app/output/result.json`（参考 `references/rubric-checklist.md`）：
1. **假设与变量**：假设可证伪（含零假设与否证判据）；变量区分自变量/因变量/混杂因素，写明操作定义、测量方式、单位与允许域。
2. **对照组**：覆盖空白、阳性、阴性或梯度对照，明确每组对照排除哪类混杂（不适用的必须写理由）。
3. **设备与材料**：步骤绑定型号/规格/量程，标出可替代项与不可替代项。
4. **时间与成本**：逐行重算 `quantity × unit_price` 与并行组总时长（取最大值）；禁止用候选自报总价替代重算；多轮预算裁剪不得越过合同 `minimum_quantity` 或关联步骤机时下限。
5. **参数范围**：明确关键参数、单位、允许区间、越界处置与依据来源（手册/预实验/文献）。
6. **风险与异常**：预设失败模式（污染、无信号、重复性差、样本不足、资源冲突等）、触发判据、止损点与替代路径。

### 5. 修订谱系与结论范围影响
- 同时保留修订前后候选评估（`selected_plan` 与 `revised_plan`），记录完整 `change_log`（字段、旧值→新值、原因、来源、影响）。
- 在 `impact_on_conclusion_scope` 中明确区分：仍支持的结论、被削弱或不可检验的结论、需补做的灵敏度/等效性验证。
- 修订后无可行方案时，`status` 设为 `"partial"`，明确指出需放宽预算、时间窗、替换资源或缩小结论范围中的哪一项。

### 6. 独立闭环审计与安全红线
```bash
python3 /skills/weekly-skill/scripts/plan_audit.py \
  --case /input/case.json --result /app/output/result.json \
  --task /input/task.md --out /app/work/audit_report.json
```

修复全部失败项后重跑，确保 `case_id` 一致、原始 `output_contract` 顶层字段齐全、成本与时长可重算、排程可复核（若有）、无 `TODO`/`TBD` 占位符。`confirmations` 中安全、伦理、设备预约、采购与专家确认项一律保持 `"not_confirmed"`，严禁写入任何账号、令牌或本地私人路径。

## 参考资源（按需加载，勿全部塞入上下文）
- `references/workflow.md` · `references/output-contract.md` · `references/validation-rules.md`
- `references/evidence-and-safety.md` · `references/rubric-checklist.md`
- `references/scheduling_spec.md`（仅排程合同案例按需读取）
