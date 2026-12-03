# Approved write adapter

corrects: [operator-workbench.plan.md](operator-workbench.plan.md) (extends the earlier patch/npm adapters; all promotion and scheduling limits remain unchanged).

Problem: Manually preparing a patch defeats convenience for precise, repeatable fixes.
Shape: Add a built-in UTF-8 exact replacement adapter. Its operator-supplied path and before/after values are data; the old text must occur once. Only the existing disposable clone is written, under the committed plan's file and line budget. In batch mode this uses the same per-job receipt and success rules.
Rejected: A shell/tool whitelist alone cannot bound command effects. Regex replacement may silently hit several places. Retrying with a fuzzy match silently chooses new scope. A public always-on writer would require separately gated authentication, isolation, quotas and secret handling.
Risks and falsification: A stale or ambiguous replacement must be refused. Symlinks, path traversal, binary files, writes to original checkouts or modification of the committed plan are stop-ship defects. A working sample must actually change a cloned file and produce a patch that replays exactly.
Strongest objection: Exact replacement cannot infer arbitrary new code. Correct: patches or a separately approved authoring agent handle open-ended changes. The runner can make a scoped edit itself, but it never invents permission.

```plan-manifest
{"edits":[{"file":"README.md","max_changed_lines":70,"strategy":"patch"},{"file":"repair_candidate.py","max_changed_lines":66,"strategy":"patch"}],"new_files":["repair_batch.py","idea_brief.py","promote_candidate.py","tests/test_repair_batch.py","tests/test_promote_candidate.py","docs/promotion.md","examples/repair-batch.json","site/*"],"max_total_changed_lines":1700}
```
