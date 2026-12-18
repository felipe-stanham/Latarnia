---
id: T-xxxx
type: task
title: Task Name
status: open
owner: Name Surname
created: YYYY-MM-DD
origin:
promoted_to:
---
<!-- Front-matter: the only place the status lives. One-line `key: value` pairs only.
     status: open → in-progress → done (or promoted / superseded); changed on `dev` by the main session.
     owner: who answers for the task (default: git config user.name); reassign on `dev`.
     origin: I-xxxx if the task came from a pitch, else empty. promoted_to: P-xxxx if it outgrew a task. -->

# T-xxxx: [Task Name]

**Branch:** `task-T-xxxx-short-description` | **Base:** `dev` *(`main` or `tst` for a hotfix)*

> **Definition of Ready** (see CLAUDE.md): every section below is filled in and Open Questions is
> empty before the `implementer` starts. Use glossary terms only. Delete these instruction lines once done.

## Goal

[1–2 lines: what changes for whom, and why]

## Touches

- [path/or/module] — [what changes there]
- **Pattern reference:** [existing file whose structure and style the change should follow]

## Tasks

- [ ] [Brief, action-oriented implementation task]
- [ ] ...

## Acceptance Criteria

> Format: `- **test_name:** [concrete input] → [concrete expected output]`
> The `tester` agent generates verification scripts from these directly — no vague verbs.

- **test_name_1:** [concrete input] → [concrete expected output]

## OUT of Scope / No-gos

- [Stated as constraints, e.g., "Do NOT change the public API of `billing/`"]

## Open Questions

<!-- Must be empty before implementation starts. Resolve each with the user, then delete it. -->
