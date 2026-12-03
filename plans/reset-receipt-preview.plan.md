# Keep the receipt preview bound to the selected files

Problem: The verified current preview keeps an earlier result after a file picker changes. A previous asynchronous check can also finish after the selection changed.
Shape: Clear the output for either picker and ignore results/errors from older checks. Keep the current hashing, file handling and messages.
Alternatives: Clearing only on submission leaves stale output; clearing without invalidating pending work can restore the stale result. Disabling file pickers during a check unnecessarily blocks the user.
Risks and falsification: Old work must not write a result or control the submit button after a newer check starts. The regression fixture changes both pickers separately and controls an in-flight check.
Strongest objection: One reset listener per input is enough. The browser hash is asynchronous, so a small per-check counter is also required to preserve the result's identity.

```plan-manifest
{"edits":[{"file":"site/plan-drift-preview.html","max_changed_lines":32},{"file":"site/test-preview.mjs","max_changed_lines":50}],"max_total_changed_lines":75}
```
