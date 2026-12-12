"""Periodic fact consolidation against synthetic vault notes and a fake server; Hermes is faked."""
from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from second_brain import consolidate as c
from second_brain import router as r
from second_brain.clarifications import Clarifications

NOTE = """# Alex

Curated prose the tidy-up must never touch.

## Notes
Other prose.

## Router Inbox
- 2026-10-02T09:00:00Z — Alex prefers oat milk in coffee. %% router:aaaaaaaaaaaaaaaa %%
- 2026-10-01T09:00:00Z — Alex likes oat milk in his coffee every single morning. %% router:bbbbbbbbbbbbbbbb %%
- Written by hand, no marker.
- 2026-10-03T09:00:00Z — [REFINEMENT of fact: x] Alex moved to Seattle. %% router:cccccccccccccccc %%
- 2026-10-04T09:00:00Z — Alex works at IMDb, which he has been doing for a while now. %% router:dddddddddddddddd %%
- 2026-10-05T09:00:00Z — Alex owns a dog named Who. %% router:eeeeeeeeeeeeeeee %%
"""


class FakeHermes:
    def __init__(self, answer):
        self.answer, self.calls = answer, []

    def __call__(self, cfg, system, user):
        assert system is c.PROMPT
        payload = json.loads(user)
        self.calls.append(payload)
        return self.answer(payload) if callable(self.answer) else self.answer


class FakeServer:
    def __init__(self, memories):
        self.memories, self.posted = memories, []

    def send(self, method, path, value=None):
        if method == "GET":
            assert path == "/v1/worker/memories?state=proposed"
            return {"memories": self.memories}
        self.posted += value["changes"]
        return {"results": [{"id": x["id"], "outcome": "applied"} for x in value["changes"]]}


def memory(mid, text, name="Alex", observed="2026-10-01", editable=True):
    return {"id": mid, "kind": "fact", "text": text, "entity_type": "person", "entity_name": name,
            "observed_at": observed, "revision": 1, "worker_editable": editable}


class PlanTests(unittest.TestCase):
    def test_answer_must_cover_every_fact_once_with_clean_text(self):
        ok = {"groups": [{"members": [1, 0], "text": "A"}, {"members": [2], "text": "B"}]}
        self.assertEqual(c.plan(3, ok), [{"members": [0, 1], "text": "A"}, {"members": [2], "text": "B"}])
        for bad in ({"groups": [{"members": [0, 1], "text": "A"}]},  # 2 missing
                    {"groups": [{"members": [0, 1], "text": "A"}, {"members": [1, 2], "text": "B"}]},  # 1 twice
                    {"groups": [{"members": [0, 1, 2, 3], "text": "A"}]},  # out of range
                    {"groups": [{"members": [0, 1, 2], "text": "hidden %% marker"}]},
                    {"groups": [{"members": [0, 1, 2], "text": "x" * 401}]},
                    {"groups": [{"members": [True, 1, 2], "text": "A"}]}, {"items": []}, []):
            self.assertIsNone(c.plan(3, bad), bad)
        self.assertEqual(c.plan(1, {"groups": [{"members": [0], "text": " two\nlines "}]})[0]["text"], "two lines")


class VaultTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.vault = self.root / "vault"
        self.note = self.vault / "People" / "Alex.md"
        self.note.parent.mkdir(parents=True)
        self.note.write_text(NOTE, encoding="utf-8")
        self.clarifications = Clarifications(self.root / "data", self.root / "review", self.vault)
        self.consolidator = c.Consolidator(self.root / "data", self.vault, self.clarifications)

    def run_with(self, hermes, budget=10, now=1_000_000.0):
        with patch.object(r, "chat", hermes):
            return self.consolidator.run({}, budget, now)

    def merge_oat_milk(self, payload):
        texts = [f["text"] for f in payload["facts"]]
        self.assertEqual(texts, ["Alex prefers oat milk in coffee.", "Alex likes oat milk in his coffee every single morning.",
                                 "Alex works at IMDb, which he has been doing for a while now.", "Alex owns a dog named Who."])
        return {"groups": [{"members": [0, 1], "text": "Alex takes oat milk in his coffee every morning."},
                           {"members": [2], "text": "Alex works at IMDb."}, {"members": [3], "text": texts[3]}]}

    def test_merges_restatements_keeps_every_marker_and_leaves_the_rest_alone(self):
        hermes = FakeHermes(self.merge_oat_milk)
        self.assertEqual(self.run_with(hermes), {"groups": 1, "calls": 1, "waiting": 0})
        text = self.note.read_text(encoding="utf-8")
        self.assertIn("- 2026-10-01T09:00:00Z — Alex takes oat milk in his coffee every morning. "
                      "%% router:aaaaaaaaaaaaaaaa %% %% router:bbbbbbbbbbbbbbbb %%\n", text)
        self.assertIn("- 2026-10-04T09:00:00Z — Alex works at IMDb. %% router:dddddddddddddddd %%\n", text)
        for kept in ("Curated prose the tidy-up must never touch.", "- Written by hand, no marker.",
                     "[REFINEMENT of fact: x] Alex moved to Seattle.", "- 2026-10-05T09:00:00Z — Alex owns a dog named Who.",
                     "## Notes\nOther prose.\n"):
            self.assertIn(kept, text)
        self.assertNotIn("every single morning", text)
        backups = list((self.vault / "System/Router/Consolidation").rglob("Alex.md"))
        self.assertEqual([b.read_text(encoding="utf-8") for b in backups], [NOTE])
        # A replayed router source finds its marker and appends nothing.
        self.assertFalse(r.append_item(self.note, "2026-10-01T09:00:00Z — again", "bbbbbbbbbbbbbbbb"))
        self.assertIn("Alex takes oat milk in his coffee every morning.", r.read_managed_items(self.note))

        # Unchanged since: no further Hermes call, even a day later.
        self.assertEqual(self.run_with(hermes, now=1_000_000.0 + 2 * c.REVISIT_SECONDS)["calls"], 0)
        self.assertEqual(len(hermes.calls), 1)

    def test_changed_note_waits_a_day_and_pending_clarifications_are_held(self):
        hermes = FakeHermes(self.merge_oat_milk)
        self.run_with(hermes)
        r.append_item(self.note, "2026-10-06T09:00:00Z — Alex has a dog called Who.", "ffffffffffffffff")
        r.append_item(self.note, "2026-10-06T09:00:00Z — Alex met Speaker 2 about the move.", "1111111111111111")
        self.clarifications.add("1111111111111111", self.note, "x", ["Who is Speaker 2?"], "context")
        self.assertEqual(self.run_with(hermes, now=1_000_000.0 + 60)["calls"], 0, "changed, but asked less than a day ago")
        later = FakeHermes(lambda p: {"groups": [{"members": [i], "text": f["text"]} for i, f in enumerate(p["facts"])]})
        self.run_with(later, now=1_000_000.0 + c.REVISIT_SECONDS)
        facts = [f["text"] for f in later.calls[0]["facts"]]
        self.assertIn("Alex has a dog called Who.", facts)
        self.assertNotIn("Alex met Speaker 2 about the move.", facts, "awaits its clarification verbatim")

    def test_unusable_answer_or_concurrent_edit_changes_nothing(self):
        self.run_with(FakeHermes({"groups": [{"members": [0], "text": "only one"}]}))
        self.assertEqual(self.note.read_text(encoding="utf-8"), NOTE)

        def edit_meanwhile(payload):
            self.note.write_text(NOTE + "- edited by hand\n", encoding="utf-8")
            return self.merge_oat_milk(payload)

        self.consolidator = c.Consolidator(self.root / "data2", self.vault, self.clarifications)
        self.run_with(FakeHermes(edit_meanwhile))
        self.assertEqual(self.note.read_text(encoding="utf-8"), NOTE + "- edited by hand\n")

    def test_hermes_failure_stops_the_pass(self):
        def down(cfg, system, user):
            raise ValueError("Hermes returned no JSON object")

        with self.assertRaises(ValueError):
            self.run_with(down)
        self.assertEqual(self.note.read_text(encoding="utf-8"), NOTE)


class MemoryTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        (self.root / "vault").mkdir()

    def test_inbox_duplicates_are_archived_into_the_earliest_and_people_edits_are_not_touched(self):
        server = FakeServer([memory("m2", "Alex likes oat milk", observed="2026-10-02"),
                             memory("m1", "Alex prefers oat milk in his coffee", observed="2026-10-01"),
                             memory("m3", "Alex lives in Seattle", observed="2026-10-03"),
                             memory("m4", "Edited by a person", editable=False),
                             memory("b1", "Bo is a lone fact", name="Bo")])
        hermes = FakeHermes(lambda p: {"groups": [{"members": [0, 1], "text": "Alex takes oat milk in his coffee."},
                                                  {"members": [2], "text": "Alex lives in Seattle"}]})
        consolidator = c.Consolidator(self.root / "data", self.root / "vault", server=server)
        with patch.object(r, "chat", hermes):
            self.assertEqual(consolidator.run({}, 10, 1_000_000.0), {"groups": 1, "calls": 1, "waiting": 0})
        self.assertEqual([f["text"] for f in hermes.calls[0]["facts"]],
                         ["Alex prefers oat milk in his coffee", "Alex likes oat milk", "Alex lives in Seattle"])
        self.assertEqual(server.posted, [{"id": "m1", "revision": 1, "text": "Alex takes oat milk in his coffee."},
                                         {"id": "m2", "revision": 1, "state": "archived"}])

        # The server now holds the result; the next pass sees nothing new to ask about.
        server.memories = [dict(memory("m1", "Alex takes oat milk in his coffee.", observed="2026-10-01"), revision=2),
                           memory("m3", "Alex lives in Seattle", observed="2026-10-03")]
        with patch.object(r, "chat", hermes):
            self.assertEqual(consolidator.run({}, 10, 1_000_000.0 + 2 * c.REVISIT_SECONDS)["calls"], 0)

    def test_inbox_facts_about_the_owner_are_archived_without_asking_hermes(self):
        server = FakeServer([memory("e1", "Eugene prefers customer-centric work", name="Eugene"),
                             memory("e2", "Eugene spent his career in support", name="Eugene"),
                             memory("e3", "Saved by a person", name="Eugene", editable=False),
                             memory("w1", "Eugene's wife teaches piano", name="Eugene's wife"),
                             memory("a1", "Alex lives in Seattle")])
        hermes = FakeHermes({"groups": []})
        consolidator = c.Consolidator(self.root / "data", self.root / "vault", server=server, owner="Eugene")
        with patch.object(r, "chat", hermes):
            self.assertEqual(consolidator.run({}, 10, 1_000_000.0), {"groups": 0, "calls": 0, "waiting": 0})
        self.assertEqual(server.posted, [{"id": "e1", "revision": 1, "state": "archived"},
                                         {"id": "e2", "revision": 1, "state": "archived"}])
        self.assertEqual(hermes.calls, [])

    def test_budget_takes_the_largest_groups_first(self):
        names = {"Big": 60, "Mid": 5, "Small": 2}
        server = FakeServer([memory(f"{n}{i}", f"{n} fact {i}", name=n) for n, k in names.items() for i in range(k)])
        hermes = FakeHermes(lambda p: {"groups": [{"members": [i], "text": f["text"]} for i, f in enumerate(p["facts"])]})
        consolidator = c.Consolidator(self.root / "data", self.root / "vault", server=server)
        with patch.object(r, "chat", hermes):
            self.assertEqual(consolidator.run({}, 2, 1_000_000.0), {"groups": 1, "calls": 2, "waiting": 2})
            self.assertEqual(consolidator.run({}, 2, 1_000_000.0 + 60), {"groups": 2, "calls": 2, "waiting": 0})
        self.assertEqual([len(x["facts"]) for x in hermes.calls], [50, 10, 5, 2])


if __name__ == "__main__":
    unittest.main()
