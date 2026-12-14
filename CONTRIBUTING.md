# Contributing

Thank you for helping! In short:

1. Install Rust (stable) and [uv](https://docs.astral.sh/uv/), then run `uv sync` (it builds the
   native extension).
2. Make your change with tests and docs, following [AGENTS.md](AGENTS.md) (it is written for
   humans too): where code belongs, checklists for common changes, and the invariants in
   [docs/architecture.md](docs/architecture.md).
3. Run `make check` (what CI runs) and open a pull request with a conventional-commit title
   (`feat: ...`, `fix: ...`, `docs: ...`).

The tests need no Docker and no server of your own: the first run downloads a pinned MongoDB
into `~/.cache/bsonic/mongodb` and the tests start a standalone server on a free port. `make
test-topologies` runs the integration tests on a replica set and a sharded cluster too, `make
test-versions` on MongoDB 7.0 and 8.0 (the tests run on the newest, 9.0, by default), `make
test-memory` on bsonic's in-memory MongoDB, and `python scripts/mongodb.py serve --topology
replset` starts a deployment to try things on (`--auth --tls` one with users and TLS, as production
deployments have).

Bug reports are most useful with a failing test or a small script that reproduces the problem.

## Releasing

Releases are cut by the maintainer, from GitHub Actions; the
[release skill](.claude/skills/bsonic-release/SKILL.md) has the details.

Once, before the first release:

1. On PyPI, add a pending trusted publisher (GitHub): project `bsonic`, owner `kalaspuff`,
   repository `bsonic`, workflow `release.yml`, environment `pypi`.
2. On GitHub, create the environment `pypi` (optionally limited to tags `v*.*.*`, with yourself
   as a required reviewer) and the repository variable `PUBLISH_TO_PYPI=true`.
3. Let release PRs be opened: allow GitHub Actions to create pull requests (Settings → Actions →
   General), or add a `RELEASE_TOKEN` secret (contents and pull requests write), which also runs
   CI on them.

Each release:

1. With main green, run a dry run of the release workflow on it and wait for it to pass:
   `gh workflow run release.yml --ref main -f dry_run=true`.
2. Run "Prepare release" with the version (`gh workflow run prepare-release.yml -f
   version=minor`: `patch`, `minor`, `major` or an exact version; a version of `Cargo.toml` that
   has no tag yet, such as the first, 0.1.0, is released as it is). It opens the PR
   `chore(release): vX.Y.Z` with the version bump and the CHANGELOG section. It fails first if
   GitHub refuses the `RELEASE_TOKEN` secret or the token cannot push here: save a new one.
3. Polish the CHANGELOG section in that PR (it becomes the release notes), let CI pass (close and
   reopen the PR if it has no checks) and squash-merge it with its title unchanged.
4. Merging tags `vX.Y.Z` and runs `release.yml`: wheels for every platform and interpreter, the
   sdist, smoke tests, the GitHub release, and the upload to PyPI (approve the `pypi`
   deployment if it asks).
