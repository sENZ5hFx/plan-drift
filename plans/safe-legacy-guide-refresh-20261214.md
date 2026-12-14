# Safe legacy generated-guide refresh

Problem: v0.2.0 and later pre-release installers generated different guide bytes. Refresh refuses even untouched legacy guides. Existing documentation describes a safe manual removal; the release PR retains that route.

Design: allow the exact known historical guide bytes (CRLF normalized as existing comparison) to be staged for review by `--refresh --no-commit` only. Keep ordinary/default commit refresh fail-closed on a differing guide because the existing installer commit path uses --no-verify. Do not add a hook bypass. Do not modify the active plan, custom guide, checker trust root, unrelated install targets, dirty-tree checks, or rollback rules.

Evidence: legacy guide SHA-256 (normalized UTF-8) ef34106f9b16c490b58ab82976b647f19d410af5faf02dc260be6bb49f48d208 from v0.2.0 installer Git blob ce43ea3a5dd8f06f08a9225f1c5df1af1ef05d8fc674ed288927be0fef8d9e3c; 06978772c5d4f09a2edef2f1eb6ac24b4a664d880403ef614c0fcd4ceafb9cc1 from main e9eebc8dd4b66936313e6535d9cb37452d6fd7d8d15d31e0cbb53e257d5b19aa installer blob 3eaffde9a2e8e1852e7a2b1e1fc02d26a716f7888ed1efab3c27b313869d887e. Both full source blobs were independently hashed.

Acceptance: exact legacy formats can be replaced without creating a commit, and a normal hook-enforced commit still needs a separately approved plan. Modified guides/default commit mode/non-refresh mode are rejected without guide changes. Existing tests remain. Verify exact candidate CI and independent review before any promotion. No package publishing or protected-branch write.

Alternatives: keep the manual migration (already documented), or automatically commit migration (rejected due to existing --no-verify path). This document is a design record, not an active plan or a claim of completed validation.
