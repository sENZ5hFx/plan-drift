# Outcome-first jobs

The user assigns an outcome. The job reads the approved base, does the work in a disposable clone, and returns the patch and receipt. No source checkout changes, branch writes, upload, or merge happen in this authoring layer. Background permissions are separate. Design: [do-work adapters](../plans/do-work-adapters.plan.md).

## Fix a broken npm lock

Use this when the project's declared dependencies already reflect the intended change, but the committed lockfile is out of sync. Approve `package-lock.json` in the committed plan. No one supplies a patch or picks a package version:

```sh
python3 repair_candidate.py --repo APP --base FULL_COMMIT_SHA \
  --plan plans/current.plan.md --output ~/npm-sync-result \
  npm-sync --npm-cache ~/.npm
```

This supports a single npm project, an existing v2/v3 registry lock, and a populated npm cache. It fails closed for project npm configuration, overrides, workspaces, links, non-registry inputs, or a failed frozen install. A healthy lock returns a receipt only, not a pointless patch. `npm ci` proves a frozen install against this environment's cache; app tests, an advisory scan, public CI and deployment are separate.

## Write a settings validator

Allow the new destination in the committed plan. The authoring job reads `.env.example`, never a real credential file. It writes Python logic that explains which settings are missing without revealing their values.

```sh
python3 repair_candidate.py --repo APP --base FULL_COMMIT_SHA \
  --plan plans/current.plan.md --output ~/env-guard-result \
  env-guard settings_check.py
```

The generated file is a candidate for your app to import. It does not replace existing code or wire itself into production.

## Algorithms and products

These two built-in jobs make real changes without somebody preparing a patch. They are not an arbitrary product generator. A future provider-backed authoring worker should consume an approved goal, acceptance criteria, a pinned base, an allowed read set, and write constraints. It returns a patch and a record of the decisions it made, without push credentials or authority to expand the plan. The existing patch lane can already check externally generated code from an authorized author; independent behavior tests and signed promotion remain separate.
