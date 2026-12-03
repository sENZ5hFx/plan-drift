# Promote the commit that passed

Plan Drift promotes one local candidate commit at a time. It independently reruns scope checking and accepts test evidence only from a key you trust. It never installs packages, runs the app's tests, pushes, or changes a checked-out branch. Design: [operator workbench](../plans/operator-workbench.plan.md).

1. Commit the approved plan to the destination branch. Apply the repair patch in a **separate** branch and commit it once, directly on that approved base. The destination branch must be checked out nowhere when you verify or apply promotion.
2. Generate the unsigned evidence template. Run the actual release checks on the exact candidate commit in an isolated environment. Have the independent test owner replace the empty `checks` list with the unique IDs and `"status":"passed"` for the checks that really passed. Sign the final bytes only after checks finish. Example evidence entry: `{"id":"pytest:unit","status":"passed"}`.
3. Preview promotion, then apply when ready.

```sh
python3 promote_candidate.py --repo APP --branch main --describe \
  --candidate FULL_CANDIDATE_SHA --plan plans/current.plan.md > checks.json

# The independent tester signs their final evidence JSON, not the empty template.
ssh-keygen -Y sign -f /secure/test-signer-key -n plan-drift checks.json

python3 promote_candidate.py --repo APP --branch main \
  --evidence checks.json --signature checks.json.sig \
  --allowed-signers /secure/allowed_signers --principal ci@example.test

# Same verified inputs; add --apply for the actual fast-forward.
python3 promote_candidate.py --repo APP --branch main \
  --evidence checks.json --signature checks.json.sig \
  --allowed-signers /secure/allowed_signers --principal ci@example.test --apply
```

The operator provisions `allowed_signers` outside the Git repository and every linked worktree. Each applicable line is an OpenSSH allowed-signers entry such as `ci@example.test ssh-ed25519 AAAA...`. Keep the corresponding private key separate from the code generator and restrict the signer to your real validation process. The tool verifies the signer, not the adequacy of your test list. Use signer policy that requires all of your release gates; this CLI does not define them.

The signed evidence binds the exact origin URL (or the local Git common directory for an originless repository), branch, base, candidate commit/tree, committed plan bytes, and candidate diff. A changed base, wrong signature, changed plan, nonpassing check, or scope violation stops promotion. The final write is a compare-and-swap fast-forward of that branch ref, without hooks. Do not concurrently check out or reconfigure the destination while promoting. A local ref update is not a GitHub merge or a production deploy.
