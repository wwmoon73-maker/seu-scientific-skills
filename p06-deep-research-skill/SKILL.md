---
name: evidence-review
description: 面向深度研究、系统筛选、趋势综述与选题评估的可复用 Skill（v4）：一步解析输入合同与挂载材料原文索引，按 DAG 拆解子问题并记录检索日志，输出逐句可回链的证据矩阵 CSV、冲突报告 MD、筛选表与经合同/引文闭环校验的 result.json。
---

# 深度研究与文献证据综合 Skill（v4 · 预算感知流水线）

本 Skill 仅依赖 Python 3.9+ 标准库（解析 PDF 优先调用环境自带 `pdftotext -layout`）。它把复杂研究任务压缩为 **5 个确定性阶段**，在 **64 次请求 / 900 秒** 预算内留出最后 20% 步数用于引文与合同闭环验收，杜绝手抄原文改写、伪冲突、队列重复计数和漏合同字段。

## 5 步执行流水线（严格按顺序推进）

### Step 1：输入探测与原文建档（1–2 次调用，零手抄）
运行探测与全文索引脚本，一次性看清 `case_id`、`output_contract` 全部必需字段以及全部挂载材料的真实可读状态：

```bash
python3 /skills/weekly-skill/scripts/schema_probe.py \
  --input /input/case.json --task /input/task.md \
  --out /app/work/schema_summary.md --json-out /app/work/schema_summary.json

python3 /skills/weekly-skill/scripts/ingest_sources.py \
  --input-dir /input --out /app/work/sources_index.json
```

若 `python3` 不可用改用 `python`；若 Skill 根目录不是 `/skills/weekly-skill`，以本 `SKILL.md` 所在目录为准。
- 立即阅读 `schema_summary.md`，逐字核对 `case_id` 与 `output_contract` 字段名。
- 对 `status="blocked"` 的扫描 PDF 或空页，先尝试环境 OCR/渲染工具，失败则保留页码与原因并标注 `blocked`，严禁把工具失败伪装成“无证据”。

### Step 2：冻结 DAG 子问题拆解与纳排规则（写 `work/research_plan.json`）
阅读具体研究问题后，按 `references/decomposition_and_search_plan.md` 冻结：
- 研究对象、干预/机制、对照、结局指标、时间窗、来源边界、纳排标准和停止条件；
- `Q1`（定义与基线）→ `Q2`（各比较效果，可并行）→ `Q3`（异质性、冲突、反例与敏感性）→ `Q4`（适用边界与研究空白）。
- 所有检索与工具调用追加记录至 `/app/work/trace.jsonl`（含步骤号、`Q`、工具与参数、输入、摘要、产物、错误、重试、下一步）。

### Step 3：关键词精准定位与原文摘录（禁止凭记忆复述）
使用索引检索而非把整篇 PDF 塞进上下文：

```bash
python3 /skills/weekly-skill/scripts/ingest_sources.py \
  --index /app/work/sources_index.json --search "关键术语 同义词" --top 12

python3 /skills/weekly-skill/scripts/ingest_sources.py \
  --index /app/work/sources_index.json --get S1:p2
```

- 表格数值务必核对表头、单位（区分大小写）、分母与随访时间窗。
- 重复报告（预印本 vs 正式版、同队列多篇）保留映射，按**独立研究（`study`）**计数，文献篇数与独立研究数分开报告。
- 在 `/app/work/audit.json` 中记录 `sources`（可直接留空或只补手工修正段落，后续 `--sources-index` 会自动合并）、`screening`（逐条 `include`/`exclude`/`pending` 与理由）、`claims`（每条含 `id`、`kind`: `fact`/`inference`/`unknown`、`text`、`refs`）。

### Step 4：生成证据矩阵、冲突报告与 `result.json`
执行矩阵与审计引擎（支持 `--sources-index` 自动并入原文索引，避免手抄 `sources`）：

```bash
python3 /skills/weekly-skill/scripts/matrix.py /app/work/audit.json \
  --sources-index /app/work/sources_index.json \
  --out /app/output/evidence --case /input/case.json
```

核心判定硬规则：
1. **引文核验**：未命中原文定位的引用不参与冲突判定；退出码 `2` 表示存在断链/缺口，须回原页核对或撤回判断后重跑。
2. **合并模式（`pool=true`）**：准备直接合并 ≥2 项独立研究时，每条 ref 必须填满 `study`、`window`、`outcome`、`unit`、`population`、`comparator` 六个非空字符串；不一致或缺失时分层报告并写明未合并理由。
3. **冲突判定**：仅当同一比较口径、不同独立研究且方向明确（有利/不利/无差异）时才标“相反结论”；`increase`/`decrease` 等无利弊方向词和“无显著差异”均按未知处理。排除与待定文献不参与冲突判定。
4. **敏感性与空白**：核心结论必须写明**撤掉最强单一证据后结论是否翻转**；空白限于已检索范围并指明消除缺口所需证据类型；拟议实验或后续工作用将来时。
5. 将综合结论、拆解 DAG、检索日志路径、证据矩阵/冲突报告相对路径、敏感性分析、研究空白与诚实 `status` 写入 `/app/output/result.json`，保留原始 `case_id` 与全部 `output_contract` 必需字段。

### Step 5：最终合同与引文闭环验收（预留最后 20% 预算）
运行独立校验门禁：

```bash
python3 /skills/weekly-skill/scripts/validate_result.py \
  --result /app/output/result.json \
  --case /input/case.json \
  --audit /app/work/audit.json \
  --sources-index /app/work/sources_index.json \
  --evidence-dir /app/output/evidence \
  --out /app/work/validation_report.json
```

对照 `references/evidence_rubric_checklist.md` 修复全部 `errors` 与可补齐的 `warnings` 后重跑，直到 `ok: true`；确属材料缺失或工具失败时保留 `status: "partial"` 并诚实说明边界。最后检查 `/app/output/result.json` 无占位符、无个人凭证或本地私有路径。
