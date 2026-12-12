"""Periodic tidy-up of extracted facts: merge restatements and tighten wordy ones.

Two stores, each grouped by entity (person/project/topic):

- the vault's router bullets under "## Router Inbox" in People/Projects/Topics notes. A merged
  bullet keeps every member's hidden router marker, so replay deduplication still recognises
  each source. Curated prose, hand-written bullets (no marker), multi-line and annotated
  (refinement/conflict) bullets, and bullets awaiting a clarification are left alone. The note
  is backed up under System/Router/Consolidation first and rewritten only if unchanged meanwhile.
- the phone's Inbox (proposed memories on the server). The worker may only change memories no
  person has touched (the server enforces it); merged members are archived, never deleted, and
  each memory keeps its original extraction.

Hermes calls are budgeted per pass, routing goes first (Runtime.consolidate), and a group is
asked about again only after it changed and a day has passed. Hermes output is untrusted: an
answer that does not cover every fact exactly once changes nothing.
"""
from __future__ import annotations

import hashlib
import json
import re
import sqlite3
import time
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path

from . import router
from .clarifications import NOTE_LOCK
from .io import atomic_write
from .router_markers import MARKER, marker

PROMPT = """You tidy the facts a personal knowledge base recorded about ONE person, project or topic.

Return ONLY valid JSON:
{"groups": [{"members": [0, 3], "text": "one concise fact"}]}

Rules:
- Every fact index appears in exactly one group. A fact unlike every other is a group of one.
- Group facts only when they state the same thing, or one says everything another says.
  Related but different facts stay in separate groups.
- text: one plain sentence, at most 30 words, keeping every specific detail its members state
  (names, numbers, dates, places, reasons). Drop filler and repetition. Add nothing the members
  do not say, and do not turn uncertain statements into certain ones.
- Name the subject explicitly so the fact reads on its own.
- Plain text only: no Markdown, no line breaks.
"""

CHUNK = 50  # facts per Hermes call; a larger entity is tidied in slices
MAX_TEXT = 400
REVISIT_SECONDS = 86400  # a changed group is asked about again at most once a day


def clean(text) -> str | None:
    if not isinstance(text, str):
        return None
    text = " ".join(text.split())
    if not 1 <= len(text) <= MAX_TEXT or "%%" in text or "<!--" in text or text.startswith(("#", "- ")):
        return None
    return text


def plan(count: int, raw: dict) -> list[dict] | None:
    """Validated groups (members sorted), or None when the answer does not cover each fact once."""
    groups = raw.get("groups") if isinstance(raw, dict) else None
    if not isinstance(groups, list):
        return None
    out, seen = [], set()
    for g in groups:
        members = g.get("members") if isinstance(g, dict) else None
        text = clean(g.get("text")) if isinstance(g, dict) else None
        if (not isinstance(members, list) or not members or text is None
                or not all(isinstance(m, int) and not isinstance(m, bool) and 0 <= m < count for m in members)
                or seen & set(members) or len(set(members)) != len(members)):
            return None
        seen |= set(members)
        out.append({"members": sorted(members), "text": text})
    return out if seen == set(range(count)) else None


def ask(cfg: dict, subject: str, facts: list[str]) -> list[dict] | None:
    user = json.dumps({"subject": subject, "facts": [dict(index=i, text=t) for i, t in enumerate(facts)]},
                      ensure_ascii=False, indent=2)
    return plan(len(facts), router.chat(cfg, PROMPT, user))


def digest(value) -> str:
    return hashlib.sha256(json.dumps(value, sort_keys=True, ensure_ascii=False).encode()).hexdigest()


# --- Vault notes ---------------------------------------------------------------------------------

BULLET = re.compile(r"^- (?P<when>\S+) — (?P<body>.+?)(?P<markers>(?:\s*(?:%% router:[a-f0-9]+ %%|<!-- router:[a-f0-9]+ -->))+)\s*$")


def note_entries(text: str, hold: set[str] = frozenset()) -> tuple[list[str], list[dict]]:
    """The note's lines and its tidy-able router bullets: one line, "when — body" plus markers."""
    lines = text.splitlines(keepends=True)
    entries, managed = [], False
    for i, line in enumerate(lines):
        if line.strip() == router.MANAGED_HEADER:
            managed = True
            continue
        if line.startswith("## "):
            managed = False
        if not managed or not (m := BULLET.match(line.rstrip("\r\n"))):
            continue
        if i + 1 < len(lines) and lines[i + 1].startswith(("  ", "\t", "&#x20;")):
            continue  # has a continuation; not a single-line router bullet
        eids = MARKER.findall(m["markers"])
        body = m["body"].strip()
        if body.startswith("[") or set(eids) & hold:
            continue  # refinement/conflict annotation, or a pending clarification needs it verbatim
        entries.append(dict(line=i, when=m["when"], text=body, eids=eids))
    return lines, entries


def rewrite(lines: list[str], entries: list[dict], groups: list[dict]) -> str:
    """Each group becomes one bullet at its first member's place, carrying all members' markers."""
    out = list(lines)
    for g in groups:
        members = [entries[i] for i in g["members"]]
        if len(members) == 1 and members[0]["text"] == g["text"]:
            continue
        eids = list(dict.fromkeys(e for m in members for e in m["eids"]))
        when = min(m["when"] for m in members)
        newline = "\r\n" if out[members[0]["line"]].endswith("\r\n") else "\n"
        out[members[0]["line"]] = f"- {when} — {g['text']} {' '.join(marker(e) for e in eids)}{newline}"
        for m in members[1:]:
            out[m["line"]] = ""
    return "".join(out)


class Consolidator:
    def __init__(self, data_dir: Path, vault: Path, clarifications=None, server=None, owner: str = ""):
        """server: a bridge.Bridge (its send) for the phone's Inbox, or None to tidy only the vault.
        owner: the service owner_name, whose facts about themself are archived from the Inbox."""
        self.vault, self.clarifications, self.server, self.owner = vault, clarifications, server, owner
        self.path = data_dir / "consolidation.sqlite3"
        data_dir.mkdir(parents=True, exist_ok=True)
        with self.connect() as db:
            db.executescript("""
                PRAGMA journal_mode=WAL;
                CREATE TABLE IF NOT EXISTS groups (key TEXT PRIMARY KEY, hash TEXT NOT NULL, at REAL NOT NULL);
            """)

    @contextmanager
    def connect(self):
        db = sqlite3.connect(self.path, timeout=10)
        try:
            with db:
                yield db
        finally:
            db.close()

    def due(self, key: str, value_hash: str, now: float) -> bool:
        with self.connect() as db:
            row = db.execute("SELECT hash, at FROM groups WHERE key=?", (key,)).fetchone()
        return row is None or (row[0] != value_hash and now - row[1] >= REVISIT_SECONDS)

    def remember(self, key: str, value_hash: str, now: float):
        with self.connect() as db:
            db.execute("INSERT OR REPLACE INTO groups VALUES(?,?,?)", (key, value_hash, now))

    def pending_clarifications(self) -> set[str]:
        if self.clarifications is None:
            return set()
        with self.clarifications.connect() as db:
            return {r[0] for r in db.execute("SELECT id FROM items WHERE state='pending'")}

    # --- Work lists --------------------------------------------------------------------------------

    def note_work(self, now: float) -> list[tuple]:
        hold = self.pending_clarifications()
        work = []
        for folder in router.ENTITY_FOLDERS.values():
            for path in sorted((self.vault / folder).glob("*.md")):
                if path.name == "_Tasks.md":
                    continue
                _, entries = note_entries(path.read_text(encoding="utf-8"), hold)
                key, h = f"note:{folder}/{path.name}", digest([(e["eids"], e["text"]) for e in entries])
                if len(entries) >= 2 and self.due(key, h, now):
                    work.append((len(entries), key, path))
        return work

    def memory_work(self, now: float) -> list[tuple]:
        if self.server is None:
            return []
        memories = self.server.send("GET", "/v1/worker/memories?state=proposed")["memories"]
        memories = self.archive_owner_facts(memories)
        groups: dict[tuple, list] = {}
        for m in memories:
            if m["kind"] == "fact" and m.get("worker_editable") and m.get("entity_name"):
                groups.setdefault((m.get("entity_type") or "", m["entity_name"].casefold()), []).append(m)
        work = []
        for (etype, name), members in groups.items():
            members.sort(key=lambda m: (m.get("observed_at") or "", m["id"]))
            key, h = f"memory:{etype}:{name}", digest(sorted((m["id"], m["text"]) for m in members))
            if len(members) >= 2 and self.due(key, h, now):
                work.append((len(members), key, members))
        return work

    def archive_owner_facts(self, memories: list[dict]) -> list[dict]:
        """Archive Inbox facts about the owner themself (router.route stopped extracting them on
        2026-12-12). No Hermes call. Returns the memories left; one a person touched stays."""
        own = [m for m in memories if m["kind"] == "fact" and m.get("worker_editable")
               and m.get("entity_type") == "person" and router.is_owner(self.owner, m.get("entity_name"))]
        archived = set()
        for start in range(0, len(own), 100):
            changes = [{"id": m["id"], "revision": m["revision"], "state": "archived"} for m in own[start:start + 100]]
            results = self.server.send("POST", "/v1/worker/memories/consolidate", {"changes": changes})["results"]
            archived |= {r["id"] for r in results if r["outcome"] == "applied"}
        return [m for m in memories if m["id"] not in archived]

    # --- One group ---------------------------------------------------------------------------------

    def tidy_note(self, cfg: dict, key: str, path: Path, now: float):
        """Raises when Hermes fails, so the pass stops."""
        original = path.read_bytes()
        lines, entries = note_entries(original.decode("utf-8"), self.pending_clarifications())
        groups = []
        for start in range(0, len(entries), CHUNK):
            part = entries[start:start + CHUNK]
            answer = ask(cfg, path.stem, [e["text"] for e in part]) if len(part) > 1 else None
            groups += [dict(g, members=[start + i for i in g["members"]]) for g in answer or
                       [{"members": [i], "text": e["text"]} for i, e in enumerate(part)]]
        updated = rewrite(lines, entries, groups).encode("utf-8")
        if updated != original:
            stamp = datetime.fromtimestamp(now, timezone.utc).strftime("%Y%m%dT%H%M%SZ")
            relative = path.relative_to(self.vault)
            with NOTE_LOCK:  # the router and clarifications append under the same lock
                if path.read_bytes() != original:
                    return  # edited meanwhile; try again next pass
                atomic_write(self.vault / "System/Router/Consolidation" / stamp / relative, original)
                atomic_write(path, updated)
        _, after = note_entries(updated.decode("utf-8"), self.pending_clarifications())
        self.remember(key, digest([(e["eids"], e["text"]) for e in after]), now)

    def tidy_memories(self, cfg: dict, key: str, members: list[dict], now: float):
        changes, survivors = [], []
        for start in range(0, len(members), CHUNK):
            part = members[start:start + CHUNK]
            answer = ask(cfg, part[0]["entity_name"], [m["text"] for m in part]) if len(part) > 1 else None
            for g in answer or [{"members": [i], "text": m["text"]} for i, m in enumerate(part)]:
                keep, *rest = [part[i] for i in g["members"]]  # the earliest observed survives
                if g["text"] != keep["text"]:
                    changes.append({"id": keep["id"], "revision": keep["revision"], "text": g["text"]})
                changes += [{"id": m["id"], "revision": m["revision"], "state": "archived"} for m in rest]
                survivors.append((keep["id"], g["text"]))
        results = []
        for start in range(0, len(changes), 100):
            results += self.server.send("POST", "/v1/worker/memories/consolidate",
                                        {"changes": changes[start:start + 100]})["results"]
        # Skipped changes (a person got there first) leave the hash different: revisited tomorrow.
        clean_run = all(r["outcome"] == "applied" for r in results)
        self.remember(key, digest(sorted(survivors)) if clean_run else "partial", now)

    # --- A pass ------------------------------------------------------------------------------------

    def run(self, cfg: dict, budget: int, now: float | None = None) -> dict:
        """Tidy the largest changed groups first until `budget` Hermes calls are spent."""
        now = time.time() if now is None else now
        spent, done = 0, 0
        work = sorted([(n, k, "note", v) for n, k, v in self.note_work(now)]
                      + [(n, k, "memory", v) for n, k, v in self.memory_work(now)], key=lambda w: (-w[0], w[1]))
        for n, key, kind, value in work:
            need = -(-n // CHUNK)  # Hermes calls this group takes
            if spent and spent + need > budget:
                continue  # a smaller group may still fit; this one waits for a fresh budget
            (self.tidy_note if kind == "note" else self.tidy_memories)(cfg, key, value, now)
            spent += need
            done += 1
        return {"groups": done, "calls": spent, "waiting": max(len(work) - done, 0)}
