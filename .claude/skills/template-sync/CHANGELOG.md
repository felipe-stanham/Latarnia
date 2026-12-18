# Template Changelog

Release notes per version, newest first: what a project gains from syncing, in a few lines each.
Breaking changes and manual steps are in `MIGRATIONS.md`.

The session-start update check reads this file from the template repo: the first `## X.Y.Z` heading is
the latest version, and every entry newer than the project's version is shown. Keep one `## X.Y.Z — date`
heading per release, matching line 1 of `CLAUDE.md`.

---

## 1.5.1 — 2026-12-18

- **Board finds items merged by fast-forward:** work merged before 1.4.0 (fast-forward, branch deleted)
  no longer piles up in "On dev" as a contradiction. When no merge commit names its branch, a `done` task
  or `[DONE]` scope is placed by the newest commit on `dev` whose subject names its ID (`feat(T-0014): …`,
  `docs(T-0024, T-0025): …`, `feat(P-0006 scope 2): …`; a scope with none uses its project's commits), in
  the highest of dev / tst / main that contains it. The card shows "found by commit, no merge", and
  `--check` prints it next to the item. Merge commits still win; nothing to do in your project.

## 1.5.0 — 2026-12-17

- **Owner on the board:** work items take an optional `owner:` in their front-matter. The `pitch`, `task`
  and `spec` skills fill it with `git config user.name` (or whoever you name), and a task or project keeps
  the owner of the pitch it came from. The board shows the owner on every card ("no owner" when there is
  none — never guessed from git), adds an Owner filter next to the repo filter, and `--check` lists the
  owner of each item. Existing items need nothing: add `owner:` on `dev` when you want it to show.

## 1.4.2 — 2026-12-17

- **`board` skill keeps the page current:** it now starts the board with `--open --watch` in the
  background, so the open tab refreshes every 30 s while the session lasts, and it does not start a
  second watcher for the same repos. `--check` also prints the board as text, which the skill uses to
  summarize what needs your input, what is ready and what is waiting for `tst` or `main`.

## 1.4.1 — 2026-12-17

- **Agents README:** the "When invoked" column now uses the Execution Loop's own step numbers from
  `CLAUDE.md` (implementer 2 and 5, code-reviewer 3, tester 4, doc-updater 6) instead of counting from 1.

## 1.4.0 — 2026-12-17

- **`board` skill (new):** one read-only page with every pitch, task and project — Shaping, Ready to
  promote, Needs your input, Ready for coding, In progress, On dev, On tst, In production — plus what
  is waiting to reach `tst` or `main`, and every contradiction between status, branches, merges and
  `INDEX.md`. Works across several repos (`board.py ~/code --open`); `--watch` keeps it current.
- **Status in front-matter:** each `I-`/`T-`/`P-xxxx.md` starts with `id`, `type`, `title`, `status`,
  `created`, `origin`, `promoted_to`. `template-sync` offers to add it to your existing items.
- **`git merge --no-ff`** in the Promotion Flow, so every merge stays traceable after its branch is deleted.

## 1.3.0 — 2026-11-23

- **Worktrees inside the repo**, in `.claude/worktrees/<branch>` (gitignored), instead of a sibling
  folder: no more permission prompts or denied commands when working on a task. One manual step: add
  `.claude/worktrees/` to `.gitignore` and move open worktrees (see `MIGRATIONS.md`).
- Worktrees and their branches are removed when the branch merges into `dev`.
- The secrets gate denies commits while `.claude/worktrees/` exists and is not gitignored.

## 1.2.1 — 2026-11-23

- **Template version at session start.** The startup confirmation line now ends with the template version
  this project uses (`· ClaudeCodeTemplate v1.2.1`), passed in by the session-start hook. It shows even with
  the update check turned off.

## 1.2.0 — 2026-11-23

- **Update check at session start.** A new `session-start` hook compares this project's template version
  with the latest on GitHub and, when it is behind, brings these release notes into the session so Claude
  offers to run `template-sync`. Never syncs by itself; silent when offline; fetches at most once a day.
  Opt out with `CLAUDE_TEMPLATE_UPDATE_CHECK=0`.
- **`template-sync`** shows these release notes alongside the `MIGRATIONS.md` entries at the end of a sync.
- Hook runner: session-start hooks can add text to the session's context (their stdout).

## 1.1.0 — 2026-11-20

- **System map** (new `system-map` skill): an HTML page, Markdown and SVGs generated from the code, with a
  `--check` that runs as an Architecture Invariant before every push and in CI.
- **`docs-audit`** agent (new): compares the hand-written docs with the code before `dev → tst`.
- **`doc-updater`** searches the docs for every symbol a change touches, regenerates the map, and reports
  glossary entries the change made false.
- Docs gate `01` ignores the generated map; `Docs-Checked: no-changes — <why>` carries a reason.
  Arch gate `05` blocks a non-executable `arch-check.sh` instead of skipping it.

## 1.0.0 — 2026-10-19

- **Hard gates that block**: docs before push, protected branches ask, no secrets in git, no code outside a
  task/scope branch, architecture check before push.
- **Execution Loop** with model routing: `implementer` → `code-reviewer` → `tester` → `doc-updater` →
  one commit. New `task` and `arch-check` skills.
- **Checkout model**: the primary checkout stays on `dev` for planning; code is written in worktrees.
- **`template-sync`** tracks template-owned files in a manifest and stops deleting project files.
  Upgrading from 0.x needs care: see `MIGRATIONS.md`.
