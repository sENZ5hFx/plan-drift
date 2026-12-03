# Prevent source-local Git hooks and filters from running

corrects: [approved-write.plan.md](approved-write.plan.md) and [operator-workbench.plan.md](operator-workbench.plan.md).

Problem: Source worktree preflight must not invoke repository-local executable Git settings.
Shape: Force Git's fsmonitor and hooks off in both executors; refuse configured source filters before inspecting a source worktree, suppress optional index writes, and bound Git transports to file during local clone. Pin settings in the trusted process environment. Add focused tests for configured filter refusal and override semantics without executing any hook.
Rejected: Trusting local repo configuration undermines disposable isolation. Ignoring source worktree cleanliness would hide pre-existing work. Overwriting user configuration would alter its behavior outside the run.
Risks and falsification: Repositories with intentional filters may require a sterile checkout; disallow until a supported safe route exists. If an inherited setting wins or repo filters reach a source status, stop promotion.
Strongest objection: Less convenience for Git LFS. Answer: preserve both LFS configuration and developer work; fail closed explicitly instead of turning execution back on.

```plan-manifest
{"edits":[{"file":"repair_candidate.py","max_changed_lines":32},{"file":"promote_candidate.py","max_changed_lines":18},{"file":"tests/test_repair_batch.py","max_changed_lines":32}],"max_total_changed_lines":82}
```
