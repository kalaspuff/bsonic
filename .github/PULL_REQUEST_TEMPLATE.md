<!-- Title: conventional commit, e.g. "feat(collection): add find_one_and_update". It becomes the changelog entry. -->

## What and why

## Checklist

- [ ] Tests cover the change (against real MongoDB where behaviour touches the server: standalone, replica set and sharded cluster)
- [ ] Docs updated (guide, `docs/reference/*`, `docs/architecture.md` for structure, an ADR if a decision was made)
- [ ] `make check` passes locally (lint, types, clippy, consistency, tests)
- [ ] Breaking change? Marked with `!` in the title and explained above
