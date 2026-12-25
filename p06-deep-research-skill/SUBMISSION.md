# 好任务

多来源深度研究与文献综述任务中，基础 Agent 常见问题是：问题拆解流于表层关键词、检索无依赖与停止准则、手抄 PDF 原文导致引文改写失配、同一队列多篇报告重复计数、遇到相反结论直接投票或笼统写“尚存争议”，以及在有限请求预算下遗漏最终 `result.json` 的合同字段。

本 Skill（`v4`）面向限定材料的多来源深度研究、系统筛选、趋势综述与选题评估，将“输入探测 → 原文索引 → DAG 拆解 → 定位抽取 → 证据矩阵与冲突报告 → 合同与引文闭环验收”沉淀为纯标准库可复跑流水线。不负责替代人工同行评议，也不宣称未执行检索的全球完备性。

# 好作品

本包为纯 UTF-8 文本与 Python 3.9+ 标准库脚本，无需联网、无需安装第三方依赖：

| 路径 | 作用 |
|---|---|
| `SKILL.md` | 面向 DeepSeek Harness（64 req / 900s）的 5 步预算感知执行流程与硬规则 |
| `scripts/schema_probe.py` | 一步探测 `/input/case.json`、`task.md` 与挂载材料，输出 `case_id`、`output_contract` 必需字段与文件哈希清单 |
| `scripts/ingest_sources.py` | 调用 `pdftotext -layout`（及 CSV/JSON/MD/TXT/HTML 纯 Python 解析）构建精确原文索引 `sources_index.json`，提供 `--search` 与 `--get SID:LOCATOR` 零手抄定位 |
| `scripts/audit.py` | 结构审计：判断 ID、证据存在性、合并六字段一致性、引文原文命中校验 |
| `scripts/matrix.py` | 增强支持 `--sources-index` 自动合并原文索引；输出 `evidence_matrix.csv`、`conflict_report.md`、`summary.json` |
| `scripts/validate_result.py` | 最终门禁：校验 `case_id` 一致性、`output_contract` 字段完整非空、无占位符、证据产物齐全且全部引用可回链 |
| `references/decomposition_and_search_plan.md` | 四层 DAG 子问题拆解与停止规则模板 |
| `references/evidence_rubric_checklist.md` | 交付前 9 项质量与边界自查清单 |

## 相对 v3 的核心升级（面向真实评测短板）
1. **零手抄原文索引（省步数 + 降幻觉）**：Agent 无需在上下文中重写大段原文，直接用 `--search` 定位、`--get` 取短引文，再通过 `matrix.py --sources-index` 自动合并验真。
2. **输入合同与产物双门禁**：开工前 `schema_probe.py` 锁定字段，收尾时 `validate_result.py` 核验 `case_id`、必填字段、占位符、断链与产物完整性。
3. **更强的生态复用性**：补齐 DAG 拆解模板与交付自查清单，支持任何科研领域快速复用。

# 好效果

- **上一版平台实测基线**：`v3`（`attempt 180378`）在正式评测获得 **67.0 / 100**（无 GitHub 附加分，状态 `final`）。
- **本地回归验证**：`v4` 在包外 `P06/v4_tests/` 完成原有 32 项矩阵/冲突/去重/回归测试，并新增覆盖 `schema_probe.py`、`ingest_sources.py`、`matrix.py --sources-index`、`validate_result.py` 与完整端到端模拟 case 的专项自动化测试（共 45+ 项全部通过，详见本地测试日志）。
- **限制与诚实声明**：`v4` 尚未在官方隐藏案例上重新提交评测，不声称 `v4` 的线上得分。扫描版 PDF 在缺少 OCR 工具时会如实标为 `blocked`；字符串匹配不能替代语义真伪与偏倚风险的专业判断。
