# Turn an outcome into a checked candidate without a user-supplied patch

Problem: The existing runner applies a supplied patch or version edit; setup and CI failures should be fixed without those manual inputs.
Shape: Add two opt-in jobs to the existing bounded batch and scope checker: (1) npm-sync detects manifest/lock drift, regenerates the lock offline in a disposable clone, and proves frozen install with scripts disabled; (2) env-guard reads only the example's required names, writes a new standard-library Python startup validator, and records its proof. Use committed plans, never write the original checkout, never push or merge from an authoring job. Design decisions by Haley: outcome-first, practical relief, and repo read/write plus original logic. Implementation and generated candidates are AI-assisted drafts.
Rejected: Guessing desired dependency versions; ingesting real .env or executing repo scripts; a broad hosted shell with write authority; marketing limited generators as arbitrary product generation.
Risks / falsification: No code should run from package lifecycle, real env values should never be read/reportable, cache misses should block, unsupported manifests should stop, fresh install proof needs an actual npm ci. Verify output replays and scope. If either adapter touches original source or authority files, or fabricates passing evidence, stop.
Strongest objection: This is still two recipes. Correct. The architecture is shared; these make the first two problems genuinely hands-off after scope approval. Arbitrary product authorship should be a separate isolated authoring service with required independent behavior checks, not an unchecked mode of these recipes.

```plan-manifest
{"edits":[{"file":"repair_candidate.py","max_changed_lines":72},{"file":"repair_batch.py","max_changed_lines":57},{"file":"README.md","max_changed_lines":45}],"new_files":["work_npm_sync.py","work_env_guard.py","tests/test_work_npm_sync.py","tests/test_work_env_guard.py","docs/authoring.md"],"max_total_changed_lines":960}
```
