# 多设备容量排程与自动错峰扩展规范（按需阅读）

> 仅当输入 `case.json` 明确包含 `schedule_contract` / `resource_schedule` / `schedule_plan` 或带整数时长与明确预约窗的 `resource_contract` + `steps` 时才需阅读本规范；纯科研方案案例无需关注此文件。

## 调用方式
`solve_case.py` 会自动检测并调用 `scripts/resource_scheduler.py`；也可单独复跑：

```bash
python3 /skills/weekly-skill/scripts/resource_scheduler.py \
  --input /input/schedule_contract.json --out /app/work/schedule_report.json --pretty
```

## 原生合同自动识别
- 若 `resource_contract` 已有明确预约窗或并发槽字段，且候选 `steps` 全部为正整数分钟并含可调度设备引用，自动转换为排程作业；耗材/试剂不占设备并发。
- 未显式给出并发槽时按 1 槽处理；旧 `capacity`（累计用量/机时）**绝不**被重解释为并发槽。
- 无 `depends_on` 的步骤按原计划顺序串行，同 `parallel_group` 成员组成并行块；无设备引用的分析/整理步骤参与依赖与总时长，不占设备容量。
- `allowed_windows` 可限制步骤自身可执行窗；越界报告 `outside_allowed_window` / `crosses_task_window_gap` / `crosses_task_window_boundary`。

## 显式合同示例（自拟测试字段，非官方隐藏 schema）
```json
{
  "schedule_contract": {
    "resources": [
      {"resource_id": "reader", "concurrent_capacity": 1,
       "booking_windows": [[0, 60]], "available": true}
    ],
    "allow_reschedule": false
  },
  "candidate_plans": [
    {"id": "v1", "schedule": {"jobs": [
      {"id": "prep", "resource_id": "reader", "duration": 20, "demand": 1},
      {"id": "read", "resources": ["reader"], "duration": 30, "demand": 1,
       "depends_on": ["prep"], "parallel_group": "optional-group"}
    ]}}
  ]
}
```

## 硬规则与授权边界
1. **半开区间 `[start, end)` 与整数**：同刻释放先于占用，时长与占用必须为正整数。
2. **预约窗**：任务必须完整落入每个所用资源的**单一**原始预约窗，不可跨空档拼接。
3. **锁定优先**：固定起止默认锁定；仅当显式写入 `allow_reschedule: true` / `auto_stagger: true` / `adjustable: true` / `locked: false` 时才允许搜索新起点；任务级 `locked: true` 或 `adjustable: false` 始终优先。
4. **并行组与依赖**：同 `parallel_group` 共享起点；依赖满足 `predecessor.end <= successor.start`；依赖环与组内无解直接判 `infeasible`。
5. **多设备共享**：`resources` / `allocations` 映射要求所有设备在同一可行起点且容量不超限；窗错位报 `resource_window_misalignment`。
6. **目标与搜索状态**：先满足全部硬约束再最小化 `max(end)`（同时记录 `makespan` 与 `sum_end`）；默认节点上限 50000，耗尽标记 `not_found`（`not_mathematical_unsat=true`），不冒充数学无解。
7. **无解诊断与审计**：输出 `code`、`interval`、`tasks`、`resource_id`、`capacity`、`peak_demand`、`excess`、`suggestion` 及累计窗口诊断（`deadline_capacity_insufficient` / `release_capacity_insufficient`）；`plan_audit.py` 通过 `resource_schedule_recomputes` 独立重算校验。

## 合成自测示例
```bash
python3 -B scripts/resource_scheduler.py --input examples/scheduling/auto_stagger.json --pretty
python3 -B scripts/resource_scheduler.py --input examples/scheduling/fixed_infeasible.json --pretty
python3 -B scripts/resource_scheduler.py --input examples/scheduling/multi_device_workflow.json --pretty
```
