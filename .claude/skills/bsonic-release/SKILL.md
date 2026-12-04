---
name: bsonic-release
description: Prepare and publish a bsonic release - version bump, changelog from conventional commits, release PR, tag, wheels for every platform, GitHub release and PyPI through trusted publishing, and dry runs of the release workflow. Use when asked to release, bump the version, try the release pipeline without publishing, or fix the release pipeline.
---

# Releasing bsonic

The pipeline: "Prepare release" (`prepare-release.yml`) opens a release PR; squash-merging it
makes `tag-release.yml` tag `vX.Y.Z` and dispatch `release.yml`, which builds every wheel and the
sdist, checks and smoke-tests them, creates the GitHub release and publishes to PyPI. Agents
prepare and check; tagging, merging release PRs and publishing stay with the maintainer unless
they ask.

## RELEASING

### Once, before the first release

1. **PyPI**: on <https://pypi.org/manage/account/publishing/>, add a *pending* trusted publisher
   (GitHub) with project name `bsonic`, owner `kalaspuff`, repository `bsonic`, workflow
   `release.yml` and environment `pypi`. The first upload creates the project. No API token is
   ever stored.
2. **GitHub environment**: Settings → Environments → New environment `pypi` (or
   `gh api -X PUT repos/kalaspuff/bsonic/environments/pypi`). Optionally limit it to tags
   `v*.*.*` (deployment branches and tags) and add yourself as a required reviewer, so that each
   upload waits for your approval.
3. **Repository variable**: Settings → Secrets and variables → Actions → Variables
   `PUBLISH_TO_PYPI` = `true` (`gh variable set PUBLISH_TO_PYPI --body true --repo
   kalaspuff/bsonic`). Without it a release stops after the GitHub release.
4. **Release PRs**: either allow the workflow token to open them (Settings → Actions → General →
   Workflow permissions → "Allow GitHub Actions to create and approve pull requests"), or add a
   repository secret `RELEASE_TOKEN` (a fine-grained token with contents and pull requests
   write on this repository, or a GitHub App's), which also gives the release PR its CI checks:
   PRs opened with the workflow token run no workflows.

### Each release

1. **Main is green** (`gh run list --workflow ci.yml --branch main --limit 1`), and a dry run of
   the release workflow on it passes: `gh workflow run release.yml --ref main -f dry_run=true`,
   then `gh run watch`. It builds, checks and smoke-tests every wheel and the sdist as a release
   does, and its summary lists the distributions and previews the release notes.
2. **Prepare**: Actions → "Prepare release" → version, or
   `gh workflow run prepare-release.yml -f version=0.2.0` (or `patch`/`minor`/`major`; while 0.x,
   `major` bumps the minor). A version of `Cargo.toml` that has no tag `vX.Y.Z` yet is released
   as it is, whatever the bump: the first release is 0.1.0 with the default, `minor`, and a
   version that has a tag already is refused. It runs `scripts/release.py` (bumps
   `[workspace.package].version` and the `bsonic-core` dependency, `cargo update --workspace`,
   generates the CHANGELOG section with git-cliff from the conventional commits since the last
   tag; a `## [X.Y.Z] - Unreleased`
   section, such as 0.1.0's, is dated instead) and opens the PR `chore(release): vX.Y.Z` from
   `release/vX.Y.Z`. Locally: `uv run --no-project scripts/release.py 0.2.0`. Its first step
   checks the `RELEASE_TOKEN` secret, if there is one, and fails when GitHub refuses it (expired,
   revoked or saved wrong) or it cannot push to this repository: save a new token, or delete the
   secret to use the workflow token. (Without that check, git fails the push with "could not read
   Username for 'https://github.com'".)
3. **Polish** the CHANGELOG section in the PR (it becomes the GitHub release notes through
   `scripts/release_notes.py`) with commits on its branch. Without `RELEASE_TOKEN`, close and
   reopen the PR to run CI. Squash-merge it keeping the title `chore(release): vX.Y.Z`: the tag
   workflow recognizes the release by the start of the commit message.
4. **Automatic**: `tag-release.yml` tags `vX.Y.Z` and dispatches `release.yml`: the version check,
   wheels (Linux x86_64/aarch64 glibc and musl through zig, macOS arm64/x86_64, Windows x64, and
   Windows arm64 best effort) for CPython 3.12-3.15 and 3.14t/3.15t, the sdist, the smoke test of
   each wheel on its platform and interpreter, `scripts/check_dist.py` and `twine check`, then
   the GitHub release with build attestations, then PyPI (approve the `pypi` deployment if it
   has reviewers).
5. **Check** the release: `uv run --no-project --with bsonic==X.Y.Z python -m bsonic version` in a
   fresh directory, and the GitHub release's notes and files.

## Dry runs, retries and local checks

- **Dry run** of any branch or tag: `gh workflow run release.yml --ref <branch> -f dry_run=true`
  (`-f tag=vX.Y.Z` builds that tag instead). Only a tag without `dry_run` is released: a dry run
  tags, releases and publishes nothing, whatever `PUBLISH_TO_PYPI` says, and its wheels are the
  run's artifacts. Pull requests that change `release.yml`, `scripts/check_dist.py` or
  `scripts/smoke_test.py`, and their merges into main, run one by themselves (agents' tokens
  cannot dispatch workflows); dispatch one after changing the build or the package's metadata.
- **Retry** a failed release: Actions → Release → Run workflow → the existing tag, or
  `gh workflow run release.yml --ref vX.Y.Z -f tag=vX.Y.Z`.
- **Locally**: `make wheels sdist check-dist` builds the Linux wheels and the sdist into
  `target/wheels` and checks them as the release does (`scripts/check_dist.py`); smoke-test
  foreign wheels with uv-managed interpreters (`uv venv -p cpython-3.12-linux-x86_64-musl ...`,
  `python -I scripts/smoke_test.py 3.12`: the argument is the interpreter the wheel is for).
