# 示例说明（合成示例，非正式测试）

本目录提供一组最小调用示例，用于说明输入接口、输出结构和审计方式。

- `minimal_case.json`：合成案例。包含 3 个版本化候选方案、有限参数域、资源/价格/预约合同、预算与时间限制，以及“预算缩减 + 资源不可用”的修订请求。文件内 `_note` 明确标注 `SYNTHETIC EXAMPLE ONLY`，不代表真实实验、供应商报价、设备预约或安全审批。
- `task.example.md`：与 `minimal_case.json` 配套的示例任务说明。
- `minimal_result.json`：运行 `solve_case.py` 生成的示例结果，**仅用于展示字段结构**，不是隐藏案例结果，也不是预制答案。
- `minimal_audit.json`：对 `minimal_result.json` 运行 `plan_audit.py` 得到的审计结果；该示例应通过全部检查。
- `scheduling/auto_stagger.json`：显式 `allow_reschedule=true` 的自动错峰合成示例（两个 20 单位任务共享容量 1，排为 `[0,20)` 与 `[20,40)`）。
- `scheduling/fixed_infeasible.json`：未授权调整时的固定时段无解合成示例，报告 `[10,20)` 的容量冲突、任务 A/B 与超量 1，且不移动锁定时间。
- `scheduling/multi_device_workflow.json`：共享设备、先后依赖、同步并行组与预约窗组合示例。

R5 起，只要 `resource_contract` 含预约窗/并发槽且候选步骤带设备引用，无需另写 `schedule` 块也会自动排程；`minimal_case.json` 未声明预约窗，因此仍只展示原计划校验，不触发设备排程。

复现命令（在 Skill 根目录执行）：

```bash
python3 scripts/schema_probe.py \
  --input examples/minimal_case.json \
  --task examples/task.example.md \
  --out /tmp/schema_summary.md

python3 scripts/solve_case.py \
  --input examples/minimal_case.json \
  --task examples/task.example.md \
  --out /tmp/example_out \
  --work /tmp/example_work --pretty

python3 scripts/plan_audit.py \
  --case examples/minimal_case.json \
  --result /tmp/example_out/result.json \
  --task examples/task.example.md \
  --out /tmp/example_work/audit_report.json
```

预期结果：`result.json` 的 `status` 为 `complete`；原约束下选中 `v2`（成本 540.0）；修订后为 `v2#revised`（成本 450.0，预算 450.0，可行）。实际运行值以命令输出为准，不要把这些合成数字当作真实实验数据。

排程示例可单独运行：

```bash
python3 scripts/resource_scheduler.py --input examples/scheduling/auto_stagger.json --pretty
python3 scripts/resource_scheduler.py --input examples/scheduling/fixed_infeasible.json --pretty
python3 scripts/resource_scheduler.py --input examples/scheduling/multi_device_workflow.json --pretty
```
