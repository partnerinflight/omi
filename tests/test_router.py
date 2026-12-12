"""Knowledge router: the regression cases of the standalone router (v4.1), plus the service wiring."""

from __future__ import annotations
import asyncio
import dataclasses
import http.server
import json
import tempfile
import threading
import unittest
import wave
from pathlib import Path
from unittest.mock import patch
from second_brain import router as r
from second_brain.io import write_json
from second_brain.runtime import Runtime
from tests.helpers import configuration, records, upload
from omi_local import upload_protocol as U

WHEN = "2026-09-08T08:00:00-07:00"


def decision(text, confidence=1.0):
    return dict(text=text, confidence=confidence, observed_at=WHEN)


def fact(name, text, entity_type="project"):
    return dict(entity_type=entity_type, entity_name=name, fact=text, confidence=0.99, observed_at=WHEN)


def managed(title, item):
    return (f"# {title}\n\nCurated prose the router must never touch.\n\n## Router Inbox\n"
            f"- 2026-09-01T10:00:00-07:00 — {item}  \n"
            "  Source: `old.txt` · `abc123def456` · confidence 0.99 <!-- router:1111111111111111 -->\n")


class FakeHermes:
    """Answers each router prompt; records which prompts were sent."""

    def __init__(self, extraction, collapse=None, verdicts=None, tasks=None):
        self.extraction, self.collapse, self.verdicts, self.tasks, self.calls = extraction, collapse, verdicts, tasks, []
        self.task_payload = None

    def __call__(self, cfg, system, user):
        if system is r.EXTRACT_PROMPT:
            self.calls.append("extract")
            return self.extraction
        payload = json.loads(user)
        if system is r.TASK_PROMPT:
            self.calls.append("tasks")
            self.task_payload = payload
            return self.tasks or {"items": [dict(index=c["index"], action="new", reason="new") for c in payload["candidates"]]}
        if system is r.COLLAPSE_PROMPT:
            self.calls.append("collapse")
            return self.collapse or {"items": [dict(index=c["index"], action="keep", reason="keep")
                                               for c in payload["candidates"]]}
        self.calls.append("global")
        return self.verdicts or {"items": [dict(index=c["index"], action="new", matched_index=None, reason="new")
                                           for c in payload["candidates"]]}


class RouteTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.vault = Path(tmp.name) / "vault"
        self.vault.mkdir()

    def route(self, hermes, existing=None, text="synthetic source", source="job-w0000"):
        for rel, content in (existing or {}).items():
            (self.vault / rel).parent.mkdir(parents=True, exist_ok=True)
            (self.vault / rel).write_text(content, encoding="utf-8")
        with patch.object(r, "chat", hermes):
            return r.route({}, self.vault, source, text, WHEN)

    def test_exact_duplicate_decision_is_not_written(self):
        existing = {"Decisions/2026-09-01.md": managed("2026-09-01", "Run heavy speech processing on the Threadripper.")}
        hermes = FakeHermes({"decisions": [decision("Run heavy speech processing on the Threadripper.")]},
                            verdicts={"items": [dict(index=0, action="duplicate", matched_index=0, reason="same")]})
        counts = self.route(hermes, existing)
        self.assertFalse((self.vault / "Decisions/2026-09-08.md").exists())
        self.assertEqual(counts["decisions"]["duplicate"], 1)

    def test_cross_category_paraphrase_is_suppressed(self):
        existing = {"Decisions/2026-09-01.md": managed("2026-09-01", "Run speech processing on the Threadripper.")}
        hermes = FakeHermes({"facts": [fact("Second Brain", "Speech processing runs on the Threadripper.")]},
                            verdicts={"items": [dict(index=0, action="duplicate", matched_index=0, reason="same")]})
        self.route(hermes, existing)
        self.assertFalse((self.vault / "Projects/Second Brain.md").exists())

    def test_refinement_and_conflict_are_appended_with_annotations_and_prose_kept(self):
        note = managed("Second Brain", "Speech runs on the Threadripper.")
        existing = {"Projects/Second Brain.md": note}
        hermes = FakeHermes(
            {"facts": [fact("Second Brain", "Speech runs on the Threadripper's GPU."),
                       fact("Second Brain", "Speech runs on the Raspberry Pi.")]},
            verdicts={"items": [dict(index=0, action="refinement", matched_index=0, reason="more specific"),
                                dict(index=1, action="conflict", matched_index=0, reason="contradicts")]})
        self.route(hermes, existing)
        text = (self.vault / "Projects/Second Brain.md").read_text(encoding="utf-8")
        self.assertTrue(text.startswith(note), "existing content, including human prose, is untouched")
        self.assertIn("[REFINEMENT of fact: Speech runs on the Threadripper.] Speech runs on the Threadripper's GPU.", text)
        self.assertIn("[CONFLICTS with fact: Speech runs on the Threadripper.] Speech runs on the Raspberry Pi.", text)

    def test_task_already_on_the_list_is_not_routed_again(self):
        todos = ("# ToDos\n\n## Tasks\n- [ ] Schedule therapy for Ethan. (owner: Eugene) %% router:aaaaaaaaaaaaaaaa %%\n"
                 "\n## Completed\n- [x] Book the dentist %% router:bbbbbbbbbbbbbbbb %%\n")
        hermes = FakeHermes(
            {"tasks": [dict(text="Find a therapist if Ethan's mother does not already have one ready.", owner="Eugene", due=None, confidence=0.9),
                       dict(text="Book the dentist", owner="Eugene", due=None, confidence=0.9),
                       dict(text="Call the clinic about Ethan's intake", owner="Eugene", due=None, confidence=0.9),
                       dict(text="Ring the clinic about Ethan's intake form", owner="Eugene", due=None, confidence=0.9)]},
            tasks={"items": [dict(index=0, action="duplicate", existing_index=0, candidate_index=None, reason="same"),
                             dict(index=1, action="new", existing_index=None, candidate_index=None, reason="recurs"),
                             dict(index=2, action="new", existing_index=None, candidate_index=None, reason="new"),
                             dict(index=3, action="duplicate", existing_index=None, candidate_index=2, reason="same")]})
        counts = self.route(hermes, {"ToDos/Tasks.md": todos})
        # Only open todos are compared: a done task that comes up again is a new commitment.
        self.assertEqual([t["text"] for t in hermes.task_payload["existing_tasks"]], ["Schedule therapy for Ethan. (owner: Eugene)"])
        inbox = (self.vault / "Projects/_Tasks.md").read_text(encoding="utf-8")
        self.assertNotIn("Find a therapist", inbox)
        self.assertNotIn("Ring the clinic", inbox)
        self.assertIn("Book the dentist", inbox)
        self.assertIn("Call the clinic about Ethan's intake", inbox)
        self.assertEqual((counts["tasks"], counts["task_duplicates"]), (2, 2))
        ledger = json.loads(next((self.vault / "System/Router/Ledger").glob("*.json")).read_text(encoding="utf-8"))
        self.assertEqual([v["action"] for v in ledger["reconciliation"]["tasks"]["results"]], ["duplicate", "new", "new", "duplicate"])

        # A task routed earlier but not promoted to the list yet is compared too.
        hermes = FakeHermes({"tasks": [dict(text="Phone the clinic re Ethan's intake", owner=None, due=None, confidence=0.9)]})
        self.route(hermes, text="later source", source="job-w0001")
        self.assertIn("Call the clinic about Ethan's intake (owner: Eugene)", [t["text"] for t in hermes.task_payload["existing_tasks"]])

    def test_large_knowledge_base_sends_only_related_items_and_maps_matches_back(self):
        # 2026-11: one prompt carried every existing item (~3,000) and every verdict came back
        # unusable, so each window's facts were written again. Only related items are sent now.
        filler = "\n".join(f"- 2026-09-01T10:00:00-07:00 — Unrelated topic number {n} about gardening zone {n}. %% router:{n:016x} %%"
                           for n in range(200))
        existing = {"Topics/Garden.md": f"# Garden\n\n## Router Inbox\n{filler}\n",
                    "Projects/TeamSync.md": "# TeamSync\n\n## Router Inbox\n"
                    "- 2026-09-08T08:00:00-07:00 — TeamSync ships its beta to five design partners. %% router:aaaaaaaaaaaaaaaa %%\n"}
        seen = {}

        def hermes(cfg, system, user):
            if system is r.EXTRACT_PROMPT:
                return {"facts": [fact("TeamSync", "The TeamSync beta goes to five design partners first.")]}
            payload = json.loads(user)
            seen["existing"] = [x["text"] for x in payload["existing_items"]]
            match = seen["existing"].index("TeamSync ships its beta to five design partners.")
            return {"items": [dict(index=0, action="duplicate", matched_index=match, reason="same")]}

        counts = self.route(hermes, existing)
        self.assertLessEqual(len(seen["existing"]), r.RECONCILE_LIMIT)
        self.assertIn("TeamSync ships its beta to five design partners.", seen["existing"])
        self.assertEqual(counts["facts"]["duplicate"], 1)
        self.assertNotIn("goes to five design partners first", (self.vault / "Projects/TeamSync.md").read_text(encoding="utf-8"))
        ledger = json.loads(next((self.vault / "System/Router/Ledger").glob("*.json")).read_text(encoding="utf-8"))
        eid = r.event_id(ledger["source_hash"], "fact", "project:TeamSync", "The TeamSync beta goes to five design partners first.")
        self.assertEqual(ledger["dropped"], [eid])
        self.assertEqual(ledger["reconciliation"]["global"]["results"][0]["matched_index"],
                         [x["text"] for x in ledger["reconciliation"]["global"]["existing_items"]].index(
                             "TeamSync ships its beta to five design partners."))

    def test_near_identical_wording_is_a_duplicate_without_asking_hermes(self):
        existing = {"People/Ethan.md": "# Ethan\n\n## Router Inbox\n"
                    "- 2026-09-08T08:00:00-07:00 — Ethan starts high school in September. %% router:aaaaaaaaaaaaaaaa %%\n"}
        hermes = FakeHermes({"facts": [fact("Ethan", "Ethan starts high school in September", "person")],
                             "tasks": [dict(text="Book the dentist for Ethan", owner="Eugene", due=None, confidence=0.9)]})
        counts = self.route(hermes, {**existing, "ToDos/Tasks.md":
                                     "## Tasks\n- [ ] Book the dentist for Ethan (owner: Eugene) %% router:bbbbbbbbbbbbbbbb %%\n"})
        self.assertEqual(hermes.calls, ["extract"])
        self.assertEqual((counts["facts"]["duplicate"], counts["task_duplicates"], counts["tasks"]), (1, 1, 0))
        self.assertEqual(len(json.loads(next((self.vault / "System/Router/Ledger").glob("*.json")).read_text(
            encoding="utf-8"))["dropped"]), 2)

    def test_unusable_reconciliation_answer_is_counted_and_written_as_new(self):
        existing = {"Projects/TeamSync.md": managed("TeamSync", "TeamSync uses Postgres.")}
        hermes = FakeHermes({"facts": [fact("TeamSync", "TeamSync deploys on Fridays.")]}, verdicts={"oops": []})
        counts = self.route(hermes, existing)
        self.assertEqual((counts["facts"]["new"], counts["unreconciled"]), (1, 1))

    def test_facts_about_the_owner_themself_are_not_kept(self):
        hermes = FakeHermes({"facts": [fact("Eugene", "Eugene prefers customer-centric work.", "person"),
                                       fact("eugene polonsky", "Eugene Polonsky has spent his career in support.", "person"),
                                       fact("Eugene's wife", "Eugene's wife teaches piano.", "person"),
                                       fact("Alex", "Alex moved to Seattle.", "person")]})
        seen = []
        with patch.object(r, "chat", lambda cfg, system, user: seen.append(user) or hermes(cfg, system, user)):
            counts = r.route({}, self.vault, "job-w0000", "synthetic source", WHEN, owner="Eugene")
        self.assertIn("OWNER: Eugene\n", seen[0])
        self.assertEqual((counts["owner_facts"], counts["facts"]["written"]), (2, 2))
        self.assertEqual(sorted(x.name for x in (self.vault / "People").glob("*.md")), ["Alex.md", "Eugene's wife.md"])
        ledger = json.loads(next((self.vault / "System/Router/Ledger").glob("*.json")).read_text(encoding="utf-8"))
        shash = r.source_hash("job-w0000", "synthetic source")
        self.assertEqual(set(ledger["dropped"]), {
            r.event_id(shash, "fact", "person:Eugene", "Eugene prefers customer-centric work."),
            r.event_id(shash, "fact", "person:eugene polonsky", "Eugene Polonsky has spent his career in support.")})
        self.assertEqual([r.is_owner("Eugene", n) for n in ("Eugene", " EUGENE ", "Eugene Polonsky", "Eugene's wife",
                                                              "Eugene and Diana", "Eugenet", "Alex", None)],
                         [True, True, True, False, False, False, False, False])
        self.assertFalse(r.is_owner("", "Eugene"))
        with patch.object(r, "chat", hermes):  # no owner configured: every fact stays, as before
            self.assertEqual(r.route({}, self.vault, "job-w0001", "another source", WHEN)["owner_facts"], 0)

    def test_task_span_is_checked_against_the_source_lines(self):
        text = ("[0.00-4.00] Speaker 1 (c:S0): Morning.\n"
                "[30.00-36.00] Speaker 1 (c:S0): The sync lost access, so the budget never went out.\n"
                "[40.00-44.00] Speaker 1 (c:S0): Can you send it?\n"
                "[44.00-50.00] Eugene (mic): Sure, I'll send it to Alex tomorrow.\n"
                "[50.00-125.00] Speaker 1 (c:S0): Great, and then a long tangent.")
        hermes = FakeHermes({"tasks": [
            dict(text="Send Alex the budget", owner="Eugene", due="tomorrow", confidence=0.9, span=[44.0, 50.0]),
            dict(text="Restore the sync's access", owner=None, due=None, confidence=0.9, span=[30, 50]),
            dict(text="Plan the tangent", owner=None, due=None, confidence=0.9, span=[50, 125]),
            dict(text="Invented time", owner=None, due=None, confidence=0.9, span=[300, 310]),
            dict(text="Backwards", owner=None, due=None, confidence=0.9, span=[14, 10]),
            dict(text="No span", owner=None, due=None, confidence=0.9, span=None),
            dict(text="Not numbers", owner=None, due=None, confidence=0.9, span=["14", True])]})
        result = self.route(hermes, text=text)
        eid = lambda t, owner="": r.event_id(r.source_hash("job-w0000", text), "task", owner, t)  # noqa: E731
        self.assertEqual(result["task_clips"], [
            # Widened to 20 s before the commitment, from a line's start, not the silence before it.
            dict(id=eid("Send Alex the budget", "Eugene"), start=30.0, end=50.0),
            dict(id=eid("Restore the sync's access"), start=30.0, end=50.0),
            dict(id=eid("Plan the tangent"), start=80.0, end=125.0)])  # capped at 45 s, keeping the end
        ledger = json.loads(next((self.vault / "System/Router/Ledger").glob("*.json")).read_text(encoding="utf-8"))
        self.assertEqual([t["span"] for t in ledger["extraction"]["tasks"]], [
            {"start": 30.0, "end": 50.0, "speaker": "Eugene"},  # not Speaker 1, whose line only ends there
            {"start": 30.0, "end": 50.0, "speaker": "Eugene"},  # whoever committed, not who raised it
            {"start": 80.0, "end": 125.0, "speaker": "Speaker 1"}, None, None, None, None])
        self.assertIsNone(r.task_span("untimed source text", [0, 5]))

    def test_malformed_task_verdicts_keep_every_task(self):
        todos = "# ToDos\n\n## Tasks\n- [ ] Schedule therapy for Ethan. %% router:aaaaaaaaaaaaaaaa %%\n"
        hermes = FakeHermes({"tasks": [dict(text="Renew the passport", owner=None, due=None, confidence=0.9),
                                       dict(text="Pay the water bill", owner=None, due=None, confidence=0.9)]},
                            tasks={"items": [dict(index=0, action="duplicate", existing_index=7, candidate_index=None),
                                             dict(index=1, action="duplicate", existing_index=None, candidate_index=1)]})
        counts = self.route(hermes, {"ToDos/Tasks.md": todos})
        self.assertEqual((counts["tasks"], counts["task_duplicates"]), (2, 0))

    def test_new_knowledge_lands_in_its_notes_with_a_ledger(self):
        hermes = FakeHermes({
            "facts": [fact("Daniel", "Daniel is allergic to shellfish.", "person")],
            "decisions": [decision("Launch DeepQuill at 39 dollars.")],
            "tasks": [dict(text="Book the dentist", owner="Eugene", due="Friday", confidence=0.9)],
            "ideas": [dict(text="Offer a family plan", confidence=0.7)],
            "daily_summary": ["Discussed DeepQuill pricing"],
        })
        counts = self.route(hermes)
        self.assertIn("Daniel is allergic to shellfish.", (self.vault / "People/Daniel.md").read_text(encoding="utf-8"))
        self.assertIn("Launch DeepQuill at 39 dollars.", (self.vault / "Decisions/2026-09-08.md").read_text(encoding="utf-8"))
        self.assertIn("Book the dentist (owner: Eugene; due: Friday)",
                      (self.vault / "Projects/_Tasks.md").read_text(encoding="utf-8"))
        self.assertIn("Offer a family plan", (self.vault / "Ideas/2026-09-08.md").read_text(encoding="utf-8"))
        self.assertIn("Discussed DeepQuill pricing", (self.vault / "Daily/2026-09-08.md").read_text(encoding="utf-8"))
        self.assertEqual((counts["facts"]["written"], counts["decisions"]["written"], counts["tasks"]), (1, 1, 1))
        ledger = json.loads(next((self.vault / "System/Router/Ledger").glob("*.json")).read_text(encoding="utf-8"))
        self.assertEqual(ledger["source_id"], "job-w0000")
        self.assertEqual(ledger["extraction"]["decisions"][0]["confidence"], 1.0)
        for folder in ("People", "Decisions", "Projects", "Ideas", "Daily"):
            for path in (self.vault / folder).glob("*.md"):
                note = path.read_text(encoding="utf-8")
                self.assertNotIn("Source:", note)
                self.assertNotIn("confidence", note)
                self.assertNotIn("  \n", note)
                self.assertIn("%% router:", note)
                self.assertNotIn("<!-- router:", note)
        self.assertEqual(hermes.calls, ["extract", "collapse"], "no existing knowledge: no reconciliation call")

    def test_batch_duplicates_collapse_to_one_item(self):
        hermes = FakeHermes(
            {"facts": [fact("Second Brain", "Speech runs on the Threadripper.")],
             "decisions": [decision("Run speech on the Threadripper.")]},
            collapse={"items": [dict(index=0, action="duplicate", duplicate_of=1, reason="later"),
                                dict(index=1, action="keep", reason="decision")]})
        counts = self.route(hermes)
        # An invalid duplicate target (pointing forward) is kept conservatively, as in v4.1.
        self.assertEqual((counts["facts"]["written"], counts["decisions"]["written"]), (1, 1))
        hermes = FakeHermes(
            {"decisions": [decision("Run speech on the Threadripper."), decision("Speech runs on the Threadripper.")]},
            collapse={"items": [dict(index=0, action="keep", reason="first"),
                                dict(index=1, action="duplicate", duplicate_of=0, reason="same")]})
        counts = self.route(hermes, source="job-w0001")
        self.assertEqual(counts["decisions"]["batch_duplicate"], 1)

    def test_same_source_is_routed_once_and_one_candidate_needs_no_collapse_call(self):
        hermes = FakeHermes({"decisions": [decision("Launch at 39 dollars.")]})
        self.route(hermes)
        self.assertEqual(hermes.calls, ["extract"])
        self.assertEqual(self.route(hermes), {"skipped": "already routed"})
        self.assertEqual(hermes.calls, ["extract"], "a routed source costs no further Hermes calls")

    def test_malformed_hermes_items_are_dropped_not_fatal(self):
        extraction = r.parse_extraction({
            "facts": [fact("A", "ok"), dict(entity_type="pet", entity_name="Rex", fact="x", confidence=1),
                      dict(entity_type="person", entity_name="", fact="x", confidence=1)],
            "decisions": [decision("ok"), dict(text="too sure", confidence=7), "not an object"],
            "tasks": "not a list",
            "daily_summary": ["fine", 3, "  "],
        })
        self.assertEqual([len(extraction[k]) for k in ("facts", "decisions", "tasks", "ideas")], [1, 1, 0, 0])
        self.assertEqual(extraction["daily_summary"], ["fine"])
        self.assertEqual(r.normalize_global({"items": [dict(index=0, action="duplicate", matched_index=9)]}, 1, 2)[0]["action"],
                         "new", "an out-of-range match is treated as new")

    def test_entity_names_cannot_escape_their_folder(self):
        hermes = FakeHermes({"facts": [fact("../../System/evil", "x")]})
        self.route(hermes)
        self.assertTrue((self.vault / "Projects/..-..-System-evil.md").exists())


class QueueTests(unittest.TestCase):
    def test_failures_back_off_then_stop_and_can_be_retried(self):
        with tempfile.TemporaryDirectory() as tmp:
            q = r.RouterQueue(Path(tmp) / "router.sqlite3")
            self.assertEqual(q.enqueue("job", [dict(id="w0000", final_transcript="text")], WHEN), 1)
            self.assertEqual(q.enqueue("job", [dict(id="w0000", final_transcript="text")], WHEN), 0, "idempotent")
            for attempt in range(12):
                with q.connect() as db:
                    db.execute("UPDATE routes SET next_attempt=0")
                item = q.claim()
                self.assertIsNotNone(item, attempt)
                q.fail(item, "URLError; see private service log")
            self.assertEqual(q.snapshot()["failed"], 1)
            self.assertIsNone(q.claim())
            self.assertEqual(q.retry_failed(), 1)
            self.assertEqual(q.claim()["id"], "job-w0000")


class FakeHermesServer(http.server.BaseHTTPRequestHandler):
    seen = []

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        system = body["messages"][0]["content"]
        FakeHermesServer.seen.append((self.headers.get("Authorization"), system[:40]))
        first = r.LINE.search(body["messages"][1]["content"])  # the source's first transcript line
        reply = ({"decisions": [decision("Launch the project next week.")],
                  "tasks": [dict(text="Book the launch room", owner=None, due=None, confidence=0.9,
                                 span=[float(first[1]), float(first[2])])]} if system == r.EXTRACT_PROMPT
                 else {"items": []})
        data = json.dumps({"choices": [{"message": {"content": json.dumps(reply)}}]}).encode()
        self.send_response(200)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def log_message(self, *args):
        pass


class PurgeTests(unittest.TestCase):
    def test_audio_waits_for_the_jobs_routes(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg = dataclasses.replace(configuration(root), no_hermes=False)
            (root / "hermes-key.txt").write_text("k")
            pipeline = json.loads(cfg.pipeline_config.read_text())
            pipeline.update(router_enabled=True, hermes_api_key_file=str(root / "hermes-key.txt"),
                            hermes_url="http://127.0.0.1:9/v1/chat/completions")
            write_json(cfg.pipeline_config, pipeline)
            runtime = Runtime(cfg)
            audio = cfg.incoming_dir / "rec.opus"
            audio.write_bytes(b"audio")
            job = runtime.queue.enqueue(audio, {"device": "d", "start_seq": 1, "first_utc": WHEN})
            runtime.router.enqueue(job, [{"id": "w0", "final_transcript": "t"}, {"id": "w1", "final_transcript": "t"}], WHEN)
            runtime.queue.complete(job, {})
            runtime.purge_audio_logged(job, str(audio))
            self.assertTrue(audio.exists())  # both windows still to route
            for n, window in enumerate(("w0", "w1")):
                runtime.router.done(f"{job}-{window}", {})
                runtime.after_route(job, [])
                self.assertEqual(audio.exists(), n == 0)  # deleted after the last one
            # Routing turned off: nothing will cut clips, so pending routes no longer hold audio.
            audio.write_bytes(b"audio")
            runtime.router.enqueue("other", [{"id": "w0", "final_transcript": "t"}], WHEN)
            later = runtime.queue.enqueue(audio, {"device": "d", "start_seq": 2, "first_utc": WHEN})
            runtime.router.enqueue(later, [{"id": "w0", "final_transcript": "t"}], WHEN)
            runtime.queue.complete(later, {})
            pipeline["router_enabled"] = False
            write_json(cfg.pipeline_config, pipeline)
            runtime.purge_audio_logged(later, str(audio))
            self.assertFalse(audio.exists())


class ServiceRoutingTests(unittest.IsolatedAsyncioTestCase):
    async def test_published_conversation_is_routed_into_the_vault(self):
        server = http.server.HTTPServer(("127.0.0.1", 0), FakeHermesServer)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg = dataclasses.replace(configuration(root), no_hermes=False)  # helpers default to no Hermes
            (root / "hermes-key.txt").write_text("gateway-secret")
            pipeline = json.loads(cfg.pipeline_config.read_text())
            pipeline.update(router_enabled=True, hermes_api_key_file=str(root / "hermes-key.txt"),
                            hermes_url=f"http://127.0.0.1:{server.server_port}/v1/chat/completions")
            write_json(cfg.pipeline_config, pipeline)
            runtime = Runtime(cfg)
            task = asyncio.create_task(runtime.run())
            try:
                for _ in range(100):
                    if runtime.server and runtime.server._server:
                        break
                    await asyncio.sleep(0.01)
                # Task clips are cut only for a configured bridge; set after start so no export loop runs.
                runtime.cfg = dataclasses.replace(cfg, bridge_url="https://brain.example.invalid")
                self.assertEqual(await upload(runtime.server.bound_port, records(count=250)), U.MSG_BYE)
                for _ in range(600):
                    if runtime.router.snapshot()["done"]:
                        break
                    await asyncio.sleep(0.05)
                self.assertEqual(runtime.router.snapshot()["done"], 1, runtime.router.snapshot())
                decisions = list((cfg.vault_path / "Decisions").glob("*.md"))
                self.assertEqual(len(decisions), 1)
                self.assertIn("Launch the project next week.", decisions[0].read_text(encoding="utf-8"))
                self.assertEqual(FakeHermesServer.seen[0][0], "Bearer gateway-secret")
                # The task's clip is cut from the recording before its audio is deleted.
                [job] = runtime.queue.completed()
                for _ in range(100):  # cut just after the route is marked done; the worker or the router deletes the audio
                    if list((cfg.data_dir / "task-clips").glob("*.wav")) and not Path(job["audio"]).exists():
                        break
                    await asyncio.sleep(0.05)
                [clip] = (cfg.data_dir / "task-clips").glob("*.wav")
                with wave.open(str(clip)) as f:
                    self.assertEqual((f.getnchannels(), f.getframerate()), (1, 16000))
                    self.assertGreater(f.getnframes(), 16000)
                self.assertFalse(Path(job["audio"]).exists())
                runtime.status()
                status = json.loads(cfg.status_file.read_text())
                self.assertEqual((status["router"]["enabled"], status["router"]["done"]), (True, 1))
            finally:
                runtime.stop.set()
                await asyncio.wait_for(task, 10)


if __name__ == "__main__":
    unittest.main()
