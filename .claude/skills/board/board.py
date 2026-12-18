#!/usr/bin/env python3
"""Read-only board of the pitches, tasks and projects of one or more repos that use ClaudeCodeTemplate.

    python3 .claude/skills/board/board.py --open             # this repo
    python3 .claude/skills/board/board.py ~/a ~/b --open     # several repos
    python3 .claude/skills/board/board.py ~/code --open      # every template repo under a folder
    python3 .claude/skills/board/board.py --watch            # rewrite every 30 s; the open page reloads itself
    python3 .claude/skills/board/board.py --check            # the board as text; exit 1 on any problem

Where each fact comes from:
  status, title, owner,  the front-matter of docs/{Pitches,Tasks,Projects}/*.md as committed on `dev`
  dates                  (git show dev:…), not the working tree: status is updated on dev. An item
                         without `owner:` shows "no owner" — never filled in from git
  scopes                 the Scope Summary table of P-xxxx.md (Status: [ ], [IN PROGRESS] or [DONE])
  needs your input       items under an "Open Questions" heading
  in development         a task-T-xxxx-* / scope-P-xxxx-N-* branch (local or remote-tracking)
  on dev / tst / main    a merge commit whose subject names that branch, reachable from the branch;
                         for a done item with none (fast-forward merges before 1.4.0), the newest
                         non-merge commit on dev whose subject names its ID ("found by commit")

Rules: it never guesses (a file without readable front-matter goes to "No readable status" with the
reason), never fetches (it shows the refs on this machine and when they were last fetched), never
changes a repo (read-only git commands only) and escapes every text it copies into the page.
The page is written outside the repos, to ~/.cache/claude-board/board.html, because it goes stale
as soon as a branch moves. Standard library only. Managed by template-sync — do not edit.
"""
from __future__ import annotations

import argparse
import html
import os
import re
import subprocess
import sys
import time
import webbrowser
from datetime import datetime
from pathlib import Path

STATUSES = {
    "pitch": ("draft", "ready", "promoted", "archived"),
    "task": ("open", "in-progress", "done", "promoted", "superseded"),
    "project": ("open", "in-progress", "done", "superseded"),
}
FOLDERS = {"pitches": ("I", "pitch"), "tasks": ("T", "task"), "projects": ("P", "project")}
CLOSED = {"promoted", "archived", "superseded"}  # closed without code: hidden behind a counter
SCOPE_STATES = {"[ ]": "open", "[IN PROGRESS]": "in-progress", "[DONE]": "done"}

COLUMNS = [  # key, title, what it means
    ("shaping", "Shaping", "Pitch still being shaped."),
    ("promote", "Ready to promote", "Pitch ready: run the task or spec skill."),
    ("input", "Needs your input", "Open Questions to answer before coding."),
    ("ready", "Ready for coding", "Meets the Definition of Ready; no branch yet."),
    ("progress", "In progress", "A branch exists and is not merged into dev."),
    ("dev", "On dev", "Merged into dev; waiting for tst."),
    ("tst", "On tst", "On tst; waiting for main (prd)."),
    ("prod", "In production", "Merged into main."),
]
STAGE_COL = {1: "dev", 2: "tst", 3: "prod"}
PROD_SHOWN = 12  # newest items shown in "In production"; the rest behind a counter

BRANCH_RE = re.compile(r"(?<![\w-])(?:task-(T-\d{4})|scope-(P-\d{4})-(\d+))(?=[-'\"\s/]|$)")
ID_RE = re.compile(r"(?<![\w-])([TP]-\d{4})(?![\w-])", re.I)  # an ID named in a commit subject
SCOPE_RE = re.compile(r"(?<![\w-])scope[ \t]+(\d+)(?!\w)", re.I)
BY_COMMIT = "found by commit, no merge"


# ---------------------------------------------------------------------------- git (read-only)


def git(repo: Path, *args: str) -> str | None:
    try:
        r = subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True,
                           encoding="utf-8", errors="replace")
    except OSError:
        return None
    return r.stdout if r.returncode == 0 else None


def read_blobs(repo: Path, specs: list[str]) -> dict[str, str]:
    """`git cat-file --batch` for many `ref:path` at once. Missing ones are left out."""
    if not specs:
        return {}
    r = subprocess.run(["git", "-C", str(repo), "cat-file", "--batch"],
                       input=("\n".join(specs) + "\n").encode("utf-8"), capture_output=True)
    out, data, i = {}, r.stdout, 0
    for spec in specs:
        nl = data.find(b"\n", i)
        if nl < 0:
            break
        header = data[i:nl].split()
        i = nl + 1
        if len(header) == 3 and header[1] == b"blob":
            size = int(header[2])
            out[spec] = data[i:i + size].decode("utf-8", errors="replace")
            i += size + 1
    return out


def first_ref(repo: Path, *names: str) -> str | None:
    for n in names:
        if git(repo, "rev-parse", "--verify", "--quiet", n + "^{commit}"):
            return n
    return None


# ---------------------------------------------------------------------------- parsing documents


def front_matter(text: str):
    """(dict, None) or (None, reason). Only `key: value` lines: the standard library has no YAML."""
    lines = text.splitlines()
    if not lines or lines[0].strip() != "---":
        return None, "no front-matter (the file does not start with ---)"
    fm = {}
    for n, ln in enumerate(lines[1:], 2):
        if ln.strip() == "---":
            return fm, None
        if not ln.strip() or ln.lstrip().startswith("#"):
            continue
        m = re.match(r"^([A-Za-z_][\w-]*):[ \t]*(.*?)\s*$", ln)
        if not m:
            return None, f"front-matter line {n} is not `key: value`"
        fm[m.group(1).lower()] = m.group(2).strip("\"'")
    return None, "front-matter is not closed with ---"


def open_questions(text: str) -> int:
    """Items under every "Open Questions" heading. Comments and *(placeholder)* lines do not count."""
    text = re.sub(r"<!--.*?-->", "", text, flags=re.S)
    count, inside = 0, False
    for ln in text.splitlines():
        h = re.match(r"^#{1,6}\s+(.*)", ln)
        if h:
            inside = h.group(1).strip().lower().startswith("open questions")
            continue
        m = re.match(r"^\s*(?:[-*+]|\d+[.)])\s+(.*)", ln) if inside else None
        if m and m.group(1).strip().strip("*_()").strip().lower() not in ("", "none", "none.", "n/a", "-"):
            count += 1
    return count


def scope_summary(text: str):
    """[(n, name, state)] from the Scope Summary table, or (None, reason)."""
    sec = re.search(r"^##\s+Scope Summary\s*$(.*?)(?=^##\s|\Z)", text, re.M | re.S)
    if not sec:
        return [], None
    rows = [ln.strip() for ln in sec.group(1).splitlines() if ln.strip().startswith("|")]
    if len(rows) < 2:
        return [], None
    head = [c.strip().lower() for c in rows[0].strip("|").split("|")]
    try:
        i_n, i_name, i_st = head.index("#"), head.index("scope"), head.index("status")
    except ValueError:
        return None, "the Scope Summary table needs the columns #, Scope and Status"
    scopes = []
    for row in rows[1:]:
        cells = [c.strip() for c in row.strip("|").split("|")]
        if len(cells) <= max(i_n, i_name, i_st) or set("".join(cells)) <= set("-: "):
            continue
        state = SCOPE_STATES.get(cells[i_st].strip("`").strip())
        if not cells[i_n].isdigit():
            return None, f"Scope Summary row {cells[i_n]!r}: the # column is not a number"
        if state is None:
            return None, (f"scope {cells[i_n]} has status {cells[i_st]!r}; the Scope Summary accepts "
                          f"exactly [ ], [IN PROGRESS] or [DONE]")
        scopes.append((int(cells[i_n]), cells[i_name], state))
    return scopes, None


INDEX_TOKENS = [(r"\[PROMOTED", "promoted"), (r"\[ARCHIVED", "archived"), (r"SUPERSEDED", "superseded"),
                (r"\[DONE\]", "done"), (r"\[IN PROGRESS\]", "in-progress"), (r"\[ \]", "open")]
INDEX_SECTIONS = {"open": "active", "active": "active", "done": "done", "completed": "done",
                  "promoted": "promoted", "archived": "archived"}


def index_entries(text: str) -> dict[str, str]:
    """ID → status an INDEX.md gives it (from a token on its line, else from its section)."""
    out, section = {}, None
    for ln in text.splitlines():
        h = re.match(r"^#{2,3}\s+(.*)", ln)
        if h:
            section = INDEX_SECTIONS.get(h.group(1).strip().lower().split()[0] if h.group(1).strip() else "")
            continue
        for m in re.finditer(r"\[([ITP]-\d{4})\]\(", ln):
            st = next((s for pat, s in INDEX_TOKENS if re.search(pat, ln)), None) or section
            if st:
                out.setdefault(m.group(1), st)
    return out


def same_status(index: str, status: str) -> bool:
    if index == "active":  # only a section such as "Open" or "Active": says "not closed", nothing finer
        return status in ("open", "in-progress", "draft", "ready")
    return index == status


# ---------------------------------------------------------------------------- one repo


class Repo:
    def __init__(self, path: Path):
        self.path = path
        common = git(path, "rev-parse", "--path-format=absolute", "--git-common-dir")
        self.gitdir = Path(common.strip()) if common else path / ".git"
        self.root = self.gitdir.parent if self.gitdir.name == ".git" else path
        self.name = self.root.name
        self.items: list[dict] = []
        self.unreadable: list[tuple[str, str]] = []
        self.problems: list[tuple[str, str]] = []  # (id or "", message)
        self.notes: list[str] = []
        self.dev = first_ref(path, "refs/heads/dev", "refs/remotes/origin/dev")
        self.tst = first_ref(path, "refs/heads/tst", "refs/remotes/origin/tst")
        self.main = first_ref(path, "refs/heads/main", "refs/heads/master",
                              "refs/remotes/origin/main", "refs/remotes/origin/master")
        fh = self.gitdir / "FETCH_HEAD"
        self.fetched = datetime.fromtimestamp(fh.stat().st_mtime).strftime("%Y-%m-%d %H:%M") if fh.is_file() else None
        self.pending = {}

    def short(self, ref):
        return ref.replace("refs/heads/", "").replace("refs/remotes/", "") if ref else None

    # -- git facts
    def merges(self):
        """key → highest stage (1 dev, 2 tst, 3 main) of the merge commits naming its branch."""
        stage = {}
        for level, ref in ((1, self.dev), (2, self.tst), (3, self.main)):
            if not ref:
                continue
            log = git(self.path, "log", "--merges", "--format=%s", ref) or ""
            for subject in log.splitlines():
                for m in BRANCH_RE.finditer(subject):
                    key = m.group(1) or f"{m.group(2)}-{m.group(3)}"
                    stage[key] = max(stage.get(key, 0), level)
        return stage

    def commits(self):
        """key → stage (1 dev, 2 tst, 3 main) of the newest non-merge commit on dev whose subject names it.

        The fallback for items merged by fast-forward (before 1.4.0) whose branch is gone. A subject may
        name several IDs (`docs(T-0024, T-0025): …`); `scope N` next to a single project ID also names that
        scope (key P-xxxx-N). A project's own key collects every commit that names it, scope or not.
        One `git log` per ref, like merges()."""
        newest: dict[str, str] = {}
        reach: dict[int, set[str]] = {}
        for level, ref in ((1, self.dev), (2, self.tst), (3, self.main)):
            if not ref:
                continue
            seen = reach.setdefault(level, set())
            for line in (git(self.path, "log", "--no-merges", "--format=%H %s", ref) or "").splitlines():
                sha, _, subject = line.partition(" ")
                keys = {m.group(1).upper() for m in ID_RE.finditer(subject)}
                if not keys:
                    continue
                seen.add(sha)
                if level == 1:
                    projects = [k for k in keys if k[0] == "P"]
                    sc = SCOPE_RE.search(subject) if len(projects) == 1 else None
                    if sc:
                        keys.add(f"{projects[0]}-{int(sc.group(1))}")
                    for k in keys:
                        newest.setdefault(k, sha)  # git log lists the newest first
        return {k: max(lv for lv, shas in reach.items() if sha in shas) for k, sha in newest.items()}

    def branches(self):
        """key → {branch name: merged into dev by ancestry}."""
        fmt = "--format=%(refname)"
        refs = (git(self.path, "for-each-ref", fmt, "refs/heads", "refs/remotes") or "").split()
        merged = set((git(self.path, "for-each-ref", fmt, f"--merged={self.dev}", "refs/heads", "refs/remotes")
                      or "").split()) if self.dev else set()
        out: dict[str, dict[str, bool]] = {}
        for ref in refs:
            name = re.sub(r"^refs/(heads|remotes/[^/]+)/", "", ref)
            m = BRANCH_RE.match(name)
            if not m or name.endswith("/HEAD"):
                continue
            key = m.group(1) or f"{m.group(2)}-{m.group(3)}"
            out.setdefault(key, {})
            out[key][name] = out[key].get(name, True) and ref in merged
        return out

    # -- read everything
    def load(self):
        if not self.dev:
            self.notes.append("No dev branch (local or origin/dev): nothing to read. Work items live on dev.")
            return
        listing = git(self.path, "ls-tree", "-r", "--name-only", self.dev, "--", "docs") or ""
        docs, indexes = [], {}
        for p in listing.splitlines():
            m = re.match(r"^docs/([^/]+)/([ITP]-\d{4})\.md$", p)
            if m and m.group(1).lower() in FOLDERS and m.group(2)[0] == FOLDERS[m.group(1).lower()][0]:
                docs.append((p, m.group(2), FOLDERS[m.group(1).lower()][1]))
            m = re.match(r"^docs/([^/]+)/INDEX\.md$", p)
            if m and m.group(1).lower() in FOLDERS:
                indexes[FOLDERS[m.group(1).lower()][1]] = p
        blobs = read_blobs(self.path, [f"{self.dev}:{p}" for p, _, _ in docs] +
                           [f"{self.dev}:{p}" for p in indexes.values()])
        merges, branches, commits = self.merges(), self.branches(), self.commits()

        for path, fid, ftype in sorted(docs, key=lambda d: d[1]):
            text = blobs.get(f"{self.dev}:{path}", "")
            fm, why = front_matter(text)
            if fm is not None:
                why = self.validate(fm, fid, ftype)
            scopes = []
            if fm is not None and not why and ftype == "project":
                scopes, why = scope_summary(text)
            if why:
                self.unreadable.append((path, why))
                continue
            item = {"repo": self.name, "id": fid, "type": ftype, "path": path, "status": fm["status"],
                    "title": fm.get("title") or "(no title)", "owner": fm.get("owner", ""),
                    "created": fm.get("created", ""),
                    "origin": fm.get("origin", ""), "promoted_to": fm.get("promoted_to", ""),
                    "oq": open_questions(text) if ftype != "pitch" else 0, "flags": [], "hints": [],
                    "file": str(self.root / path)}
            if ftype == "project":
                item["scopes"] = [{"n": n, "name": name, "state": st, "key": f"{fid}-{n}"} for n, name, st in scopes]
            self.place(item, merges, branches, commits)
            self.items.append(item)

        for ftype, path in sorted(indexes.items()):
            self.check_index(ftype, path, blobs.get(f"{self.dev}:{path}", ""))
        for key, names in sorted(branches.items()):
            if len(names) > 1:
                self.problem(key, "two branches with the same ID: " + ", ".join(sorted(names)))

        # Commits waiting for the next promotion.
        if self.tst:
            self.pending["tst"] = int((git(self.path, "rev-list", "--count", "--no-merges",
                                           f"{self.tst}..{self.dev}") or "0").strip() or 0)
        else:
            self.notes.append("No tst branch: the On tst column stays empty.")
        if self.tst and self.main:
            self.pending["main"] = int((git(self.path, "rev-list", "--count", "--no-merges",
                                            f"{self.main}..{self.tst}") or "0").strip() or 0)
        if not self.main:
            self.notes.append("No main (or master) branch: the In production column stays empty.")

    def validate(self, fm, fid, ftype):
        for k in ("id", "type", "status"):
            if not fm.get(k):
                return f"front-matter has no `{k}`"
        if fm["id"] != fid:
            return f"front-matter id {fm['id']!r} does not match the file name {fid}"
        if fm["type"] != ftype:
            return f"front-matter type {fm['type']!r}; a file in this folder is a {ftype}"
        if fm["status"] not in STATUSES[ftype]:
            return f"status {fm['status']!r} is not one of: {', '.join(STATUSES[ftype])}"
        return None

    def problem(self, fid, msg):
        self.problems.append((fid, msg))

    # -- where each card goes, and what contradicts
    def place(self, it, merges, branches, commits):
        fid, st = it["id"], it["status"]
        if st in CLOSED:
            it["col"] = "closed"
            return
        if it["type"] == "pitch":
            it["col"] = "shaping" if st == "draft" else "promote"
            return

        keys = [s["key"] for s in it.get("scopes", [])] if it["type"] == "project" else [fid]
        open_br = {k: [b for b, merged in branches.get(k, {}).items() if not (merged and merges.get(k))]
                   for k in keys}
        stale_br = {k: [b for b, merged in branches.get(k, {}).items() if merged and merges.get(k)]
                    for k in keys}
        for k in keys:
            for b in stale_br[k]:
                self.problem(fid, f"branch {b} is merged into dev and still exists")

        if it["type"] == "task":
            stage = merges.get(fid, 0)
            if st == "done" and not stage and commits.get(fid):
                stage = commits[fid]  # merged by fast-forward: placed by the commits that name it
                it["hints"].append(BY_COMMIT)
            if st == "done" and not stage:
                self.problem(fid, "status is done and no merge commit on dev names its branch")
                it["flags"].append("no merge found")
            if st == "open" and (stage or open_br[fid]):
                self.problem(fid, "status is open and it already has a " + ("merge" if stage else "branch"))
            if st == "in-progress" and not open_br[fid] and not stage:
                self.problem(fid, "status is in-progress and there is no branch")
            if open_br[fid]:
                it["col"] = "progress"
            elif stage:
                it["col"] = STAGE_COL[stage]
            elif st == "done":
                it["col"] = "dev"
            elif st == "in-progress":
                it["col"] = "progress"
            else:
                it["col"] = "input" if it["oq"] else "ready"
            return

        # project: per scope, then the project as a whole
        for s in it["scopes"]:
            k = s["key"]
            s["stage"] = merges.get(k, 0)
            s["branch"] = bool(open_br[k])
            s["by_commit"] = False
            if s["state"] == "done" and not s["stage"] and (commits.get(k) or commits.get(fid)):
                s["stage"] = commits.get(k) or commits[fid]  # the scope's commits, else the project's
                s["by_commit"] = True
            if s["state"] == "done" and not s["stage"]:
                self.problem(fid, f"scope {s['n']} is [DONE] and no merge commit on dev names its branch")
            if s["state"] == "open" and (s["stage"] or s["branch"]):
                self.problem(fid, f"scope {s['n']} is [ ] and already has a " + ("merge" if s["stage"] else "branch"))
            if s["state"] == "in-progress" and not s["branch"] and not s["stage"]:
                self.problem(fid, f"scope {s['n']} is [IN PROGRESS] and there is no branch")
        if any(s["by_commit"] for s in it["scopes"]):
            it["hints"].append(BY_COMMIT)
        any_activity = any(s["stage"] or s["branch"] for s in it["scopes"])
        if st == "open" and any_activity:
            self.problem(fid, "status is open and its scopes already have branches or merges")
        if st == "in-progress" and not any_activity:
            self.problem(fid, "status is in-progress and none of its scopes has a branch or a merge")
        if st == "done":
            stages = [s["stage"] for s in it["scopes"]]
            if not stages or 0 in stages:
                if not stages:
                    self.problem(fid, "status is done and the Scope Summary has no scopes")
                it["flags"].append("no merge found")
                it["col"] = "dev"
            else:
                it["col"] = STAGE_COL[min(stages)]
        elif st == "in-progress" or any_activity:
            it["col"] = "progress"
        else:
            it["col"] = "input" if it["oq"] else "ready"

    def check_index(self, ftype, path, text):
        files = {i["id"]: i["status"] for i in self.items if i["type"] == ftype}
        unreadable = {re.search(r"([ITP]-\d{4})\.md$", p).group(1) for p, _ in self.unreadable}
        for fid, st in sorted(index_entries(text).items()):
            if fid in unreadable:
                continue
            if fid not in files:
                self.problem(fid, f"{path} lists {fid}, and there is no {fid}.md on dev")
            elif not same_status(st, files[fid]):
                self.problem(fid, f"{path} says {st}, the file says {files[fid]}")


# ---------------------------------------------------------------------------- finding repos


def is_template_repo(d: Path) -> bool:
    try:
        with open(d / "CLAUDE.md", encoding="utf-8", errors="replace") as f:
            return any("TEMPLATE VERSION" in next(f, "") for _ in range(5))
    except OSError:
        return False


def find_repos(paths: list[str]) -> tuple[list[Path], list[str]]:
    found, notes = [], []
    for raw in paths or ["."]:
        p = Path(raw).expanduser().resolve()
        top = git(p, "rev-parse", "--show-toplevel") if p.is_dir() else None
        if top:
            found.append(Path(top.strip()))
            continue
        if not p.is_dir():
            notes.append(f"{raw}: not a folder")
            continue
        hits = []
        for d, subdirs, _files in os.walk(p):
            depth = len(Path(d).relative_to(p).parts)
            if (Path(d) / ".git").exists():
                if is_template_repo(Path(d)):
                    hits.append(Path(d))
                subdirs[:] = []
                continue
            subdirs[:] = sorted(s for s in subdirs if not s.startswith(".") and s != "node_modules") if depth < 3 else []
        if not hits:
            notes.append(f"{raw}: no repo using the template found (searched 3 levels down)")
        found += hits
    seen, repos = set(), []
    for r in found:
        common = git(r, "rev-parse", "--path-format=absolute", "--git-common-dir")
        key = common.strip() if common else str(r)
        if key not in seen:
            seen.add(key)
            repos.append(r)
    return repos, notes


# ---------------------------------------------------------------------------- page

CSS = """
:root{--bg:#F6F7F9;--raised:#FFFFFF;--sunk:#ECEFF3;--ink:#16202A;--ink-2:#46525E;--ink-3:#5F6B77;--rule:#D3D9DF;
--accent:#2456C7;--warn:#8A5A00;--warn-soft:#FBEFD5;--bad:#B3261E;--bad-soft:#FBE4E2;--ok:#1D6B42;--ok-soft:#DEF0E5;
--sans:ui-sans-serif,system-ui,-apple-system,"Segoe UI",Helvetica,Arial,sans-serif;--mono:ui-monospace,SFMono-Regular,Menlo,Consolas,monospace;color-scheme:light}
@media (prefers-color-scheme:dark){:root:not([data-theme="light"]){--bg:#10161C;--raised:#18212A;--sunk:#141C24;--ink:#E7ECF0;--ink-2:#B9C3CC;--ink-3:#97A3AE;--rule:#2B3742;
--accent:#86A9FF;--warn:#E8B758;--warn-soft:#3A2C10;--bad:#F28B82;--bad-soft:#3F1D1B;--ok:#6FD29B;--ok-soft:#173826;color-scheme:dark}}
:root[data-theme="dark"]{--bg:#10161C;--raised:#18212A;--sunk:#141C24;--ink:#E7ECF0;--ink-2:#B9C3CC;--ink-3:#97A3AE;--rule:#2B3742;
--accent:#86A9FF;--warn:#E8B758;--warn-soft:#3A2C10;--bad:#F28B82;--bad-soft:#3F1D1B;--ok:#6FD29B;--ok-soft:#173826;color-scheme:dark}
*{box-sizing:border-box}
body{margin:0;background:var(--bg);color:var(--ink);font:14px/1.45 var(--sans)}
header,section{padding:0 max(16px,env(safe-area-inset-left,0px))}
header{padding-top:20px;padding-bottom:14px;border-bottom:1px solid var(--rule);background:var(--sunk)}
h1{font-size:22px;margin:0 0 4px}h2{font-size:16px;margin:22px 0 8px}
.meta{color:var(--ink-3);font-size:12.5px}
code{font-family:var(--mono);font-size:.9em}
a{color:inherit}
.repos{display:flex;flex-wrap:wrap;gap:8px;margin-top:12px}
.repo{background:var(--raised);border:1px solid var(--rule);border-radius:6px;padding:6px 10px;font-size:12.5px;color:var(--ink-2)}
.repo b{color:var(--ink)}
.pend{color:var(--warn);font-weight:600}
.alert{background:var(--bad-soft);border:1px solid var(--bad);border-radius:6px;padding:10px 14px;margin-top:14px}
.alert h2{margin:0 0 6px;color:var(--bad);font-size:15px}
.alert ul,.notes ul{margin:0;padding-left:18px}
.notes{background:var(--warn-soft);border:1px solid var(--warn);border-radius:6px;padding:10px 14px;margin-top:14px}
.board{display:grid;grid-auto-flow:column;grid-auto-columns:minmax(176px,1fr);gap:10px;overflow-x:auto;padding:14px max(16px,env(safe-area-inset-left,0px)) 6px}
.col{background:var(--sunk);border:1px solid var(--rule);border-radius:6px;padding:8px;min-height:120px}
.col h3{margin:0;font-size:13px;display:flex;justify-content:space-between;gap:6px}
.col h3 span{color:var(--ink-3);font-weight:600}
.col p{margin:2px 0 8px;font-size:11.5px;color:var(--ink-3)}
.card{background:var(--raised);border:1px solid var(--rule);border-radius:5px;padding:8px 9px;margin-bottom:8px}
.card .id{font-family:var(--mono);font-size:11.5px;color:var(--ink-3);display:flex;justify-content:space-between;gap:6px}
.card .t{display:block;font-weight:600;margin:2px 0 4px;text-decoration:none}
.card .t:hover{text-decoration:underline}
.card .m{font-size:11.5px;color:var(--ink-3)}.nw{white-space:nowrap}
.card .o{font-size:12px;color:var(--ink-2);margin-bottom:2px}.card .o.none{color:var(--ink-3);font-style:italic}
.badge{display:inline-block;font-size:11px;border-radius:3px;padding:0 5px;margin:4px 4px 0 0}
.b-warn{background:var(--warn-soft);color:var(--warn)}.b-bad{background:var(--bad-soft);color:var(--bad)}
.scopes{list-style:none;margin:6px 0 0;padding:0;font-size:11.5px;color:var(--ink-2)}
.scopes li{display:flex;justify-content:space-between;gap:6px;border-top:1px dashed var(--rule);padding-top:2px}
.scopes b{font-weight:600;color:var(--ink-3)}
details{margin:10px 0}summary{cursor:pointer;color:var(--ink-2);font-weight:600}
table{border-collapse:collapse;width:100%;background:var(--raised);font-size:13px}
th,td{text-align:left;padding:6px 8px;border-bottom:1px solid var(--rule);vertical-align:top}
th{background:var(--sunk);font-size:12px}
.tw{overflow-x:auto;border:1px solid var(--rule);border-radius:6px}
select{font:inherit;padding:2px 6px;margin-left:6px}label.meta{display:inline-block;margin-top:10px}label.meta+label.meta{margin-left:14px}
footer{padding:16px max(16px,env(safe-area-inset-left,0px)) 28px;color:var(--ink-3);font-size:12px}
""".replace("\n", "")

NO_OWNER = "~none"  # value of the owner filter for items without `owner:`
SCRIPT = """
(function(){var ss=['repo','owner'].map(function(k){return document.getElementById(k)}).filter(Boolean);if(!ss.length)return;
function v(k){var s=document.getElementById(k);return s?s.value:''}
function ok(e){var d=e.dataset,r=v('repo'),o=v('owner');
if(r&&d.repo!==undefined&&d.repo!==r)return false;
if(o&&d.owner!==undefined&&d.owner!==(o==='%s'?'':o))return false;return true}
function f(){document.querySelectorAll('[data-repo],[data-owner]').forEach(function(e){e.hidden=!ok(e)});
document.querySelectorAll('.col').forEach(function(c){c.querySelector('h3 span').textContent=c.querySelectorAll('.card:not([hidden])').length});
document.querySelectorAll('[data-group]').forEach(function(g){var n=g.querySelectorAll('[data-repo]:not([hidden])').length;g.hidden=!n;var s=g.querySelector('.n');if(s)s.textContent=n});}
ss.forEach(function(s){var k='board-'+s.id;s.addEventListener('change',function(){try{localStorage.setItem(k,s.value)}catch(e){}f()});
try{var x=localStorage.getItem(k);if(x!==null&&[].some.call(s.options,function(o){return o.value===x}))s.value=x}catch(e){}});f();})();
""" % NO_OWNER


def e(s) -> str:
    return html.escape(str(s), quote=True)


def card(it, multi):
    url = Path(it["file"]).as_uri()
    badges = "".join(f'<span class="badge b-bad">{e(f)}</span>' for f in it["flags"]) \
        + "".join(f'<span class="badge b-warn">{e(h)}</span>' for h in it["hints"])
    if it["oq"] and it["col"] != "input":
        badges += f'<span class="badge b-warn">{it["oq"]} open question{"s" if it["oq"] > 1 else ""}</span>'
    meta = [it["type"]] + ([f"created {it['created']}"] if it["created"] else []) \
        + ([f"from {it['origin']}"] if it["origin"] else [])
    scopes = ""
    if it["type"] == "project" and it["scopes"]:
        done = sum(1 for s in it["scopes"] if s["state"] == "done")
        n = len(it["scopes"])
        meta.append(f"{done} of {n} scope{'s' if n != 1 else ''} done")
        lines = []
        for s in it["scopes"]:
            where = {1: "on dev", 2: "on tst", 3: "in prod"}.get(s["stage"]) or (
                "branch" if s["branch"] else {"open": "not started", "in-progress": "in progress", "done": "done"}[s["state"]])
            if s.get("by_commit"):
                where += " (by commit)"
            lines.append(f"<li><span><b>{s['n']}</b> {e(s['name'])}</span><span>{e(where)}</span></li>")
        scopes = f'<ul class="scopes">{"".join(lines)}</ul>'
    repo = f"<span>{e(it['repo'])}</span>" if multi else ""
    owner = (f'<div class="o">{e(it["owner"])}</div>' if it["owner"] else '<div class="o none">no owner</div>')
    return (f'<div class="card" data-repo="{e(it["repo"])}" data-owner="{e(it["owner"])}">'
            f'<div class="id"><span>{e(it["id"])}</span>{repo}</div>'
            f'<a class="t" href="{e(url)}">{e(it["title"])}</a>{owner}<div class="m">'
            + " · ".join(f'<span class="nw">{e(m)}</span>' for m in meta) + "</div>"
            f"{badges}{scopes}</div>")


def sort_key(it):
    return (it["created"] or "", it["repo"], it["id"])


def render(repos: list[Repo], notes: list[str], watch: int | None) -> str:
    items = [i for r in repos for i in r.items]
    multi = len(repos) > 1
    now = datetime.now().strftime("%Y-%m-%d %H:%M")

    strips = []
    for r in repos:
        parts = [f"<b>{e(r.name)}</b>"]
        for k, label in (("tst", "dev → tst"), ("main", "tst → main")):
            if k in r.pending:
                n = r.pending[k]
                parts.append(f'<span class="{"pend" if n else ""}">{label}: {n} commit{"s" if n != 1 else ""} '
                             f'{"pending" if n else "— nothing pending"}</span>')
        parts.append(f"last fetch: {e(r.fetched) if r.fetched else 'never'}")
        strips.append(f'<div class="repo" data-repo="{e(r.name)}">' + " · ".join(parts) + "</div>")

    owners = {(i["repo"], i["id"]): i["owner"] for i in items}

    def owner_attr(rn, fid):  # a contradiction follows the owner filter when it names one item
        key = (rn, re.sub(r"^(P-\d{4})-\d+$", r"\1", fid))
        return f' data-owner="{e(owners[key])}"' if key in owners else ""

    probs = [(r.name, fid, msg) for r in repos for fid, msg in r.problems]
    alert = ""
    if probs:
        li = "".join(f'<li data-repo="{e(rn)}"{owner_attr(rn, fid)}>{e(rn) + " · " if multi else ""}'
                     f'<code>{e(fid)}</code> — {e(m)}</li>' for rn, fid, m in probs)
        alert = (f'<div class="alert" data-group><h2>Contradictions (<span class="n">{len(probs)}</span>)</h2>'
                 f"<ul>{li}</ul></div>")
    allnotes = notes + [f"{r.name}: {n}" for r in repos for n in r.notes]
    notes_html = (f'<div class="notes"><ul>{"".join(f"<li>{e(n)}</li>" for n in allnotes)}</ul></div>'
                  if allnotes else "")

    cols = []
    for key, title, hint in COLUMNS:
        cs = sorted((i for i in items if i["col"] == key), key=sort_key, reverse=True)
        body = "".join(card(i, multi) for i in cs[:PROD_SHOWN if key == "prod" else None])
        if key == "prod" and len(cs) > PROD_SHOWN:
            body += (f"<details><summary>{len(cs) - PROD_SHOWN} older</summary>"
                     + "".join(card(i, multi) for i in cs[PROD_SHOWN:]) + "</details>")
        cols.append(f'<div class="col"><h3>{e(title)}<span>{len(cs)}</span></h3><p>{e(hint)}</p>{body}</div>')

    closed = sorted((i for i in items if i["col"] == "closed"), key=sort_key, reverse=True)
    closed_html = ""
    if closed:
        rows = "".join(f'<tr data-repo="{e(i["repo"])}" data-owner="{e(i["owner"])}"><td><code>{e(i["id"])}</code></td>'
                       f'<td>{e(i["repo"])}</td><td><a href="{e(Path(i["file"]).as_uri())}">{e(i["title"])}</a></td>'
                       f'<td>{e(i["owner"]) or "—"}</td><td>{e(i["status"])}'
                       f'{" → " + e(i["promoted_to"]) if i["promoted_to"] else ""}</td></tr>' for i in closed)
        closed_html = (f'<details data-group><summary>Closed without code: promoted, archived or superseded '
                       f'(<span class="n">{len(closed)}</span>)</summary><div class="tw"><table><thead><tr><th>ID</th><th>Repo</th><th>Title</th>'
                       f"<th>Owner</th><th>Status</th></tr></thead><tbody>{rows}</tbody></table></div></details>")

    unread = [(r.name, p, why) for r in repos for p, why in r.unreadable]
    unread_html = ""
    if unread:
        rows = "".join(f'<tr data-repo="{e(rn)}"><td>{e(rn)}</td><td><code>{e(p)}</code></td><td>{e(w)}</td></tr>'
                       for rn, p, w in unread)
        unread_html = (f'<div data-group><h2>No readable status (<span class="n">{len(unread)}</span>)</h2>'
                       f"<p class=\"meta\">Not shown on the board: "
                       f"the status is never guessed from the text. Add the front-matter (see the board skill)."
                       f'</p><div class="tw"><table><thead><tr><th>Repo</th><th>File on dev</th><th>Why</th></tr>'
                       f"</thead><tbody>{rows}</tbody></table></div></div>")

    picker = ""
    if multi:
        opts = '<option value="">all repos</option>' + "".join(f'<option value="{e(r.name)}">{e(r.name)}</option>' for r in repos)
        picker = f'<label class="meta">Repo<select id="repo">{opts}</select></label>'
    names = sorted({i["owner"] for i in items if i["owner"]}, key=str.lower)
    if len(names) + any(not i["owner"] for i in items) > 1:  # only when there is something to pick
        opts = ('<option value="">everyone</option>'
                + "".join(f'<option value="{e(n)}">{e(n)}</option>' for n in names)
                + (f'<option value="{NO_OWNER}">no owner</option>' if any(not i["owner"] for i in items) else ""))
        picker += f'<label class="meta">Owner<select id="owner">{opts}</select></label>'
    refresh = f'<meta http-equiv="refresh" content="{watch}">' if watch else ""
    src = ", ".join(sorted({r.short(r.dev) or "?" for r in repos}))
    return (f'<!doctype html>\n<html lang="en"><head><meta charset="utf-8">'
            f'<meta name="viewport" content="width=device-width,initial-scale=1,viewport-fit=cover">{refresh}'
            f"<title>Work board</title><style>{CSS}</style></head><body>"
            f"<header><h1>Work board</h1><div class=\"meta\">Generated {e(now)} from the refs on this machine "
            f"(no fetch) · statuses read from <code>{e(src)}</code> · read-only"
            f"{' · refreshes every ' + str(watch) + ' s' if watch else ''}</div>"
            f'<div class="repos">{"".join(strips)}</div>{picker}{alert}{notes_html}</header>'
            f'<div class="board">{"".join(cols)}</div>'
            f"<section>{closed_html}{unread_html}</section>"
            f"<footer>Read-only. Regenerate with <code>python3 .claude/skills/board/board.py --open</code>.</footer>"
            f"<script>{SCRIPT}</script></body></html>\n")


# ---------------------------------------------------------------------------- main


def collect(paths):
    repo_paths, notes = find_repos(paths)
    repos = []
    for p in repo_paths:
        r = Repo(p)
        r.load()
        repos.append(r)
    return repos, notes


def default_out() -> Path:
    base = Path(os.environ.get("XDG_CACHE_HOME") or Path.home() / ".cache")
    return base / "claude-board" / "board.html"


def main() -> int:
    ap = argparse.ArgumentParser(description="Read-only board of pitches, tasks and projects.")
    ap.add_argument("paths", nargs="*", help="repos, or folders to search for repos that use the template "
                                             "(default: the current repo)")
    ap.add_argument("--open", action="store_true", help="open the page in the browser")
    ap.add_argument("--check", action="store_true", help="write nothing; print the board as text; exit 1 on unreadable files or contradictions")
    ap.add_argument("--watch", type=int, nargs="?", const=30, metavar="SECONDS",
                    help="rewrite the page every SECONDS (default 30); the open page reloads itself")
    ap.add_argument("--out", type=Path, default=None, help=f"where to write the page (default {default_out()})")
    args = ap.parse_args()

    repos, notes = collect(args.paths)
    if not repos:
        print("No repo found. " + " ".join(notes), file=sys.stderr)
        return 1

    if args.check:
        # The board as text first (for a summary), then every problem.
        multi = len(repos) > 1
        for r in repos:
            pend = ", ".join(f"{a} → {b}: {r.pending[b]} commit(s) pending"
                             for a, b in (("dev", "tst"), ("tst", "main")) if b in r.pending)
            print(f"{r.name}: {pend or 'no tst/main to compare'}; last fetch: {r.fetched or 'never'}")
        for key, title, _hint in COLUMNS:
            cs = sorted((i for r in repos for i in r.items if i["col"] == key), key=sort_key, reverse=True)
            if not cs:
                continue
            print(f"{title} ({len(cs)}):")
            for i in cs[:PROD_SHOWN if key == "prod" else None]:
                extra = "".join(f" [{f}]" for f in i["flags"] + i["hints"])
                extra += f" [{i['oq']} open question(s)]" if i["oq"] and key != "input" else ""
                print(f"  {i['repo'] + ' ' if multi else ''}{i['id']} {i['title']} — {i['owner'] or 'no owner'}{extra}")
            if key == "prod" and len(cs) > PROD_SHOWN:
                print(f"  … and {len(cs) - PROD_SHOWN} older")
        bad = 0
        for r in repos:
            for n in r.notes:
                print(f"{r.name}: note: {n}")
            for p, why in r.unreadable:
                print(f"{r.name}: unreadable {p}: {why}", file=sys.stderr)
                bad += 1
            for fid, msg in r.problems:
                print(f"{r.name}: {fid}: {msg}", file=sys.stderr)
                bad += 1
        items = sum(len(r.items) for r in repos)
        print(f"{items} work items read in {len(repos)} repo(s); {bad} problem(s).")
        return 1 if bad else 0

    out = (args.out or default_out()).expanduser().resolve()
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(render(repos, notes, args.watch), encoding="utf-8")
    print(f"Board: {out}")
    if args.open:
        webbrowser.open(out.as_uri())
    while args.watch:
        try:
            time.sleep(args.watch)
        except KeyboardInterrupt:
            return 0
        repos, notes = collect(args.paths)
        page = render(repos, notes, args.watch)
        out.write_text(page, encoding="utf-8")
    return 0


if __name__ == "__main__":
    sys.exit(main())
