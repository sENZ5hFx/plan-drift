# Example plan: raise the tier 1 bulk discount by one small step

Raise the tier 1 bulk multiplier and the tier 1 discount by one small
step each in `pricing.py`, and add one test.

The change is deliberately small: two lines in the pricing module
(one multiplier, one discount), plus a five-line test that pins the
new tier 1 numbers. No other file is touched, no variable is renamed,
and nothing is reformatted.

Budgets below are honest upper bounds, not padding: 8 changed lines
in `pricing.py` (two replaced lines = 2 added + 2 removed, with room
for a small follow-on), one new test file, 20 changed lines overall,
and at most 20% of the original file's lines removed or replaced
(the default ratio
limit in `plan_drift.py`).

```plan-manifest
{
  "edits": [
    {
      "file": "pricing.py",
      "max_changed_lines": 8,
      "strategy": "patch"
    }
  ],
  "new_files": [
    "tests/test_*.py"
  ],
  "max_total_changed_lines": 20
}
```
