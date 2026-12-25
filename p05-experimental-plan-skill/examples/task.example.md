# Synthetic example task (NOT a hidden evaluation case)

This file accompanies `minimal_case.json` to demonstrate how the Skill reads `/input/task.md`.
All names, numbers, prices, and availability states are synthetic and must not be treated as real
protocols, vendor quotes, bookings, or safety approvals.

## Request

1. Evaluate the three versioned candidate plans v1, v2, and v3 against the resource contract,
   finite parameter domains, budget, and time limit in `minimal_case.json`.
2. Select the best feasible plan and explain why the others fail or rank lower.
3. Apply the revision: the budget becomes 450 USD and `reagent_special` becomes unavailable.
   Preserve the revision reason, the version lineage, the change log, and the effect on the
   conclusion scope.
4. Re-validate the revised plan. If the selected candidate can be repaired using only
   contract-declared substitutions or declared minimum quantities, record every change; otherwise
   return `status: "partial"` and state what cannot be claimed.
5. Every numeric result must be reproducible from the recorded arithmetic expressions and inputs.

## Output

Write `/app/output/result.json` following the `output_contract` in `minimal_case.json`.
