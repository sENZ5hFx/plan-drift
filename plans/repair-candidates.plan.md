# Add local repair candidates (before building)
## Problem
The published checker can detect drift, but it has no way to produce a repair artifact. A static public landing page cannot safely write to private repositories.
## Shape
Add a separate standard-library CLI. It consumes a plan committed at the exact expected current base plus a supplied patch or an exact npm dependency update. In a disposable clean clone it applies the input, checks the staged diff using the unchanged checker and emits a SHA-256-bound patch and evidence receipt. Node dependency generation is offline and disables lifecycle scripts. The original repository stays untouched. Product documentation names exactly what is and is not verified.
## Alternatives rejected
Making the checker itself mutate code gives the writer control of the evidence. Putting a token or a terminal behind the public Worker extends credentials and production access unnecessarily. Running arbitrary target-repo tests in this first CLI would execute target code with the caller’s account; a separate trusted sandbox must run release tests against the exact patch. Generic unaudited lockfile text substitution is not a package-manager resolution.
## Risks
A conforming patch can still be wrong; a known pinned version can still be unsafe. npm cache misses, unsupported stacks, stale bases, workspaces and unusual lockfile shapes must fail explicitly. Git textual patches and run receipts are not proof of behavioral correctness. A public deployment is separate from the local package.
## Falsifying evidence
If an out-of-scope patch passes, the clone or source tree is mutated outside the candidate area, package scripts run, lock resolution alters direct dependencies besides the named one, or a SHA no longer matches the artifact, this design is not ready. A package-manager fixture must demonstrate a real lockfile update.
## Strongest objection
An approved patch is not an autonomous code author. Correct: this first layer makes applying and checking a patch reliable without claiming it discovers a fix. A human or an existing coding agent can generate the input; release verification and publication stay independent.
## Plan
```plan-manifest
{"edits":[{"file":"README.md","max_changed_lines":32,"strategy":"patch"}],"new_files":["repair_candidate.py","tests/test_repair_candidate.py"],"max_total_changed_lines":490}
```
