---
name: board
description: Read-only work board. Generates one HTML page with every pitch, task and project of this repo (or of several repos that use the template), in columns from "Shaping" to "In production", with the contradictions between status, branches, merges and INDEX.md at the top. Invoke to see what is open, what needs your input, what is ready to promote or to code, and what is waiting to reach tst or main.
---

## What This Skill Does

Runs `.claude/skills/board/board.py`, which reads the work items and git, and writes one HTML page.
It changes nothing: no repo files, no branches, no `git fetch`. The page is written outside the repo
(`~/.cache/claude-board/board.html`) because it goes stale as soon as a branch moves.

```bash
python3 .claude/skills/board/board.py --open             # this repo
python3 .claude/skills/board/board.py ~/a ~/b --open     # several repos
python3 .claude/skills/board/board.py ~/code --open      # every repo using the template under a folder (3 levels)
python3 .claude/skills/board/board.py --open --watch     # rewrite every 30 s; the open page reloads itself
python3 .claude/skills/board/board.py --check            # the board as text; exit 1 on unreadable files or contradictions
```

## Where each fact comes from

| Fact | Source |
|---|---|
| Status, title, owner, created, origin | The front-matter of `docs/{Pitches,Tasks,Projects}/*.md` **as committed on `dev`** (`git show dev:…`; `origin/dev` if there is no local `dev`) — not the working tree |
| Scopes of a project | The Scope Summary table of `P-xxxx.md`; its Status column holds exactly `[ ]`, `[IN PROGRESS]` or `[DONE]` |
| Needs your input | Items under an "Open Questions" heading (comments and `*(…)*` placeholders do not count) |
| In development | A `task-T-xxxx-*` / `scope-P-xxxx-N-*` branch, local or remote-tracking, not merged into `dev` |
| On `dev` / `tst` / `main` | A merge commit whose subject names that branch, reachable from that branch. With none, for a `done` task or `[DONE]` scope only: the newest non-merge commit on `dev` whose subject names its ID (`feat(T-0014): …`, `docs(T-0024, T-0025): …`; `P-0006 scope 2` names a scope, and a scope with no commit of its own uses its project's), at the highest branch that contains it |
| Waiting to deploy | Commits on `dev` not on `tst`, and on `tst` not on `main` (`git rev-list --count`) |

Merges are found by their merge commit, so the Promotion Flow merges with `--no-ff`: a fast-forward
leaves no merge commit once the branch is deleted. For items merged that way (projects before 1.4.0),
the board falls back to the commits that name the item's ID, as in the table above: the card goes to
that column with a "found by commit, no merge" flag (and `--check` prints it next to the item), and it
is not a contradiction. Only when no commit names it either does the item show "no merge found".
A merge commit always wins over the commits.

## Columns

Shaping · Ready to promote · Needs your input · Ready for coding · In progress · On dev (waiting for
tst) · On tst (waiting for main) · In production. Items closed without code (promoted, archived,
superseded) are hidden behind a counter. With more than one repo, a filter picks the repo; cards are
keyed by repo + ID, because `T-0001` exists in every repo.

**Owner:** each card shows its `owner:`, or "no owner" when the front-matter has none (it is never
taken from git). With more than one owner on the page, an Owner filter narrows the cards, the closed
items and the contradictions about them; `--check` prints the owner next to each item.

**Contradictions**, listed first: done with no merge (nor commit) on `dev`; open with a branch or a merge;
in-progress with no branch; a merged branch that still exists; two branches with the same ID; an
`INDEX.md` entry that disagrees with its file, or names a file that does not exist.

**No readable status:** a file without front-matter, or with an unknown `type`/`status`, is listed with
its path and the reason — never guessed from the text.

## The front-matter it reads

The `pitch`, `task` and `spec` skills write it; the main session changes `status` on `dev`.

```yaml
---
id: T-0012
type: task
title: Short name of the work
status: in-progress
owner: Jane Doe
created: 2026-12-15
origin: I-0004
promoted_to:
---
```

| `type` | `status` |
|---|---|
| `pitch` | `draft`, `ready`, `promoted`, `archived` |
| `task` | `open`, `in-progress`, `done`, `promoted`, `superseded` |
| `project` | `open`, `in-progress`, `done`, `superseded` |

`owner` is optional: the creating skill fills it with `git config user.name`; change it on `dev` to
reassign. Only one-line `key: value` pairs (the standard library has no YAML parser). Notes such as test results
or deploy dates go in the body, never in `status`.

## Steps

1. **Start the page, kept current.** With the repos the user asked about (none = this repo), run
   `python3 .claude/skills/board/board.py <repos> --open --watch` **in the background** (the Bash tool's
   background mode), so the session stays free: the page is rewritten every 30 s and the open tab reloads
   itself. It stops when the session ends, or when the user asks you to stop it.
   - Already running? Check first with `ps -eo pid,args | grep "[b]oard.py.*--watch"` (it shows the repos
     each watcher covers). If one covers the same repos, do not start another — the open tab is already
     refreshing. If the user asks for other repos, or to stop, `kill <pid>` and start a new one if needed.
   - No browser (a cloud or SSH session): run it once, without `--open` or `--watch`, and give the user
     the path it prints.
2. **Summarize** from `python3 .claude/skills/board/board.py <repos> --check`, which prints the same board
   as text, with each item's owner: in a few lines, what needs the user's input, what is ready to promote or to code, what is
   waiting for `tst` or `main`, and every contradiction. (Its exit code 1 only means there are problems
   to list.)
3. Offer to fix a contradiction, never fix it from here: statuses and INDEX entries change on `dev`
   (the planning checkout), branches through the Promotion Flow.

For a file under "No readable status" in a project upgraded from before 1.4.0, `template-sync` offers to
add the front-matter (its step 11). Never add or change a status without the user's confirmation.

## Rules

- Read-only. The board never edits a document, a branch or an INDEX, and never runs `git fetch`.
- `--check` is not wired to the push: it is for the user and for `template-sync`, not a gate.
- Never commit the generated page.
