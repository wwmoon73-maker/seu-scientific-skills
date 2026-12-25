# 校验规则与算术口径

## 1. 参数有限域

对每个候选参数读取其声明域：

- 枚举：`values` / `allowed_values` / `enum` / `levels`；
- 范围：`min`、`max`、`step`（含 `range`、`bounds`）；
- 参数元数据中的内嵌域；
- 修订块中的 `domain_updates`。

判定规则：

- 枚举必须精确匹配（数值容差 `1e-9`）；
- 数值必须在 `[min, max]` 内，且若声明 `step`，`(value - min) / step` 必须为整数（容差 `1e-9`）；
- 不在域内为硬违规 `parameter_out_of_domain`，不得擅自“吸附”到最近值，除非任务明确允许；即使吸附也必须在 `change_log` 记录。
- 域值缺失时在 `uncertainties` 标明“无法验证有限域”，不得默认为通过。

## 2. 资源、容量与可用性

资源合同字段（兼容常见同义名）：

- 标识/名称：`resource_id` / `id` / `name` / `sku`；
- 单价：`unit_price` / `price_per_hour` / `price_per_day` / `hourly_rate` / `rate` / 嵌套 `price.amount`；
- 单位：`unit` / `billing_unit` / `price_unit`；
- 容量/剩余：`capacity` / `remaining` / `available_quantity` / `available_hours` / `stock` / `slots_available`；
- 已占用：`booked` / `used` / `reserved` / `allocated`；
- 可用性：`available` / `in_stock` / `status`（`unavailable`、`maintenance`、`out_of_stock`、`booked` 视为不可用）；
- 替代项：`substitutes` / `alternatives` / `backup`；
- 最低数量：`minimum_quantity` / `min_qty` / `minimum_samples` / `min_units`；
- 预约窗口：`available_windows` / `windows` / `slots`，每个窗口含 `start`/`from` 与 `end`/`to`；
- 提前期：`lead_time_days` / `lead_time`。

判定规则：

- 资源只有被候选实际使用（数量 > 0）时才受可用性约束；未使用但不可用的资源不构成该候选的违规。
- 使用不可用资源为硬违规 `resource_unavailable`；
- 数量超过 `remaining = capacity - booked` 为硬违规 `resource_capacity_exceeded`；
- 候选指定预约开始时间且不在任何可用窗口内，为硬违规 `outside_booking_window`；
- 资源名无法匹配合同时，记录 `unresolved_resources`，不要自行假定价格或可用性。

## 3. 成本重算

对每条使用记录：

```
line_cost = quantity × unit_price
total_cost = Σ line_cost
budget_remaining = budget_amount − total_cost
```

- 始终使用合同单价重算，候选自报总价只作为 `stated_total` 对照；二者不一致时记录 `stated_vs_recomputed_mismatch`，最终以重算值为准。
- 舍入：金额保留 2 位小数用于展示，内部比较使用容差 `1e-6`。
- 成本超过预算为硬违规 `budget_exceeded`。
- 所有中间值必须进入 `arithmetic`，包含 `expression`、`inputs`、`value`、`unit`、`source_refs`。

## 4. 时间与并行步骤

- 步骤时长兼容 `duration_min` / `minutes` / `duration_hours` / `hours` / 文本 `90 min` / `2 h`。
- 同一 `parallel_group` 的步骤取最大时长，其余步骤按依赖顺序串行求和。
- `total_duration_min = serial_minutes + Σ max(parallel_group_minutes)`。
- 超过 `time_limit.max_hours` 或等价时间限制为硬违规 `time_limit_exceeded`。
- 资源为时间单位时，其使用时长不得低于关联步骤所需时长；运行时用显式 `resource_refs` 或步骤名称中的资源词干做保守关联，避免把机时裁到无法覆盖步骤。

## 5. 修订约束

修订块可能包含：

- 新预算：`new_budget` / `revised_budget` / `budget` / `budget_cap`；
- 新时间限制：`new_time_limit` / `revised_time_limit` / `new_deadline`；
- 不可用资源：`unavailable_resources` / `unavailable_conditions` / `withdrawn` / `out_of_stock` / `maintenance` / `blocked` / `cancelled`；
- 参数域更新：`domain_updates` / `domain` / `restricted_values` / `allowed_values`；
- 自由文本 `trigger` / `reason`：必须原样保留在 `revision.revision_blocks`，并进入变更日志和结论范围影响。

判定顺序：

1. 用修订后的预算、时间、不可用资源和参数域重新评估所有候选；
2. 若存在可行候选，按排名选择；
3. 若均不可行，仅允许合同明确支持的修复：
   - 用 `substitutes` 中的可用替代资源替换不可用资源，并记录等效性待确认；
   - 将带 `minimum_quantity` 的可调整资源数量裁剪到不低于最低值（机时还必须覆盖关联步骤时长）；
4. 修复后重新评估；若仍不可行，保留最高排名候选、列出全部硬违规，`status: "partial"`。

## 6. 审计判定

`plan_audit.py` 的硬失败项：

- 结果文件或案例文件不存在/非法 JSON；
- `case_id` 不一致；
- `output_contract` 必需字段缺失、为 `None`/空字符串，或仍为 `status: "unpopulated"`；
- 六类要素为空；
- 任一候选 ID 未被分析；
- 算术为空或可重算项数值不一致；
- 成本分项之和与合计不一致；
- 来源存在但结果未保留；
- 出现 `TODO`、`TBD`、`FIXME`、`[derive]`、`lorem ipsum` 等占位标记。

警告项（不使审计失败，但必须处理或说明）：最终方案仍不可行、必需字段为空列表/空对象、`task.md` 不可用。
