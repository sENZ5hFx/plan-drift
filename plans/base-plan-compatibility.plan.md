# Point the repair checker at the committed plan in its isolated repository

corrects: [operator-workbench.plan.md](operator-workbench.plan.md) and [repair-candidates.plan.md](repair-candidates.plan.md).

Problem: main advanced to v0.1.1 while the workbench was prepared. The newer checker refuses external plan paths, correctly. The isolated merge candidate exposed 15 failures before code or rollout.
Shape: Use the same approved repository-relative plan path in the disposable repository, with the exact bytes proved at the base SHA. A repair already checks the plan out and fails closed if path/bytes differ. Promotion uses a no-checkout disposable clone and materializes only the committed plan at that path for backward compatibility. Re-run both current trees without touching the deterministic checker.
Rejected: Relaxing v0.1.1 path validation, using its opt-out, or copying a candidate-controlled plan would bypass the new trust boundary.
Risk/falsification: Refuse symlink or nonregular plans, compare bytes, and prove both checker versions support the exact candidate. If any stale or self-edited plan is accepted, do not ship.
Strongest objection: Materializing a plan in a checkout can look like trusting working-tree input. The only bytes come from the independently pinned base and scope still uses the staged candidate; the newer checker independently reloads the base plan.

```plan-manifest
{"edits":[{"file":"repair_candidate.py","max_changed_lines":36},{"file":"promote_candidate.py","max_changed_lines":16}],"max_total_changed_lines":49}
```
