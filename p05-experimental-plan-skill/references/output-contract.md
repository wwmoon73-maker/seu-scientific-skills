# 输出合同与 result.json 结构

## 硬性规则

1. `result.json` 顶层必须包含原始 `case_id`，值与 `/input/case.json` 完全一致。
2. `/input/case.json` 的 `output_contract` 所列字段必须全部出现在 `result.json` 顶层；字段名保持原样，可增加额外字段，不能删除、改名或只放在嵌套对象里。
3. 每个必需字段必须有实际内容。确实无法从输入得到的事实要写入 `uncertainties` / `missing_information`，而不是编造。
4. 数字必须能由 `arithmetic` 中的 `expression`、`inputs`、`value` 复算；成本分项之和必须等于合计。
5. 不在提交文件中写入账号、令牌、API Key 或个人绝对路径。

## 顶层字段

| 字段 | 含义 |
|-|-|
| `case_id` | 输入案例标识 |
| `status` | `complete` / `partial` / `failed` |
| `goal` / `summary` | 研究目标与结果摘要 |
| `hypotheses` | 可检验假设，含操作化表述与来源/确认状态 |
| `variables` | 自变量、因变量、控制变量、混杂因素及操作定义、单位、测量方式 |
| `controls` | 空白/阴性、阳性/参考、载体、剂量梯度等对照，含排除的混杂 |
| `steps` | 带 `step_id`、名称、时长、依赖、并行组、资源引用、QC/判定的步骤 |
| `parameters` | 每个参数的最终值、单位、有限域、来源 |
| `resources` | 资源清单：数量、单位、单价、成本、容量/剩余、可用状态、提前期、替代项、来源 |
| `decision_criteria` | 判读/成功/停止标准，含阈值、时间点、异常判定 |
| `candidate_analysis` | 原约束下所有候选的评估：参数、成本分项、时长、域/资源/预算/时间校验、硬/软违规、排名分 |
| `selected_plan` | 原约束下最佳可行候选的摘要（ID、版本、参数、成本、时长、违规） |
| `revised_plan` | 修订后最终方案或修复后方案；包含完整步骤、资源、成本、时长、可行性与选择理由 |
| `arithmetic` | 每条计算的 `id`、`name`、`expression`、`inputs`、`value`、`unit`、`source_refs`、`note` |
| `validation` | 原约束/修订约束下逐候选可行性表，以及最终方案的域、资源、预算、时间校验 |
| `revision` | 修订原文块、变更约束、不可用资源、参数域更新、修复机制 |
| `change_log` | 逐项变更：`change_id`、`field`、`from`、`to`、`reason`、`source`、`impact` |
| `impact_on_conclusion_scope` | 修订前后成本/时长/参数差异，支持与削弱的结论，不可检验项，后续验证 |
| `risks` | 风险登记：失败模式、检测、触发阈值、立即响应、止损点、替代路径 |
| `contingencies` | 由风险派生的触发-响应-止损条目 |
| `confirmations` | 安全、伦理、设备预约、采购、专家确认项；全部 `not_confirmed` |
| `sources` / `evidence` | 来源和证据定位：`source_id`、标题、定位符、原文引用、支持说明 |
| `assumptions` | 显式假设与推导边界 |
| `uncertainties` | 不确定性、缺失信息、规划边界 |
| `missing_information` | 无法从输入确认但影响执行/结论的缺口 |
| `budget_and_cost` | 原/修订预算与成本校验汇总 |
| `schedule` | 最终方案时间线、总时长、机时、时间限制校验 |
| `traceability` | 字段来源、版本和证据映射 |
| `self_check` | 与公开评分维度对齐的自查项及证据 |
| `contract_required_fields` | 从 `output_contract` 解析出的必需字段列表 |
| `contract_field_status` | 每个必需字段的状态：`present_native`、`mapped_from_canonical`、`unpopulated_requires_agent` |
| `output_contract_echo` | 原始 `output_contract` 回声，供复核 |

## 合同字段映射

脚本会把常见的同义字段映射到规范字段，例如：

- `selected_plan_id` / `selected_candidate_id` → 从 `selected_plan.candidate_id` 取值；
- `revised_plan_id` / `final_plan_id` → 从 `revised_plan.candidate_id` 取值；
- `candidate_comparison` / `candidate_scores` → `candidate_analysis`；
- `risk_register` / `risk_analysis` → `risks`；
- `confirmations_required` / `pending_confirmations` → `confirmations`；
- `source_grounding` / `source_evidence` → `evidence`；
- `budget_analysis` / `cost_breakdown` → `budget_and_cost`；
- `timeline` / `time_analysis` → `schedule`；
- `revision_summary` → `revision`。

未识别的字段会被显式标成 `unpopulated_requires_agent`，不会静默省略。Agent 必须读取 `task.md` 和来源材料，补全这些字段后再审计。

## 最小示例

`examples/minimal_result.json` 是运行 `solve_case.py` 对 `examples/minimal_case.json` 生成的合成示例，**不是**隐藏测试集结果，也不是真实实验方案。该示例仅用于说明字段结构、算术记录和修订块格式。
