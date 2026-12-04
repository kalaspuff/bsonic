---
name: bsonic-pull-requests
description: Commit, push and open pull requests for bsonic - conventional titles, descriptions that become the squash commit, stacked pull requests (splitting work, verifying every stage, updating the stack after squash merges without force-pushing), and fixing failing checks and review comments. Use when committing, pushing, opening, updating or merging pull requests, splitting a change into a stack, or handling a failing CI check.
---

# Pull requests and stacks

Every change reaches `main` as a squash-merged pull request. An agent that can push to GitHub
(`git push` works and `gh auth status` is logged in) does all of it itself, in the checkout it works
in: it branches, commits, pushes, opens the pull request with `gh` and follows its checks and
reviews. That takes no separate go-ahead to push the branch or open the pull request.

## 1. How a pull request lands

- **Squash merge**: the commit on main is `<PR title> (#N)`, with the PR description as its body
  and the `Co-authored-by` trailers of the branch's commits; the branch's own commit messages are
  dropped. Building that commit, GitHub wraps description lines longer than 72 characters (not
  code blocks).
- **Changelog.** git-cliff (`cliff.toml`) builds the release notes from the subjects on main: the
  type picks the group, the scope becomes a bold prefix, and `!` or `BREAKING CHANGE:` marks a
  breaking change. The PR title is the changelog line, so write it for users of bsonic. What a
  title cannot say goes into `CHANGELOG.md` under `[Unreleased]`, in the same PR.
- **Title check.** `.github/workflows/pr-title.yml` accepts `feat`, `fix`, `perf`, `refactor`,
  `docs`, `test`, `ci`, `build`, `chore` and `revert`, with an optional scope and `!`, in a plain shell step (no third-party
  action, no `pull_request_target`). Editing the
  title runs the check again.
- **CI** (`ci.yml`) runs on every pull request, also on one based on another branch: lint, types
  and docs consistency; Rust tests; Python 3.12-3.15 on Linux x86_64 and arm64; macOS and Windows
  on 3.12 and 3.15; packaging.
- **Merging is the maintainer's call.** Do not merge pull requests, push to main or start a
  release unless you are asked to.

## 2. One pull request

1. **Branch** from the current main: `git fetch origin && git switch -c <type>/<topic> origin/main`,
   or use the branch your harness created for the task.
2. **Commit** as you go, with a conventional subject and a body, wrapped at 72 columns, that says
   why. End it with the attribution trailers your harness gives you.
3. **Check** with `make check` before you open the pull request; CI runs the same on more
   Pythons and platforms.
4. **Push and open it**: `git push -u origin HEAD`, then `gh pr create --base main --title
   "<title>" --body-file <description>`. The title is the subject the squash commit will have.
5. **Describe it for main's history**, since the description becomes the squash commit's body:
   what changes and why, a `## Breaking change` section with the migration when there is one, and
   how it was verified. Write each paragraph and list item on one line. Leave out what does not
   belong in main's history: instructions for whoever merges, local paths, the order of a stack.
   When later commits change what the pull request does, rewrite the description
   (`gh pr edit <n> --body-file <file>`) and, if needed, the title.
6. **Follow it**: `gh pr checks <n> --watch` waits for CI. Fix a failed check (section 5) and
   answer reviews (section 4) with new commits.

## 3. Stacked pull requests

Split a change into a stack when its steps can be reviewed on their own: fixes the feature needs,
refactors, the feature, and a breaking change last.

- Each pull request passes CI on its own and has its own tests, docs and changelog lines.
- Pull request N is based on branch N-1, the first one on main. Branches are named
  `<topic>-stack/<n>-<name>`.
- They are merged strictly in order, each once its base is main. After each merge, the next
  branch is updated (section 4) before it is merged.
- The order of the stack goes in a comment on each pull request, not into the descriptions, which
  become commit messages.

## 4. After publishing: reviews, merges, a moving main

Published branches only move forward: never force-push them, and never amend or rebase their
commits. Every change is a new commit, merges included.

- **A review comment or a failed check** becomes a new commit on the branch that needs it. Then
  merge each branch into the next one, in order, and push them.
- **After a squash merge** of the bottom pull request, update the next branch with three merges,
  which give the tree a rebase onto main would give:

  ```bash
  git fetch origin
  squash=$(gh pr view <merged n> --json mergeCommit --jq .mergeCommit.oid)
  git switch <next branch> && git pull --ff-only
  git merge --no-edit "$squash^"              # main up to the squash commit
  git merge --no-edit -s ours "$squash"       # the squash commit, whose changes are here already
  git merge --no-edit origin/main             # what main got after it
  git diff origin/main...HEAD --stat          # only this pull request's change
  git push
  ```

- **When main moves** under an open stack, merge `origin/main` into the bottom branch, resolve the
  conflicts, and merge each branch into the next.

## 5. Fixing a failing check

1. **Find what failed**: `gh pr checks <n>`, then `gh run view <run id> --log-failed`.
2. **Reproduce it on the exact commit** with the failing job's command and Python. Give another
   Python an environment of its own, since `uv run -p 3.12` would replace `.venv`:
   `UV_PROJECT_ENVIRONMENT=~/.cache/bsonic-venvs/3.12 uv run -p 3.12 pytest ...`. For a platform
   you cannot run (Windows, macOS), work out what differs there (clock resolution, path
   separators, the event loop, file locking) and emulate it so that a test fails first.
3. **Fix it on the earliest branch that has the cause**, as a commit of its own.
4. **Verify that stage and every stage after it** again, push the fix and merge it forward.

## 6. Without push access

An agent that cannot push hands the work over as patches (`git format-patch origin/main`) with
each pull request's title and description next to them, and says how it verified them.
