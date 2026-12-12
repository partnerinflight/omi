"""Knowledge router: turn published conversations into decisions, facts, tasks and ideas.

Ported from the standalone C:\\second-brain-router (v4.1) so the service runs it for every
published window. Hermes extracts candidates, collapses duplicates inside the batch, then
reconciles them against everything the router already wrote (new / duplicate / refinement /
conflict). Items are appended under "## Router Inbox" in the vault; curated prose is never
rewritten, and every routed source gets a ledger record under System/Router/Ledger.
"""

from __future__ import annotations
import hashlib
import json
import re
import sqlite3
import time
import urllib.request
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from .io import atomic_write, write_json
from .clarifications import NOTE_LOCK
from .router_markers import MARKER, marker as event_marker

MANAGED_HEADER = "## Router Inbox"
ENTITY_FOLDERS = {"person": "People", "project": "Projects", "topic": "Topics"}
LAYOUT = ["People", "Projects", "Topics", "Decisions", "Ideas", "Daily",
          "System/Router/Ledger", "System/Router/Reconciliation"]

EXTRACT_PROMPT = """You are a strict information extraction component for a personal knowledge router.

Return ONLY valid JSON. Do not use tools. Do not read or write files. Do not browse.
Do not infer private facts that are not explicitly supported by the source.
Ignore jokes, obvious hypotheticals, speculation, and filler unless they are themselves important.
Prefer fewer high-confidence items over exhaustive extraction.

Use exactly this schema:
{
  "facts": [
    {
      "entity_type": "person" | "project" | "topic",
      "entity_name": "canonical short name",
      "fact": "one atomic durable fact",
      "confidence": 0.0-1.0,
      "observed_at": "ISO timestamp or null"
    }
  ],
  "decisions": [
    {"text": "decision and rationale if present", "confidence": 0.0-1.0, "observed_at": "ISO timestamp or null"}
  ],
  "tasks": [
    {"text": "commitment/action", "owner": "name or null", "due": "date/time or null", "confidence": 0.0-1.0,
     "span": [start, end] or null}
  ],
  "ideas": [
    {"text": "idea worth retaining", "confidence": 0.0-1.0}
  ],
  "daily_summary": ["important chronological event"],
  "clarifications": [{"text": "exact text of an extracted item", "question": "specific missing-context question"}]
}

Rules:
- Apply the usefulness threshold to EVERY category, including daily_summary and tasks.
  A retained conversation is not permission to capture every statement in it.
  Keep only information that changes a future action, records a consequential outcome,
  or supplies durable context worth retrieving weeks later. Empty arrays are preferred
  over a diary of ordinary conversation. Naming the speaker does not make an item useful.
- Omit routine studying, homework, piano practice, chores, temporary tidying, casual
  complaints about classes, shopping wishes, and vague intentions to make progress.
  "Speaker 1 had substantial studying to do and needed to practice piano" is noise;
  it stays omitted even if Speaker 1 is identified. Do not request clarification for it.
  By contrast, an adopted recurring lesson schedule or a concrete release test plan
  with deliverables can matter. Judge the consequences, not isolated keywords.
- Tasks require an adopted, specific, meaningful commitment, not "I need to" chatter.
  A task is a discrete future action with a clear point of completion. Omit work the
  speaker says they are already doing or have done ("I'm already pushing for her
  promotion", "I've scheduled meetings with the PMs"), ongoing responsibilities,
  habits and recurring practices, and status reports. Owner is the person who committed
  to the action, named as in the source; never assign someone else's commitment to the
  person they discussed it with.
  daily_summary is for consequential events/outcomes only, not summaries of what was
  discussed, reminders of ordinary chores, or duplicate copies of another category.
  Do not rescue rejected content by moving it into facts, ideas, or daily_summary.
- OWNER, when given, is the person who recorded the source. Omit facts about the owner
  themself (their career, preferences, history, feelings or opinions): they need no
  reminding. Facts the owner states about other people, projects and topics stay.
- A task's span is the stretch a listener needs to understand the task without the rest of
  the conversation: from the first line that sets it up (the problem, request or proposal
  that says what must be done) through the line where the owner commits to it, under 45
  seconds. "Okay, I'll see if I can fix that" alone is not enough; start where "that" is
  explained. Copy the start seconds of the first line and the end seconds of the last from
  their [start-end] brackets. Use null when the source has no bracketed times.
- Decisions must be explicit real-world choices with lasting consequences for the owner,
  their projects, relationships, or meaningful commitments. A choice is not useful merely
  because someone accepted, chose, agreed, or decided something.
- Exclude routine shopping/bargaining (for example accepting 35 for two shoes), incidental
  one-off logistics, fictional characters' choices, read-aloud stories, games, and media.
  Never treat dialogue from these sources as the owner's personal knowledge.
- Suggestions ("the team should"), preferences, willingness, and general advice are not
  decisions unless the transcript establishes an actual adopted choice. Omit decisions
  without enough context to explain what changed and why it matters later, unless
  it is meaningful and a specific question can recover the missing context.
- Make each item understandable on its own: include the people/team, meeting or
  project involved when supported anywhere in the source. A named beneficiary
  is not necessarily the other participant ("so Eugene can attend" does not
  identify whom he meets). Never invent a name or infer who a pronoun refers to.
- For useful but incomplete items, add a clarification with the EXACT extracted
  text and a concise question. Example: a recurring Wednesday 11:00 meeting with
  no named counterpart needs "Who is this recurring meeting with, and what is it for?"
  Flag unresolved people, anonymous Speaker labels, or missing meeting/project
  context needed to understand or act on the item. No question is needed when
  the source identifies a sufficient team or role. Do not ask about immaterial
  details or manufacture useful items just to ask questions. Empty lists are valid.
- Keep meaningful project/release/pricing choices, adopted team policies, recurring schedule
  changes, and consequential personal commitments. Empty decisions arrays are valid.
- A fact must be atomic.
- A statement MAY legitimately produce both a durable entity fact and a decision when both are useful.
  Example: "We decided Whisper runs on the Threadripper" can produce:
  (a) a project fact describing the resulting architecture, and
  (b) a decision recording that the architecture was chosen.
- Do not create redundant copies within the same category.
- Do not turn uncertain language into certainty.
- Use the transcript metadata timestamp when the source does not state a more precise time.
- Entity names should be stable and human-readable.
"""

COLLAPSE_PROMPT = """You collapse semantic duplicates inside ONE extraction batch for a personal knowledge router.

The candidates may be facts or decisions. Two candidates are duplicates if they express substantially the same durable meaning, even if one is labeled fact and the other decision.

Return ONLY:
{
  "items": [
    {
      "index": 0,
      "action": "keep" | "duplicate",
      "duplicate_of": 0 | null,
      "reason": "brief explanation"
    }
  ]
}

Rules:
- Return exactly one item for every candidate index.
- The first/most useful representation of a meaning should be kept.
- A duplicate must point to an earlier kept candidate.
- When a fact and a decision encode the same meaning, prefer the decision if the source explicitly describes a deliberate choice ("decided", "chose", "will use", "agreed", etc.).
- Otherwise prefer the more specific, durable formulation.
- Do not collapse items merely because they are related.
- Do not infer beyond supplied text.
"""

GLOBAL_PROMPT = """You reconcile candidate durable knowledge against ALL existing durable knowledge in a personal knowledge base.

Existing items can be facts or decisions. Candidate items can also be facts or decisions.
Classification is semantic and CROSS-CATEGORY.

For every candidate classify as:
- new: meaning is not already represented.
- duplicate: same durable meaning is already represented, even if the existing item is a different category.
- refinement: adds meaningful specificity to an existing item without contradicting it.
- conflict: materially contradicts an existing item or indicates the old item may no longer be true.

Return ONLY:
{
  "items": [
    {
      "index": 0,
      "action": "new" | "duplicate" | "refinement" | "conflict",
      "matched_index": 0 | null,
      "reason": "brief explanation"
    }
  ]
}

Rules:
- Return exactly one item per candidate.
- `matched_index` refers to the index in existing_items; null only for new.
- Treat cross-category equivalence as duplicate. Example:
  existing decision: "Run Whisper on the Threadripper"
  candidate project fact: "Whisper runs on the Threadripper"
  => duplicate.
- Prefer duplicate over refinement when wording/rationale changes but durable meaning does not.
- Use refinement only when the candidate contributes materially new detail.
- Do not infer beyond supplied text.
"""

TASK_PROMPT = """You deduplicate new task candidates for one person's todo list.

existing_tasks are open todos and tasks already routed but not yet on the list. candidates come
from one new conversation, in order.

Return ONLY:
{
  "items": [
    {
      "index": 0,
      "action": "new" | "duplicate",
      "existing_index": 0 | null,
      "candidate_index": 0 | null,
      "reason": "brief explanation"
    }
  ]
}

Rules:
- Return exactly one item per candidate.
- duplicate: the same commitment as an existing task or an earlier candidate, worded differently,
  or a step the person would not track separately because finishing the other task does it.
  Example: existing "Schedule therapy for Ethan"; candidate "Find a therapist for Ethan if his
  mother does not already have one" => duplicate (existing_index 0).
- Point a duplicate at exactly one of existing_index or candidate_index (an earlier candidate).
- new: a different person, object, place or deadline, or a separate commitment that is only
  related. When unsure, answer new: a missing task is worse than a repeated one.
- Do not infer beyond supplied text.
"""


# --- Hermes -----------------------------------------------------------------------------------

def _json_object(text: str) -> dict:
    text = text.strip()
    if text.startswith("```"):
        text = re.sub(r"^```(?:json)?\s*", "", text)
        text = re.sub(r"\s*```$", "", text)
    try:
        value = json.loads(text)
    except json.JSONDecodeError:
        start, end = text.find("{"), text.rfind("}")
        if start < 0 or end <= start:
            raise ValueError("Hermes returned no JSON object")
        value = json.loads(text[start:end + 1])
    if not isinstance(value, dict):
        raise ValueError("Hermes returned JSON that is not an object")
    return value


def chat(cfg: dict, system: str, user: str) -> dict:
    from .adaptive.pipeline import hermes_api_key

    headers = {"Content-Type": "application/json"}
    if key := hermes_api_key(cfg):
        headers["Authorization"] = f"Bearer {key}"
    body = {"model": cfg.get("hermes_model", "default"), "stream": False,
            "messages": [{"role": "system", "content": system}, {"role": "user", "content": user}]}
    request = urllib.request.Request(cfg["hermes_url"], data=json.dumps(body).encode("utf-8"),
                                     headers=headers, method="POST")
    with urllib.request.urlopen(request, timeout=cfg.get("router_timeout_seconds", 180)) as response:
        reply = json.loads(response.read().decode("utf-8"))
    return _json_object(reply["choices"][0]["message"]["content"])


# --- Validation (Hermes output is untrusted) ---------------------------------------------------

def _text(value) -> str | None:
    return value.strip() if isinstance(value, str) and value.strip() else None


def _confidence(value) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return float(value) if 0.0 <= value <= 1.0 else None


def _items(obj: dict, key: str) -> list[dict]:
    value = obj.get(key, [])
    return [x for x in value if isinstance(x, dict)] if isinstance(value, list) else []


def parse_extraction(obj: dict) -> dict:
    """Keep only well-formed items; one malformed item does not discard the rest."""
    result = {"facts": [], "decisions": [], "tasks": [], "ideas": [], "daily_summary": [], "clarifications": []}
    for x in _items(obj, "facts"):
        name, fact, conf = _text(x.get("entity_name")), _text(x.get("fact")), _confidence(x.get("confidence"))
        if x.get("entity_type") in ENTITY_FOLDERS and name and fact and conf is not None:
            result["facts"].append(dict(entity_type=x["entity_type"], entity_name=name, fact=fact,
                                        confidence=conf, observed_at=_text(x.get("observed_at"))))
    for x in _items(obj, "decisions"):
        text, conf = _text(x.get("text")), _confidence(x.get("confidence"))
        if text and conf is not None:
            result["decisions"].append(dict(text=text, confidence=conf, observed_at=_text(x.get("observed_at"))))
    for x in _items(obj, "tasks"):
        text, conf = _text(x.get("text")), _confidence(x.get("confidence"))
        if text and conf is not None:
            result["tasks"].append(dict(text=text, owner=_text(x.get("owner")), due=_text(x.get("due")), confidence=conf,
                                        span=x.get("span")))
    for x in _items(obj, "ideas"):
        text, conf = _text(x.get("text")), _confidence(x.get("confidence"))
        if text and conf is not None:
            result["ideas"].append(dict(text=text, confidence=conf))
    daily = obj.get("daily_summary", [])
    result["daily_summary"] = [t for t in (_text(x) for x in daily) if t] if isinstance(daily, list) else []
    for x in _items(obj, "clarifications")[:100]:
        text, question = _text(x.get('text')), _text(x.get('question'))
        if text and question and len(question) <= 500:
            result['clarifications'].append(dict(text=text, question=question))
    return result


def normalize_collapse(raw: dict, count: int) -> list[dict]:
    by_index = {x.get("index"): x for x in _items(raw, "items") if isinstance(x.get("index"), int)}
    kept, out = set(), []
    for i in range(count):
        item = by_index.get(i)
        action, target = (item.get("action"), item.get("duplicate_of")) if item else (None, None)
        if action == "duplicate" and isinstance(target, int) and target < i and target in kept:
            out.append(dict(index=i, action="duplicate", duplicate_of=target, reason=str(item.get("reason", ""))))
            continue
        reason = str(item.get("reason", "")) if item and action == "keep" else (
            "Collapser omitted or invalid; defaulted conservatively to keep.")
        kept.add(i)
        out.append(dict(index=i, action="keep", duplicate_of=None, reason=reason))
    return out


def normalize_global(raw: dict, count: int, existing: int) -> list[dict]:
    by_index = {x.get("index"): x for x in _items(raw, "items") if isinstance(x.get("index"), int)}
    out = []
    for i in range(count):
        item = by_index.get(i) or {}
        action, match = item.get("action"), item.get("matched_index")
        valid_match = isinstance(match, int) and 0 <= match < existing
        if action in ("duplicate", "refinement", "conflict") and valid_match:
            out.append(dict(index=i, action=action, matched_index=match, reason=str(item.get("reason", ""))))
        else:
            reason = str(item.get("reason", "")) if action == "new" else "Missing or invalid match; defaulted to new."
            out.append(dict(index=i, action="new", matched_index=None, reason=reason))
    return out


# --- Vault ------------------------------------------------------------------------------------

def safe_name(name: str) -> str:
    name = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "-", name).strip().rstrip(".")
    return name[:120] or "Unknown"


def source_hash(source_id: str, text: str) -> str:
    return hashlib.sha256((source_id + "\n" + text).encode("utf-8")).hexdigest()


def event_id(shash: str, kind: str, key: str, text: str) -> str:
    payload = "\n".join([shash, kind, key.casefold().strip(), text.casefold().strip()])
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:16]


def ledger_path(vault: Path, shash: str) -> Path:
    return vault / "System" / "Router" / "Ledger" / f"{shash}.json"


def read_managed_entries(path: Path) -> list[tuple[str, str]]:
    """(when, text) of each router bullet; when is "" for a bullet without the "when — " prefix."""
    if not path.exists():
        return []
    text = path.read_text(encoding="utf-8")
    if MANAGED_HEADER not in text:
        return []
    items = []
    for line in text.split(MANAGED_HEADER, 1)[1].splitlines():
        if line.startswith("## "):
            break
        if line.startswith("- "):
            when, body = "", line[2:].strip()
            if " — " in body:
                when, body = body.split(" — ", 1)
            body = MARKER.sub("", body).rstrip()
            # Compare meaning, not the reconciliation annotation.
            body = re.sub(r"^\[(?:REFINEMENT|CONFLICT)(?: of|S with)?:.*?\]\s*", "", body)
            if body:
                items.append((when.strip(), body))
    return items


def read_managed_items(path: Path) -> list[str]:
    return [body for _, body in read_managed_entries(path)]


# --- Similarity (cheap, local) -------------------------------------------------------------------
# The knowledge base outgrew one reconciliation prompt: by 2026-11 every call carried ~3,000
# existing items and every verdict came back unusable, so every candidate defaulted to "new".
# Hermes now sees only the existing items most likely to match, and near-identical wording is
# settled here without a call at all.

WORD = re.compile(r"[a-z0-9]+")
STOPWORDS = frozenset("""a an and are as at be been but by for from had has have he her his i in is it its of on or
    our she so that the their them they this to was we were will with""".split())
# Words whose presence flips a statement; a candidate differing by one of them is never a local duplicate.
NEGATIONS = frozenset("not no never nor t without none cannot neither".split())
RECONCILE_LIMIT = 60  # existing items per reconciliation prompt
TASK_META = re.compile(r"\s*\((?:owner|due): [^()]*\)\s*$")  # the "(owner: X; due: Y)" a routed task carries


def tokens(text: str) -> frozenset[str]:
    return frozenset(w for w in WORD.findall(text.casefold()) if w not in STOPWORDS)


def similarity(a: str | frozenset, b: str | frozenset) -> float:
    a, b = (tokens(x) if isinstance(x, str) else x for x in (a, b))
    return len(a & b) / len(a | b) if a and b else 0.0


def near_duplicate(text: str, existing: list[str]) -> int | None:
    """Index of an existing item that already says everything `text` says (every content word of
    it, and no negation between them), or None. Deliberately strict: one swapped word, such as
    another person's name, means a different fact, which only Hermes may call a duplicate."""
    t = tokens(text)
    if len(t) < 3:
        return None
    best = None
    for i, x in enumerate(existing):
        e = tokens(x)
        if t <= e and not (e - t) & NEGATIONS:
            score = len(t) / len(e)
            if best is None or score > best[0]:
                best = (score, i)
    return best[1] if best else None


def relevant(existing: list[dict], candidates: list[dict], day: str = "", limit: int = RECONCILE_LIMIT) -> list[int]:
    """Indices of the existing items a reconciliation prompt should carry: lexically similar ones,
    facts about the same entity, and items recorded the same day (consecutive windows of one
    conversation repeat each other), best first, at most `limit`, returned in original order."""
    if len(existing) <= limit:
        return list(range(len(existing)))  # small enough to show whole: paraphrases share few words
    wanted = [tokens(c["text"]) for c in candidates]
    scopes = {c["scope"] for c in candidates if c.get("kind") == "fact"}
    scored = []
    for i, x in enumerate(existing):
        score = max((similarity(tokens(x["text"]), w) for w in wanted), default=0.0)
        score += 0.5 * (x.get("kind") == "fact" and x.get("scope") in scopes)
        score += 0.3 * bool(day and (x.get("when") or "")[:10] == day)
        if score > 0:
            scored.append((-score, i))
    return sorted(i for _, i in sorted(scored)[:limit])


def existing_tasks(vault: Path) -> list[str]:
    """Open todos (ToDos/Tasks.md, whoever owns it) plus routed tasks not yet promoted there.
    Done and dismissed todos are left out, so a task that recurs after completion is new again."""
    todo_file = vault / "ToDos" / "Tasks.md"
    todos = todo_file.read_text(encoding="utf-8") if todo_file.exists() else ""
    listed = set(MARKER.findall(todos))
    out = [MARKER.sub("", m.group(1)).strip() for m in re.finditer(r"^\s*- \[ \] (.+)$", todos, re.M)]
    inbox = vault / "Projects" / "_Tasks.md"
    if inbox.exists() and MANAGED_HEADER in (text := inbox.read_text(encoding="utf-8")):
        for line in text.split(MANAGED_HEADER, 1)[1].splitlines():
            if line.startswith("- ") and not set(MARKER.findall(line)) & listed:
                out.append(MARKER.sub("", line[2:]).strip())
    return [t for t in out if t]


def normalize_tasks(raw: dict, count: int, existing: int) -> list[dict]:
    by_index = {x.get("index"): x for x in _items(raw, "items") if isinstance(x.get("index"), int)}
    out, kept = [], set()
    for i in range(count):
        item = by_index.get(i) or {}
        e, c = item.get("existing_index"), item.get("candidate_index")
        if item.get("action") == "duplicate" and isinstance(e, int) and 0 <= e < existing and c is None:
            out.append(dict(index=i, action="duplicate", existing_index=e, candidate_index=None, reason=str(item.get("reason", ""))))
            continue
        if item.get("action") == "duplicate" and isinstance(c, int) and c in kept and e is None:
            out.append(dict(index=i, action="duplicate", existing_index=None, candidate_index=c, reason=str(item.get("reason", ""))))
            continue
        kept.add(i)  # anything malformed stays: losing a task is worse than repeating one
        out.append(dict(index=i, action="new", existing_index=None, candidate_index=None,
                        reason=str(item.get("reason", "")) if item.get("action") == "new" else "Missing or invalid match; kept."))
    return out


def existing_knowledge(vault: Path, decision_files: int = 90) -> list[dict]:
    items = []
    for entity_type, folder in ENTITY_FOLDERS.items():
        for path in sorted((vault / folder).glob("*.md")):
            if path.name != "_Tasks.md":
                items += [dict(kind="fact", scope=f"{entity_type}:{path.stem}", text=t, when=w)
                          for w, t in read_managed_entries(path)]
    for path in sorted((vault / "Decisions").glob("*.md"), reverse=True)[:decision_files]:
        items += [dict(kind="decision", scope="global decisions", text=t, when=w) for w, t in read_managed_entries(path)]
    return items


def reconcile(cfg: dict, existing: list[dict], surviving: list[dict], day: str) -> tuple[list[dict], int]:
    """Verdicts for surviving candidates (matched_index into `existing`) and how many defaulted to
    new because Hermes's answer was unusable. Near-identical wording needs no Hermes call."""
    verdicts, ask = {}, []
    texts = [x["text"] for x in existing]
    for c in surviving:
        match = near_duplicate(c["text"], texts)
        if match is None:
            ask.append(c)
        else:
            verdicts[c["index"]] = dict(index=c["index"], action="duplicate", matched_index=match,
                                        reason="Near-identical wording.")
    shown = relevant(existing, ask, day) if ask else []
    if ask and not shown:
        verdicts.update({c["index"]: dict(index=c["index"], action="new", matched_index=None,
                                          reason="No related existing knowledge.") for c in ask})
    elif ask:
        prompt = [dict(c, index=i) for i, c in enumerate(ask)]
        raw = chat(cfg, GLOBAL_PROMPT, json.dumps(
            {"existing_items": [dict(index=i, kind=existing[j]["kind"], scope=existing[j]["scope"], text=existing[j]["text"])
                                for i, j in enumerate(shown)], "candidates": prompt},
            ensure_ascii=False, indent=2))
        for c, v in zip(ask, normalize_global(raw, len(ask), len(shown))):
            verdicts[c["index"]] = dict(v, index=c["index"],
                                        matched_index=shown[v["matched_index"]] if v["matched_index"] is not None else None)
    out = [verdicts[c["index"]] for c in surviving]
    return out, sum(v["reason"].startswith("Missing or invalid match") for v in out)


def append_item(path: Path, bullet: str, eid: str) -> bool:
    with NOTE_LOCK:
        return _append_item(path, bullet, eid)


def _append_item(path: Path, bullet: str, eid: str) -> bool:
    bullet = re.sub(r"\s+", " ", bullet.replace("&#x20;", " ").replace("\\\n", " ")).strip()
    marker = event_marker(eid)
    existing = path.read_text(encoding="utf-8") if path.exists() else ""
    if eid in MARKER.findall(existing):
        return False
    if not existing and not re.fullmatch(r"\d{4}-\d{2}-\d{2}", path.stem):
        existing = f"# {path.stem}\n\n"
    if MANAGED_HEADER not in existing:
        existing += ("" if existing.endswith("\n") else "\n") + f"\n{MANAGED_HEADER}\n"
    existing += ("" if existing.endswith("\n") else "\n") + f"- {bullet} {marker}\n"
    atomic_write(path, existing.encode("utf-8"))
    return True


def _annotation(action: str, matched: dict | None) -> str:
    if action == "refinement":
        return f"[REFINEMENT of {matched['kind']}: {matched['text']}] " if matched else "[REFINEMENT] "
    if action == "conflict":
        return f"[CONFLICTS with {matched['kind']}: {matched['text']}] " if matched else "[CONFLICT] "
    return ""


# --- One source -------------------------------------------------------------------------------

LINE = re.compile(r"^\[(\d+(?:\.\d+)?)-(\d+(?:\.\d+)?)\] (.+?) \([^()]*\): ", re.M)  # speakers.render
MAX_TASK_CLIP_SECONDS = 45.0  # 48 s with padding stays under the server's 2 MB clip limit
MIN_TASK_CONTEXT_SECONDS = 20.0


def task_span(text: str, span) -> dict | None:
    """Where a task was said, from the model's span checked against the source's own
    [start-end] lines (speakers.render): None unless it overlaps a real line. A clip must make
    sense on its own, not just "okay, I'll do that": it starts at least MIN_TASK_CONTEXT_SECONDS
    before the span's end, at the start of a line rather than in silence. An over-long span
    keeps its end, where the commitment is. The speaker is the last line the span touches:
    whoever committed."""
    if not (isinstance(span, list) and len(span) == 2 and all(
            isinstance(v, (int, float)) and not isinstance(v, bool) for v in span)):
        return None
    start, end = float(span[0]), float(span[1])
    lines = [(float(a), float(b), who) for a, b, who in LINE.findall(text)]
    touched = [(a, b, who) for a, b, who in lines if a < end and b > start]  # lines only touching it don't count
    if end <= start or not touched:
        return None
    context = min((a for a, b, _ in lines if b > end - MIN_TASK_CONTEXT_SECONDS and a < end), default=start)
    start = max(min(start, context), end - MAX_TASK_CLIP_SECONDS)
    return {"start": start, "end": end, "speaker": touched[-1][2]}

def is_owner(owner: str, entity_name) -> bool:
    """Whether a person entity is the owner (service owner_name): the name itself, or it plus
    one surname. Not "Eugene's wife" or "Eugene and Diana", who are other people."""
    o, n = owner.casefold().split(), str(entity_name or "").casefold().split()
    return bool(o) and n[:len(o)] == o and (len(n) == len(o) or (
        len(n) == len(o) + 1 and n[-1].isalpha() and n[-1] != "and"))


def route(cfg: dict, vault: Path, source_id: str, text: str, observed_at: str, clarifications=None,
          owner: str = "") -> dict:
    """Route one source. Idempotent: a source with a ledger record is skipped. owner (service
    owner_name) is who recorded it; facts about them are not kept."""
    shash = source_hash(source_id, text)
    if ledger_path(vault, shash).exists():
        return {"skipped": "already routed"}
    for folder in LAYOUT:
        (vault / folder).mkdir(parents=True, exist_ok=True)

    user = (f"SOURCE_ID: {source_id}\n" + (f"OWNER: {owner}\n" if owner.strip() else "")
            + f"DEFAULT_OBSERVED_AT: {observed_at or 'unknown'}\n\nSOURCE:\n{text}\n")
    extraction = parse_extraction(chat(cfg, EXTRACT_PROMPT, user))
    def publish(path, bullet, eid, content):
        questions = list(dict.fromkeys(x['question'] for x in extraction['clarifications'] if x['text'] == content))
        if re.search(r'\b(?:Speaker\s+\d+|unknown speaker|unidentified person)\b', content, re.I) and not questions:
            questions = ['Who is the unidentified person mentioned here?']
        # Persist the review first so crash replay cannot leave an untracked item.
        if questions and clarifications is not None:
            clean = re.sub(r'\s+', ' ', bullet.replace('&#x20;', ' ').replace('\\\n', ' ')).strip()
            clarifications.add(eid, path, clean, questions, text)
        return append_item(path, bullet, eid)
    # The owner needs no reminding about themselves; the ledger keeps these, the bridge skips them.
    own = [f for f in extraction["facts"] if f["entity_type"] == "person" and is_owner(owner, f["entity_name"])]
    payloads = ([("fact", f) for f in extraction["facts"] if not any(f is x for x in own)]
                + [("decision", d) for d in extraction["decisions"]])
    candidates = [
        dict(index=i, kind=kind,
             scope=f"{item['entity_type']}:{item['entity_name']}" if kind == "fact" else "global decisions",
             text=item["fact"] if kind == "fact" else item["text"])
        for i, (kind, item) in enumerate(payloads)
    ]

    # One candidate cannot duplicate another; skip that Hermes call.
    if len(candidates) > 1:
        raw = chat(cfg, COLLAPSE_PROMPT, json.dumps({"candidates": candidates}, ensure_ascii=False, indent=2))
    else:
        raw = {"items": [dict(index=0, action="keep", reason="single candidate")] if candidates else []}
    collapse = normalize_collapse(raw, len(candidates))
    survivors = [c["index"] for c in collapse if c["action"] == "keep"]
    surviving = [dict(candidates[orig], index=i) for i, orig in enumerate(survivors)]

    def item_id(kind, item):
        when = item.get("observed_at") or observed_at
        if kind == "fact":
            return event_id(shash, "fact", f"{item['entity_type']}:{item['entity_name']}", item["fact"])
        return event_id(shash, "decision", when[:10], item["text"])

    # Items a duplicate check dropped; the bridge leaves them out of the phone's inbox.
    dropped = [item_id(*payloads[c["index"]]) for c in collapse if c["action"] == "duplicate"]
    dropped += [item_id("fact", f) for f in own]
    existing = existing_knowledge(vault)
    day = safe_name(observed_at[:10])
    if not surviving:
        verdicts, unreconciled = [], 0
    elif not existing:
        verdicts, unreconciled = [dict(index=i, action="new", matched_index=None, reason="No existing durable knowledge.")
                                  for i in range(len(surviving))], 0
    else:
        verdicts, unreconciled = reconcile(cfg, existing, surviving, day)

    counts = {kind: {"new": 0, "duplicate": 0, "refinement": 0, "conflict": 0, "written": 0,
                     "batch_duplicate": sum(1 for c in collapse if c["action"] == "duplicate"
                                            and candidates[c["index"]]["kind"] == kind[:-1])}
              for kind in ("facts", "decisions")}
    counts["unreconciled"] = unreconciled  # Hermes's answer was unusable; written as new
    counts["owner_facts"] = len(own)
    for verdict in verdicts:
        kind, item = payloads[survivors[verdict["index"]]]
        bucket = counts[kind + "s"]
        bucket[verdict["action"]] += 1
        eid = item_id(kind, item)
        if verdict["action"] == "duplicate":
            dropped.append(eid)
            continue
        matched = existing[verdict["matched_index"]] if verdict["matched_index"] is not None else None
        prefix = _annotation(verdict["action"], matched)
        when = item.get("observed_at") or observed_at
        if kind == "fact":
            path = vault / ENTITY_FOLDERS[item["entity_type"]] / f"{safe_name(item['entity_name'])}.md"
            body = item["fact"]
        else:
            path = vault / "Decisions" / f"{safe_name(when[:10])}.md"
            body = item["text"]
        bullet = f"{when} — {prefix}{body}"
        bucket["written"] += int(publish(path, bullet, eid, body))

    counts["tasks"] = 0
    tasks, open_tasks = extraction["tasks"], existing_tasks(vault)
    for t in tasks:  # validated in place, so the ledger (and the bridge's item record) carries it
        t["span"] = task_span(text, t["span"])
    clips = []
    task_verdicts = []
    bare = [TASK_META.sub("", t) for t in open_tasks]
    for i, t in enumerate(tasks):  # a near-identical open task needs no Hermes call
        match = near_duplicate(t["text"], bare)
        task_verdicts.append(None if match is None else dict(
            index=i, action="duplicate", existing_index=match, candidate_index=None, reason="Near-identical wording."))
    ask = [i for i, v in enumerate(task_verdicts) if v is None]
    shown = relevant([dict(text=t) for t in open_tasks], [dict(text=tasks[i]["text"]) for i in ask]) if ask else []
    if shown or len(ask) > 1:
        raw = chat(cfg, TASK_PROMPT, json.dumps({"existing_tasks": [dict(index=n, text=open_tasks[j]) for n, j in enumerate(shown)],
                                                 "candidates": [dict(index=n, text=tasks[i]["text"]) for n, i in enumerate(ask)]},
                                                ensure_ascii=False, indent=2))
        for n, v in enumerate(normalize_tasks(raw, len(ask), len(shown))):
            task_verdicts[ask[n]] = dict(
                v, index=ask[n], existing_index=shown[v["existing_index"]] if v["existing_index"] is not None else None,
                candidate_index=ask[v["candidate_index"]] if v["candidate_index"] is not None else None)
    for i in ask:
        task_verdicts[i] = task_verdicts[i] or dict(index=i, action="new", existing_index=None, candidate_index=None,
                                                    reason="nothing to compare")
    counts["task_duplicates"] = sum(v["action"] == "duplicate" for v in task_verdicts)
    for t, verdict in zip(tasks, task_verdicts):
        if verdict["action"] == "duplicate":
            dropped.append(event_id(shash, "task", t["owner"] or "", t["text"]))
            continue
        meta = []
        if t["owner"]:
            meta.append(f"owner: {t['owner']}")
        if t["due"]:
            meta.append(f"due: {t['due']}")
        suffix = f" ({'; '.join(meta)})" if meta else ""
        bullet = f"{t['text']}{suffix}"
        eid = event_id(shash, "task", t["owner"] or "", t["text"])
        counts["tasks"] += publish(vault / "Projects" / "_Tasks.md", bullet, eid, t['text'])
        if t["span"]:
            clips.append(dict(id=eid, start=t["span"]["start"], end=t["span"]["end"]))
    counts["ideas"] = sum(publish(vault / "Ideas" / f"{day}.md",
                                      i['text'],
                                      event_id(shash, "idea", day, i["text"]), i['text']) for i in extraction["ideas"])
    counts["daily"] = sum(publish(vault / "Daily" / f"{day}.md", t,
                                      event_id(shash, "daily", day, t), t) for t in extraction["daily_summary"])

    reconciliation = {"batch_collapse": {"candidates": candidates, "results": collapse},
                      "global": {"existing_items": existing, "surviving_candidates": surviving, "results": verdicts},
                      "tasks": {"existing_tasks": open_tasks, "results": task_verdicts}}
    write_json(vault / "System" / "Router" / "Reconciliation" / f"{shash}.json", reconciliation)
    # The ledger is written last: a crash before it replays the source, and markers dedupe items.
    write_json(ledger_path(vault, shash), dict(
        source_hash=shash, source_id=source_id, processed_at=datetime.now().astimezone().isoformat(),
        counts=counts, extraction=extraction, reconciliation=reconciliation, dropped=sorted(set(dropped))))
    # For the caller to cut audio clips of the tasks it published (Runtime.cut_task_clips).
    return dict(counts, task_clips=clips)


# --- Durable queue ----------------------------------------------------------------------------

class RouterQueue:
    """Published windows waiting for routing; independent of audio jobs so Hermes outages
    never block transcription. Failures back off and retry; text stays in the private data dir."""

    def __init__(self, path: Path):
        self.path = path
        path.parent.mkdir(parents=True, exist_ok=True)
        with self.connect() as db:
            db.executescript("""
                PRAGMA journal_mode=WAL;
                CREATE TABLE IF NOT EXISTS routes (
                    id TEXT PRIMARY KEY, job TEXT NOT NULL, text TEXT NOT NULL, observed_at TEXT NOT NULL,
                    state TEXT NOT NULL DEFAULT 'pending', attempts INTEGER NOT NULL DEFAULT 0,
                    next_attempt REAL NOT NULL DEFAULT 0, error TEXT, result TEXT,
                    created REAL NOT NULL, updated REAL NOT NULL);
            """)

    @contextmanager
    def connect(self):
        db = sqlite3.connect(self.path, timeout=10)
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA synchronous=FULL")
        try:
            with db:
                yield db
        finally:
            db.close()

    def enqueue(self, job: str, windows: list[dict], observed_at: str) -> int:
        now = time.time()
        with self.connect() as db:
            return sum(db.execute(
                "INSERT OR IGNORE INTO routes(id,job,text,observed_at,created,updated) VALUES(?,?,?,?,?,?)",
                (f"{job}-{w['id']}", job, w["final_transcript"], observed_at, now, now)).rowcount for w in windows)

    def claim(self):
        with self.connect() as db:
            row = db.execute("SELECT * FROM routes WHERE state='pending' AND next_attempt<=? ORDER BY created LIMIT 1",
                             (time.time(),)).fetchone()
            return dict(row) if row else None

    def done(self, key: str, result: dict):
        with self.connect() as db:
            db.execute("UPDATE routes SET state='done',error=NULL,result=?,updated=? WHERE id=?",
                       (json.dumps(result), time.time(), key))

    def fail(self, route_row: dict, error: str, max_attempts: int = 12, base_seconds: float = 60):
        """Back off 1, 4, 16, 64, 256 minutes, then every 6 hours: twelve attempts span about 42 hours,
        so a provider's daily usage limit (seen 2026-12-08: ~27 h) delays routing instead of losing it."""
        attempts = route_row["attempts"] + 1
        state = "failed" if attempts >= max_attempts else "pending"
        delay = min(base_seconds * 4 ** (attempts - 1), 6 * 3600)
        with self.connect() as db:
            db.execute("UPDATE routes SET state=?,attempts=?,next_attempt=?,error=?,updated=? WHERE id=?",
                       (state, attempts, time.time() + delay, error, time.time(), route_row["id"]))

    def pending_for(self, job: str) -> int:
        with self.connect() as db:
            return db.execute("SELECT count(*) FROM routes WHERE job=? AND state='pending'", (job,)).fetchone()[0]

    def retry_failed(self) -> int:
        with self.connect() as db:
            return db.execute("UPDATE routes SET state='pending',attempts=0,next_attempt=0,error=NULL "
                              "WHERE state='failed'").rowcount

    def snapshot(self) -> dict:
        with self.connect() as db:
            counts = {r["state"]: r["n"] for r in db.execute("SELECT state,count(*) n FROM routes GROUP BY state")}
            last = db.execute("SELECT error FROM routes WHERE error IS NOT NULL ORDER BY updated DESC LIMIT 1").fetchone()
        return {"pending": counts.get("pending", 0), "done": counts.get("done", 0),
                "failed": counts.get("failed", 0), "last_error": last["error"] if last else None}
