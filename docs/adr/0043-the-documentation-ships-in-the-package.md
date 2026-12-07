# 0043: The documentation ships in the package (`bsonic guide <page>`)

Status: Accepted (the agent-usability trial, issues #210 and #211)

## Context

The wheel held one document, `python/bsonic/AGENT_GUIDE.md`. The recipes of real applications
(web applications, patterns, constraints and concurrency, deployment, moving from another ODM), the
skill for applications and `llms.txt` stayed in the repository, and the guide linked to GitHub for
them. Two agents that built an application from an installed wheel, offline, both named that first:
they designed FastAPI wiring, soft deletes and optimistic locking from fragments because the pages
that held the recipes were out of reach.

## Decision

* **The guides (`docs/guides`), the reference (`docs/reference`), the skill, `llms.txt` and the map
  of the docs (`docs/index.md`) ship in every wheel and in the sdist**, about 650 KB of Markdown
  (roughly 160 KB compressed). The repository keeps them where they are, the one source: no second
  committed copy.
* **They are copied at build time.** `scripts/stage_docs.py` writes `python/bsonic/_docs/<page>.md`
  (ignored by git) and runs before `maturin build` and `maturin sdist` (the workflows and the
  Makefile); `include` in `pyproject.toml` names them, since maturin leaves ignored files out and
  places a file outside the package at its repository path. `scripts/check_dist.py` refuses a
  wheel or an sdist that lacks a page or holds one that is not what the script renders now.
  An editable install stages nothing: in a checkout `bsonic guide` renders the sources, so a change to
  a guide shows at once.
* **Links are rewritten as the pages are copied** (`python/bsonic/_docs.py`, stdlib only): a link
  between shipped pages becomes ``text (`bsonic guide page#section`)``, a link to a file that does not
  ship (an ADR, an example, the architecture) an absolute GitHub URL. `scripts/check_consistency.py`
  fails when a link in a source leads to a missing file or heading, so nothing ships dead.
* **`bsonic guide --list` lists the pages with a line each; `bsonic guide <page>` prints one and
  `bsonic guide <page>#<section>` one section** (the anchor GitHub gives the heading, which the links
  of the pages use). A bare `bsonic guide` still prints the usage guide, as 0.2.0 did (copies of the
  skill tell agents to run it), with a short note at its top that names the other pages; the usage
  guide is also the page `usage`.

## Consequences

* The wheel grows by the pages' compressed size (numbers in the pull request of the change).
* A new guide needs its row in `docs/index.md` (checked as before): `bsonic guide --list` is built from that table.
* A build that skips `stage_docs.py` fails `check_dist.py` in CI and in the release.
