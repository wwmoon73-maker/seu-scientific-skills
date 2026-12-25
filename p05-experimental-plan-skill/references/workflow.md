# 工作流程与调用说明

## 目录约定

| 路径 | 用途 |
|-|-|
| `/skills/weekly-skill/` | 本 Skill 安装位置（只读资源） |
| `/input/case.json` | 组织方案例输入：目标、来源、候选、资源合同、参数域、预算、时间、修订请求、`output_contract` |
| `/input/task.md` | 任务说明、输出要求、评分维度和边界 |
| `/input/` 其他文件 | 真实来源材料（PDF/TXT/MD/CSV/JSON）；运行时按实际文件读取 |
| `/app/work/` | 中间产物：schema 摘要、候选分析、审计报告 |
| `/app/output/` | 最终交付：`result.json` 及辅助验证文件 |

## 调用命令

```bash
python3 /skills/weekly-skill/scripts/schema_probe.py \
  --input /input/case.json --task /input/task.md --out /app/work/schema_summary.md

python3 /skills/weekly-skill/scripts/solve_case.py \
  --input /input/case.json --task /input/task.md \
  --out /app/output --work /app/work --pretty

python3 /skills/weekly-skill/scripts/plan_audit.py \
  --case /input/case.json --result /app/output/result.json \
  --task /input/task.md --out /app/work/audit_report.json
```

Windows 或无 `python3` 时使用 `python`；也可把脚本路径替换为安装目录的相对路径。脚本只使用 Python 标准库；读取 PDF 时使用系统 `pdftotext`（缺省时相应来源标记为 `pdf_tool_missing`，不要伪造文本）。

## 执行阶段

1. **读取**：完整读取 `task.md`、`case.json`，列出 `/input` 实际文件。
2. **探测**：运行 `schema_probe.py`，检查字段识别、候选数量、资源合同、参数域、修订块。
3. **生成**：运行 `solve_case.py`。脚本按原约束评估所有候选并选择，再按修订约束重评；若无可行候选，尝试合同允许的替代或裁剪，否则返回部分结果。
4. **补全**：按 `contract_field_status` 处理 `unpopulated_requires_agent`；逐条核对 `mapped_from_canonical`。
5. **核验**：用原始 `case.json` 与来源材料核对数字、单位、阈值、资源合同和修订条款。
6. **审计**：运行 `plan_audit.py`；有失败项就修复并重跑。
7. **交付**：保留 `result.json`，在最终答复中报告状态、选中方案、成本和未解决项。

## 状态语义

- `complete`：输入可解析，至少有一个候选，最终方案满足全部可验证硬约束，输出合同字段齐全。
- `partial`：输入可解析但缺少关键字段、没有候选、最终方案仍违反硬约束，或关键来源/确认项无法核实；`missing_information` 与 `uncertainties` 必须说明缺什么。
- `failed`：输入完全无法解析或脚本无法安全生成结果；仍写出带 `case_id`、原因和错误类型的 JSON，便于复核。

## 失败处理

- `case.json` 不存在或非法 JSON：写出 `status: "failed"` 的 `result.json`，说明读取错误；不要编造输入。
- 未找到候选方案：返回 `partial` 骨架，并在 `missing_information` 中写明“未识别到候选方案”。
- 未找到资源合同：仍可评估有限参数域，但将成本、容量和可用性标为未验证；不要默认资源可用。
- 修订后无可行候选：保留最佳不可行候选与所有硬违规；`status: "partial"`，说明需要的预算、时间、资源或范围变更。
- 字段映射不足：在 `contract_field_status` 中标为 `unpopulated_requires_agent`，由 Agent 从真实输入补充，不能留空。
