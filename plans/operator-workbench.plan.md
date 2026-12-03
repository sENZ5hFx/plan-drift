# Operator workbench: batch, explore, verify, promote

## Problem
The first companion handles one fix at a time and stops at a patch. The public landing reads like a checker, not the path from idea or fix to a safely merged change. A batch needs visible partial results, and a merge needs independent behavior evidence.

## Proposed shape
Add a local JSON queue with explicit tasks and dependencies. It validates the entire batch before creating outputs, applies the existing patch/npm adapters, continues independent work after failures, and emits machine-readable summaries. Add an offline idea tool that uses a supplied goal, friction and current workflow to produce ranked, testable product proposals; ideas never become code or merge authority. A separate promotion command accepts exact signed operator evidence, rechecks scope against a committed plan, and may advance a local branch only with an explicit apply and compare-and-swap. The public surface is a no-account demo that never sends selected files and distinguishes local tools from a hosted service. Keep existing customer terms and payment links; show proposed list pricing without a checkout route.

## Rejected alternatives
An unrestricted shell queue or a live worker with repository credentials would let scheduled jobs cross the repo and change scope. A paid model or generic perpetual agent loop conflicts with zero added spend, private code boundaries, and process control. Blind auto-merge, auto-signing our own evidence, and treating skipped tests as green make receipts meaningless. Repricing existing customers or sending new-price visitors to existing Stripe checkout would misrepresent terms.

## Risks and falsification
A dependency cycle, rejected patch, or upstream failure must leave an explicit status and never silently stop independent jobs. If signed stale, wrong-branch or out-of-scope evidence can advance a ref, stop release. If an idea card implies novelty verification, or sample receipts look like actual production evidence, change the copy. If the preview submits source or changes old checkout URLs, rollback. A live Cloudflare deployment is not proven by a preview.

## Strongest objection and answer
Stacked tasks may suggest fixes can depend on and build on one another in the same checkout. In this version, prerequisites order and gate jobs; they do not implicitly rebase code. Each job remains pinned to a committed base and produces its own receipt. Produce a combined patch and plan when the changes must ship together. Running once locally is also not a hosted scheduler; visibility is explicit.

```plan-manifest
{"edits":[{"file":"README.md","max_changed_lines":60,"strategy":"patch"}],"new_files":["repair_batch.py","idea_brief.py","promote_candidate.py","tests/test_repair_batch.py","tests/test_promote_candidate.py","docs/promotion.md","examples/repair-batch.json","site/*"],"max_total_changed_lines":1550}
```
