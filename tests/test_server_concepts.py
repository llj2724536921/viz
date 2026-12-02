import json
import sqlite3
import tempfile
import threading
import unittest
import urllib.error
import urllib.parse
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch

import concepts
import server


class ConceptApiTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.data_patch = patch("store.DATA_DIR", self.root / "sidecar")
        self.data_patch.start()
        self.project = {"id": "demo", "root": str(self.root), "db": str(self.root / "graph.db")}
        con = sqlite3.connect(self.project["db"])
        try:
            con.execute(
                "CREATE TABLE nodes(id TEXT,kind TEXT,name TEXT,file_path TEXT,"
                "start_line INTEGER,end_line INTEGER)"
            )
            con.execute(
                "INSERT INTO nodes VALUES('node-1','function','handler','src/api.py',10,20)"
            )
            con.commit()
        finally:
            con.close()
        self.lookup = patch("server.store.get_project", return_value=self.project)
        self.lookup.start()
        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), server.Handler)
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.thread.start()
        self.base = f"http://127.0.0.1:{self.httpd.server_port}"

    def tearDown(self):
        self.httpd.shutdown()
        self.httpd.server_close()
        self.thread.join(timeout=2)
        self.lookup.stop()
        self.data_patch.stop()
        self.temp.cleanup()

    def _request(self, method, path, body=None):
        data = json.dumps(body).encode("utf-8") if body is not None else None
        request = urllib.request.Request(
            self.base + path, data=data,
            headers={"Content-Type": "application/json"}, method=method,
        )
        try:
            with urllib.request.urlopen(request) as response:
                return response.status, json.loads(response.read().decode("utf-8"))
        except urllib.error.HTTPError as error:
            with error:
                return error.code, json.loads(error.read().decode("utf-8"))

    def test_meta_exposes_server_build_and_routeable_capabilities(self):
        status, response = self._request("GET", "/api/meta")
        self.assertEqual(status, 200)
        self.assertGreater(response["boot_time"], 0)
        self.assertGreater(response["server_mtime"], 0)
        self.assertTrue(response["python"])
        self.assertEqual(len(response["capabilities"]), 30)
        self.assertIn("chat-memory", response["capabilities"])
        self.assertIn("chat-memory-clear", response["capabilities"])
        for action in response["capabilities"]:
            self.assertIsNotNone(
                server.API_ACTION_RE.fullmatch(f"/api/projects/demo/{action}")
            )

    def test_unknown_api_includes_restart_diagnostic(self):
        status, response = self._request(
            "GET", "/api/projects/demo/not-a-real-action"
        )
        self.assertEqual(status, 404)
        self.assertEqual(response["error"], "not found")
        self.assertEqual(response["path"], "/api/projects/demo/not-a-real-action")
        self.assertIn("重启服务", response["detail"])
        self.assertGreater(response["boot_time"], 0)
        self.assertGreater(response["pid"], 0)

    def test_flow_annotate_endpoint_uses_requested_graph_and_returns_warning(self):
        skeleton = {"root": {"id": "node-1"}, "nodes": [{"id": "node-1"}]}
        result = {"error": "RuntimeError: model unavailable"}
        with patch("server.store.has_codegraph", return_value=True), \
             patch("server.flow.build_flow", return_value=skeleton) as build_flow, \
             patch("server.llm.annotate_graph", return_value=result) as annotate:
            status, response = self._request("POST", "/api/projects/demo/flow-annotate", {
                "node": "node-1", "view_kind": "flow", "depth": 2,
            })
        self.assertEqual(status, 200)
        self.assertTrue(response["ok"])
        self.assertEqual(response["warning"], result["error"])
        self.assertEqual(build_flow.call_args.kwargs["node_id"], "node-1")
        self.assertEqual(annotate.call_args.args[2:4], ("flow", 2))

    def test_knowledge_map_returns_empty_graph_without_annotations(self):
        status, response = self._request("GET", "/api/projects/demo/knowledge-map")
        self.assertEqual(status, 200)
        self.assertTrue(response["ok"])
        self.assertEqual(response["graph"]["nodes"], [])
        self.assertEqual(response["graph"]["stats"]["concepts"], 0)

    def test_concepts_list_and_missing_concept_detail(self):
        concepts.rebuild("demo")
        status, response = self._request("GET", "/api/projects/demo/concepts?limit=5")
        self.assertEqual(status, 200)
        self.assertEqual(response["total"], 0)
        status, response = self._request(
            "GET", "/api/projects/demo/concept?id=" + urllib.parse.quote("missing")
        )
        self.assertEqual(status, 404)
        self.assertFalse(response["ok"])

    def test_knowledge_requires_node_id(self):
        status, response = self._request("GET", "/api/projects/demo/knowledge")
        self.assertEqual(status, 400)
        self.assertIn("node", response["error"])

    def test_impact_endpoint_parses_seed_and_bounds_depth(self):
        result = {"seeds": [{"id": "node-1"}], "direct": [], "risk": {"level": "low"}}
        with patch("server.store.has_codegraph", return_value=True), \
             patch("server.impact.impact", return_value=result) as analyze:
            status, response = self._request(
                "GET", "/api/projects/demo/impact?node=node-1&nodes=node-2,node-3&depth=99"
            )
        self.assertEqual(status, 200)
        self.assertEqual(response["result"], result)
        self.assertEqual(analyze.call_args.args[3], ["node-1", "node-2", "node-3"])
        self.assertEqual(analyze.call_args.kwargs["depth"], 6)

    def test_learning_path_parses_mode_and_returns_path(self):
        result = {"mode": "concept", "stages": [], "next": None, "stats": {}}
        with patch("server.learning.learning_path", return_value=result) as build:
            status, response = self._request(
                "GET", "/api/projects/demo/learning-path?" + urllib.parse.urlencode({
                    "mode": "concept", "category": "基础", "limit": 20,
                })
            )
        self.assertEqual(status, 200)
        self.assertEqual(response["mode"], "concept")
        self.assertEqual(build.call_args.args[0], "demo")
        self.assertEqual(build.call_args.kwargs, {
            "category": "基础", "limit": 20, "mode": "concept",
        })

    def test_learn_unit_list_bounds_and_filters(self):
        result = {"total": 1, "offset": 4, "limit": 30, "items": [{"id": "lu1"}]}
        with patch("server.learn_units.list_units", return_value=result) as build:
            status, response = self._request(
                "GET", "/api/projects/demo/learn-units?limit=9999&offset=4&kind=function&q=load"
            )
        self.assertEqual(status, 200)
        self.assertEqual(response["items"], result["items"])
        self.assertEqual(build.call_args.kwargs["limit"], 1000)
        self.assertEqual(build.call_args.kwargs["offset"], 4)
        self.assertEqual(build.call_args.kwargs["kind"], "function")
        self.assertEqual(build.call_args.kwargs["q"], "load")

    def test_learn_build_returns_stats_and_learn_unit_returns_404_for_missing(self):
        stats = {"units": 12, "symbols": 12, "routes": 0}
        with patch("server.learn_units.build", return_value=stats) as build:
            status, response = self._request(
                "POST", "/api/projects/demo/learn-build", {"force": True}
            )
        self.assertEqual(status, 200)
        self.assertEqual(response["stats"], stats)
        build.assert_called_once_with("demo", self.project, force=True, kinds=None)
        with patch("server.learn_units.unit_detail", return_value=None):
            status, response = self._request("GET", "/api/projects/demo/learn-unit?id=missing")
        self.assertEqual(status, 404)

    def test_learn_retell_scores_persists_without_returning_user_text(self):
        unit = {"id": "lu1", "steps": [], "role": "loads user",
                "outputs": {"summary": "returns user"}, "side_effects": []}
        result = {"score": 100.0, "pass": True, "hints": []}
        with patch("server.learn_units.unit_detail", return_value=unit), \
             patch("server.learn_units.retell_score", return_value=result) as score, \
             patch("server.learn_units.retell_record", return_value={"unit_id": "lu1"}) as record:
            status, response = self._request("POST", "/api/projects/demo/learn-retell", {
                "unit_id": "lu1", "text": "my private explanation",
            })
        self.assertEqual(status, 200)
        self.assertEqual(response["result"], result)
        self.assertNotIn("my private explanation", json.dumps(response))
        score.assert_called_once_with(unit, "my private explanation")
        record.assert_called_once_with("demo", "lu1", "my private explanation", result)

    def test_learn_bank_list_build_health_and_question_actions(self):
        listed = {"total": 1, "items": [{"id": "lq1"}], "limit": 20, "offset": 0}
        with patch("server.learn_bank.list_questions", return_value=listed) as list_questions:
            status, response = self._request(
                "GET", "/api/projects/demo/learn-bank?limit=20&qtype=role&unit_id=lu1"
            )
        self.assertEqual(status, 200)
        self.assertEqual(response["items"], listed["items"])
        self.assertEqual(list_questions.call_args.kwargs, {
            "unit_id": "lu1", "qtype": "role", "difficulty": None,
            "limit": 20, "offset": 0,
        })

        built = {"total": 4, "units": 2, "by_type": {"role": 2}}
        with patch("server.learn_bank.build", return_value=built) as build:
            status, response = self._request("POST", "/api/projects/demo/learn-bank-build", {})
        self.assertEqual(status, 200)
        self.assertEqual(response["stats"], built)
        self.assertEqual(build.call_args.args, ("demo",))
        self.assertFalse(build.call_args.kwargs["force"])
        self.assertIsNone(build.call_args.kwargs["unit_ids"])
        self.assertTrue(callable(build.call_args.kwargs["on_progress"]))

        health = {"bank": {"total": 4}, "by_type": []}
        question = {"id": "lq1", "qtype": "role"}
        with patch("server.learn_bank.health", return_value=health), \
             patch("server.learn_bank.question", return_value=question):
            status, response = self._request("GET", "/api/projects/demo/learn-bank-health")
            self.assertEqual(response["health"], health)
            status, response = self._request("GET", "/api/projects/demo/learn-bank-q?id=lq1")
        self.assertEqual(status, 200)
        self.assertEqual(response["question"], question)

    def test_learn_session_answer_wrongbook_and_practice_actions(self):
        started = {"session_id": "ls1", "state": "active", "plan": [], "stats": {}, "resumed": False}
        with patch("server.learn_session.start_session", return_value=started) as start:
            status, response = self._request("POST", "/api/projects/demo/learn-session", {
                "n": 5, "mode": "mixed", "seed": 3, "qtypes": ["role"],
            })
        self.assertEqual(status, 200)
        self.assertEqual(response["session_id"], "ls1")
        self.assertEqual(start.call_args.kwargs["qtypes"], ["role"])

        answer = {"correct": False, "expected": 1, "analysis": [], "wrong_book": {}, "progress": {}}
        with patch("server.learn_session.answer", return_value=answer) as grade:
            status, response = self._request("POST", "/api/projects/demo/learn-answer", {
                "session_id": "ls1", "question_id": "q1", "occurrence": 1, "picked": 0,
            })
        self.assertEqual(status, 200)
        self.assertEqual(response["correct"], False)
        self.assertEqual(grade.call_args.args, ("demo", "ls1", "q1"))

        session = {"session_id": "ls1", "state": "active", "plan": [], "progress": {}}
        wrong = {"summary": {"active": 1}, "items": [], "total": 1}
        stats = {"sessions": 1, "answered": 1}
        with patch("server.learn_session.get_session", return_value=session), \
             patch("server.learn_session.wrongbook", return_value=wrong), \
             patch("server.learn_session.practice_stats", return_value=stats):
            status, response = self._request("GET", "/api/projects/demo/learn-session-get?session_id=ls1")
            self.assertEqual(response["plan"], [])
            status, response = self._request("GET", "/api/projects/demo/learn-wrongbook?status=active")
            self.assertEqual(response["summary"], wrong["summary"])
            status, response = self._request("GET", "/api/projects/demo/learn-practice-stats")
        self.assertEqual(status, 200)
        self.assertEqual(response["stats"], stats)

    def test_learn_wrongbook_reset_requires_scope(self):
        with patch("server.learn_session.reset_wrongbook", side_effect=ValueError("必须指定")):
            status, response = self._request(
                "POST", "/api/projects/demo/learn-wrongbook-reset", {}
            )
        self.assertEqual(status, 400)
        self.assertIn("必须指定", response["error"])

    def test_change_ledger_actions_ingest_list_detail_and_stats(self):
        ingested = {"set_id": "working:abc", "units": 2, "files": 1}
        with patch("server.changeledger.ingest", return_value=ingested) as ingest, \
             patch("server.sessionlog.ingest", return_value={
                 "sessions": 0, "skipped": 0, "errors": 0,
             }), \
             patch("server.sessionlog.attribute_change", return_value={
                 "units": 0, "ai": 0, "human": 0, "mixed": 0, "unknown": 0,
             }):
            status, response = self._request(
                "POST", "/api/projects/demo/ledger-ingest",
                {"scope": "working", "ref": None},
            )
        self.assertEqual(status, 200)
        self.assertEqual(response["set_id"], ingested["set_id"])
        self.assertEqual(response["result"]["set_id"], ingested["set_id"])
        ingest.assert_called_once_with("demo", self.project, scope="working", ref=None)

        changes = {"total": 1, "items": [{"id": "change-1", "change_set_id": "working:abc"}]}
        stats = {
            "units": 1, "files": 1, "sets": [], "set_count": 1,
            "behavior_units": 1, "last_ingested": 2,
        }
        with patch("server.changeledger.list_changes", return_value=changes) as listing, \
             patch("server.changeledger.get_change", return_value=changes["items"][0]), \
             patch("server.changeledger.stats", return_value=stats), \
             patch("server.sessionlog.attribution_for_set", return_value={}):
            status, response = self._request(
                "GET", "/api/projects/demo/ledger-changes?set_id=working%3Aabc&limit=5"
            )
            self.assertEqual(response["items"], changes["items"])
            self.assertEqual(listing.call_args.kwargs["set_id"], "working:abc")
            status, response = self._request(
                "GET", "/api/projects/demo/ledger-change?id=change-1"
            )
            self.assertEqual(response["change"]["id"], changes["items"][0]["id"])
            self.assertIsNone(response["change"]["attribution"])
            status, response = self._request(
                "GET", "/api/projects/demo/ledger-stats?set_id=working%3Aabc"
            )
        self.assertEqual(status, 200)
        self.assertEqual(response["stats"], {
            "sets": 1, "units": 1, "behavior_units": 1, "last_ingested": 2,
        })
        self.assertEqual(response["sets"], [])

    def test_change_storyline_and_brief_api_stay_local(self):
        story = {"scope": "change", "scope_id": "working:abc", "tier": "30s",
                 "summary": "local facts", "sentences": [], "evidence": []}
        card = {"tier": "30s", "markdown": "template card", "generated_by": "template"}
        with patch("server.storyline.build_change", return_value=story) as build, \
             patch("server.brief.render_change", return_value=card) as render:
            status, response = self._request(
                "GET", "/api/projects/demo/ledger-storyline?change=working%3Aabc&tier=30s"
            )
            self.assertEqual(response["storyline"], story)
            status, response = self._request(
                "GET", "/api/projects/demo/ledger-brief?change=working%3Aabc&tier=30s&polish=1"
            )
        self.assertEqual(status, 200)
        self.assertEqual(response["brief"]["generated_by"], "template")
        self.assertEqual(response["generated_by"], "template")
        self.assertIn("未调用外部模型", response["brief"]["polish_skipped"])
        build.assert_called_with("demo", self.project, "working:abc", tier="30s")
        render.assert_called_once()

    def test_change_quiz_hides_answers_and_export_returns_markdown(self):
        question = {"id": "q1", "kind": "risk", "options": ["1", "2"],
                    "answer": 0, "explain": "local explanation"}
        generated = {"set_id": "working:abc", "seed": 1, "count": 1,
                     "questions": [dict(question)]}
        exported = {"subject": "change", "markdown": "# local report",
                    "meta": {"files": 1}}
        with patch("server.ledger_quiz.build_quiz", return_value=generated), \
             patch("server.ledger_quiz.grade", return_value={
                 "correct": True, "progress": {"answered": 1},
             }) as grade, \
             patch("server.ledger_quiz.progress", return_value={"answered": 1}), \
             patch("server.ledgerdoc.build", return_value=exported), \
             patch("server.ledgerdoc.filename", return_value="change.md"):
            status, response = self._request(
                "GET", "/api/projects/demo/ledger-quiz?set=working%3Aabc&count=1"
            )
            self.assertNotIn("answer", response["questions"][0])
            self.assertNotIn("explain", response["questions"][0])
            status, graded = self._request(
                "POST", "/api/projects/demo/ledger-quiz-grade",
                {"set_id": "working:abc", "question_id": "q1", "picked": 0},
            )
            self.assertTrue(graded["correct"])
            grade.assert_called_once_with("demo", "working:abc", "q1", 0)
            status, response = self._request(
                "GET", "/api/projects/demo/ledger-export?id=working%3Aabc&brief=1&quiz=1"
            )
        self.assertEqual(status, 200)
        self.assertEqual(response["filename"], "change.md")
        self.assertEqual(response["markdown"], exported["markdown"])

    def test_change_verify_requires_post_and_persists_result_contract(self):
        result = {
            "scope": "change", "scope_id": "working:abc", "affected_tests": [],
            "traversed": 1, "coverage": {}, "ran": False, "passed": 0, "failed": 0,
            "errors": 0, "skipped": 0, "duration": 0.0, "stdout": "", "stderr": "",
            "status": "not_run", "note": "static only",
        }
        with patch("server.ledger_verify.verify", return_value=result) as verify_run, \
             patch("server.ledger_verify.last_run", return_value=result):
            status, response = self._request(
                "POST", "/api/projects/demo/ledger-verify",
                {"scope": "change", "scope_id": "working:abc", "run": False},
            )
            self.assertEqual(response["result"], result)
            verify_run.assert_called_once()
            status, response = self._request(
                "GET", "/api/projects/demo/ledger-verify?scope=change&scope_id=working%3Aabc"
            )
        self.assertEqual(status, 200)
        self.assertEqual(response["result"], result)

    def test_git_hooks_and_branch_api(self):
        hook_status = {"is_repo": True, "hooks_dir": ".git/hooks",
                       "installed": [], "missing": ["post-commit"]}
        branches = {"is_repo": True, "current": "main", "branches": [], "dirty": False}
        with patch("server.githook.status", return_value=hook_status), \
             patch("server.autosync.status", return_value={"pending": 0}), \
             patch("server.githook.install", return_value=hook_status) as install, \
             patch("server.githook.branches", return_value=branches):
            status, response = self._request("GET", "/api/projects/demo/git-hook")
            self.assertEqual(response["installed"], [])
            status, response = self._request(
                "POST", "/api/projects/demo/git-hook", {"do": "install"}
            )
            self.assertEqual(status, 200)
            install.assert_called_once_with(self.project["root"], "demo")
            status, response = self._request("GET", "/api/projects/demo/git-branches")
        self.assertEqual(status, 200)
        self.assertEqual(response["current"], "main")

    def test_branch_checkout_rejects_busy_job_or_spawns_reindex(self):
        result = {"ok": True, "current": "feature", "sha": "abc",
                  "changed_files": [], "status": "indexing"}
        with patch("server.githook.checkout", return_value=result) as checkout, \
             patch("server._spawn") as spawn, \
             patch("server._job_lock") as job_lock:
            job_lock.return_value.locked.return_value = False
            status, response = self._request(
                "POST", "/api/projects/demo/git-checkout", {"branch": "feature"}
            )
        self.assertEqual(status, 200)
        self.assertEqual(response["current"], "feature")
        checkout.assert_called_once_with(
            self.project["root"], "feature", allow_dirty=False
        )
        spawn.assert_called_once()

        with patch("server._job_lock") as job_lock:
            job_lock.return_value.locked.return_value = True
            status, response = self._request(
                "POST", "/api/projects/demo/git-checkout", {"branch": "feature"}
            )
        self.assertEqual(status, 409)

    def test_ledger_queue_status_and_consume(self):
        with patch("server.autosync.status", return_value={"pending": 2}), \
             patch("server.autosync.consume", return_value={
                 "consumed": 1, "results": [{"status": "consumed"}],
             }) as consume:
            status, response = self._request("GET", "/api/projects/demo/ledger-queue")
            self.assertEqual(response["queue"]["pending"], 2)
            status, response = self._request(
                "POST", "/api/projects/demo/ledger-consume", {"limit": 1}
            )
        self.assertEqual(status, 200)
        self.assertEqual(response["consumed"], 1)
        self.assertEqual(consume.call_args.args[0], "demo")

    def test_ledger_node_endpoint_requires_identifier_and_returns_symbol_history(self):
        status, response = self._request("GET", "/api/projects/demo/ledger-node")
        self.assertEqual(status, 400)
        self.assertFalse(response["ok"])

        history = {
            "node_id": None, "stable_key": "src/api.py|function|handler",
            "items": [{"id": "change-1", "change_type": "callgraph"}],
            "change_types": ["callgraph"],
        }
        with patch("server.changeledger.node_history", return_value=history) as lookup:
            status, response = self._request(
                "GET", "/api/projects/demo/ledger-node?" + urllib.parse.urlencode({
                    "key": history["stable_key"], "limit": 9999,
                })
            )
        self.assertEqual(status, 200)
        self.assertEqual(response["items"], history["items"])
        self.assertEqual(lookup.call_args.kwargs["limit"], 500)

    def test_ledger_agents_api_reports_capabilities_and_ingests_on_post(self):
        availability = {"claude": {"available": False, "root": "local"}}
        summary = {"sessions": 2, "edits": 3, "files": 2,
                   "first": 1, "last": 2, "models": ["local"]}
        timeline = [{"session_id": "claude:s1", "rel_path": "src/a.py"}]
        with patch("server.agents.available", return_value=availability), \
             patch("server.sessionlog.sessions_summary", return_value=summary), \
             patch("server.sessionlog.timeline", return_value=timeline), \
             patch("server.sessionlog.session_detail", return_value=None), \
             patch("server.sessionlog.ingest", return_value={
                 "sessions": 1, "skipped": 0, "errors": 0, "summary": summary,
             }) as ingest:
            status, response = self._request("GET", "/api/projects/demo/ledger-agents")
            self.assertEqual(response["available"], availability)
            self.assertEqual(response["timeline"], timeline)
            status, posted = self._request(
                "POST", "/api/projects/demo/ledger-agents", {"limit": 4}
            )
        self.assertEqual(status, 200)
        self.assertEqual(posted["sessions"], 1)
        self.assertEqual(ingest.call_args.kwargs["max_files"], 4)

    def test_ledger_evidence_returns_stable_evidence_from_recent_changes(self):
        stats = {"sets": [{"id": "working:abc"}]}
        evidence = {"id": "Eabcdef", "type": "diff", "title": "local diff",
                    "content": {"delta": "change"}, "refs": ["unit-1"]}
        story = {"evidence": [evidence]}
        with patch("server.changeledger.stats", return_value=stats), \
             patch("server.storyline.build_change", return_value=story):
            status, response = self._request(
                "GET", "/api/projects/demo/ledger-evidence?id=Eabcdef"
            )
        self.assertEqual(status, 200)
        self.assertEqual(response["evidence"], evidence)

    def test_ledger_session_timeline_and_attribute_endpoints(self):
        sessions = {"sessions": 2, "edits": 3, "files": 2,
                    "first": 1, "last": 2, "models": ["local"]}
        session = {"session": {"id": "claude:s1"}, "turns": [], "edits": []}
        timeline = [{"type": "commit", "id": "commit:abc"}]
        with patch("server.sessionlog.sessions_summary", return_value=sessions), \
             patch("server.sessionlog.session_detail", return_value=session) as detail, \
             patch("server.sessionlog.timeline_events", return_value=timeline) as events:
            status, response = self._request(
                "GET", "/api/projects/demo/ledger-session?id=s1&limit=20"
            )
            self.assertEqual(response["session"], session["session"])
            detail.assert_called_once_with("demo", "s1", 20)
            status, response = self._request(
                "GET", "/api/projects/demo/ledger-timeline?limit=5000"
            )
        self.assertEqual(response["items"], timeline)
        events.assert_called_once_with("demo", 1000)
        with patch("server.sessionlog.sessions_summary", return_value=sessions), \
             patch("server.sessionlog.ingest", return_value={"summary": sessions}), \
             patch("server.sessionlog.attribute_all", return_value=[{
                 "set_id": "working:a", "units": 2, "ai": 1,
                 "human": 0, "mixed": 1, "unknown": 0,
             }]), \
             patch("server.sessionlog.attribution_summary", return_value={
                 "ai": 1, "human": 0, "mixed": 1, "unknown": 0,
             }):
            status, response = self._request(
                "POST", "/api/projects/demo/ledger-attribute", {"limit": 1}
            )
        self.assertEqual(status, 200)
        self.assertEqual(response["result"]["attribution"]["units"], 2)

    def test_quiz_and_review_grade_api_validate_and_forward_payloads(self):
        quiz = {"count": 1, "questions": [{"id": "q1"}], "seed": 7}
        with patch("server.learning.build_quiz", return_value=quiz) as build:
            status, response = self._request("POST", "/api/projects/demo/quiz", {
                "count": 1, "types": ["define"], "seed": 7, "only": ["http"],
            })
        self.assertEqual(status, 200)
        self.assertEqual(response["questions"], quiz["questions"])
        self.assertEqual(build.call_args.kwargs["types"], ["define"])
        self.assertEqual(build.call_args.kwargs["only"], ["http"])

        grade_state = {"concept_id": "http", "status": "learning", "last_grade": 4}
        with patch("server.learning.review_grade", return_value=grade_state) as grade:
            status, response = self._request("POST", "/api/projects/demo/review-grade", {
                "concept": "http", "grade": 4,
            })
        self.assertEqual(status, 200)
        self.assertEqual(response["state"], grade_state)
        self.assertEqual(grade.call_args.args, ("demo", "http", 4))

        status, response = self._request("POST", "/api/projects/demo/review-grade", {
            "concept": "http", "grade": 3.5,
        })
        self.assertEqual(status, 400)
        self.assertIn("grade", response["error"])

    def test_review_queue_and_history_api(self):
        queue = {"due": [], "upcoming": [], "stats": {"total": 0}}
        with patch("server.learning.review_queue", return_value=queue) as review, \
             patch("server.learning.review_history", return_value=[]) as history:
            status, response = self._request(
                "GET", "/api/projects/demo/review?" + urllib.parse.urlencode({
                    "limit": 8, "include_new": 0, "category": "基础",
                })
            )
            self.assertEqual(status, 200)
            self.assertEqual(response["stats"], queue["stats"])
            self.assertEqual(review.call_args.kwargs, {
                "limit": 8, "include_new": False, "category": "基础",
            })
            status, response = self._request("GET", "/api/projects/demo/review-history?limit=12")
        self.assertEqual(status, 200)
        self.assertEqual(response["history"], [])
        self.assertEqual(history.call_args.args, ("demo", 12))

    def test_api_table_endpoint_bounds_limit_and_forwards_parameter_flag(self):
        table = {"items": [], "markdown": "| Method | Path |", "stats": {"routes": 0, "groups": 0}}
        with patch("server.store.has_codegraph", return_value=True), \
             patch("server.topics.api_table", return_value=table) as build:
            status, response = self._request(
                "GET", "/api/projects/demo/api-table?limit=5000&with_params=true"
            )
        self.assertEqual(status, 200)
        self.assertEqual(response["table"], table)
        self.assertEqual(build.call_args.kwargs, {"limit": 1000, "with_params": True})

    def test_architecture_endpoint_bounds_limit(self):
        result = {"layers": [], "flows": [], "external": [], "components": [],
                  "datastores": [], "mermaid": "flowchart LR", "stats": {}}
        with patch("server.store.has_codegraph", return_value=True), \
             patch("server.topics.architecture", return_value=result) as build:
            status, response = self._request(
                "GET", "/api/projects/demo/architecture?limit=9000"
            )
        self.assertEqual(status, 200)
        self.assertEqual(response["architecture"], result)
        self.assertEqual(build.call_args.kwargs, {"limit": 2000})

    def test_er_endpoint_bounds_limit_and_returns_diagram_contract(self):
        result = {"entities": [], "relationships": [], "mermaid": "erDiagram",
                  "stats": {"entities": 0, "relationships": 0, "fields": 0}}
        with patch("server.store.has_codegraph", return_value=True), \
             patch("server.topics.er_diagram", return_value=result) as build:
            status, response = self._request("GET", "/api/projects/demo/er?limit=9000")
        self.assertEqual(status, 200)
        self.assertEqual(response["er"], result)
        build.assert_called_once_with(self.project, limit=600)

    def test_config_switches_endpoint_returns_config_contract(self):
        config = {"switches": [], "env_reads": [], "stats": {
            "config_files": 0, "switches": 0, "bools": 0, "secrets": 0, "env_keys": 0,
        }}
        with patch("server.store.has_codegraph", return_value=True), \
             patch("server.topics.config_switches", return_value=config) as build:
            status, response = self._request(
                "GET", "/api/projects/demo/config-switches"
            )
        self.assertEqual(status, 200)
        self.assertEqual(response["config"], config)
        build.assert_called_once_with(self.project)

    def test_faq_and_manual_endpoints_pass_project_and_selected_sections(self):
        faq = {"items": [{"q": "Where?", "a": "Static evidence.", "refs": []}]}
        manual = {"markdown": "# Demo", "sections": [], "meta": {"detail": "compact"},
                  "filename": "Demo.md"}
        with patch("server.store.has_codegraph", return_value=True), \
             patch("server.topics.faq", return_value=faq) as build_faq, \
             patch("server.topics.manual", return_value=manual) as build_manual:
            status, response = self._request("GET", "/api/projects/demo/faq")
            self.assertEqual(status, 200)
            self.assertEqual(response["faq"], faq)
            build_faq.assert_called_once_with("demo", self.project)
            status, response = self._request(
                "GET", "/api/projects/demo/manual?" + urllib.parse.urlencode({
                    "sections": "api,overview", "detail": "compact",
                })
            )
        self.assertEqual(status, 200)
        self.assertEqual(response["manual"], manual)
        self.assertEqual(build_manual.call_args.args, ("demo", self.project))
        self.assertEqual(build_manual.call_args.kwargs, {
            "sections": "api,overview", "detail": "compact",
        })

    def test_middlewares_endpoint_returns_group_contract(self):
        result = {"groups": [], "stats": {"names": 0, "active": 0, "commented": 0}}
        with patch("server.store.has_codegraph", return_value=True), \
             patch("server.topics.middlewares", return_value=result) as build:
            status, response = self._request("GET", "/api/projects/demo/middlewares")
        self.assertEqual(status, 200)
        self.assertEqual(response["middleware"], result)
        build.assert_called_once_with(self.project)

    def test_git_archaeology_endpoint_does_not_require_codegraph_and_bounds_commits(self):
        result = {"is_repo": True, "total_commits": 1, "recent": []}
        with patch("server.topics.git_archaeology", return_value=result) as build:
            status, response = self._request(
                "GET", "/api/projects/demo/git-archaeology?max_commits=5000"
            )
        self.assertEqual(status, 200)
        self.assertEqual(response["archaeology"], result)
        build.assert_called_once_with(self.project, 2000)

    def test_git_file_history_endpoint_decodes_file_and_forwards_options(self):
        result = {"file": "src/main.py", "commits": [], "stats": {}, "ai": {}}
        with patch("server.topics.git_file_history", return_value=result) as build:
            status, response = self._request(
                "GET", "/api/projects/demo/git-file-history?" + urllib.parse.urlencode({
                    "file": "src/main.py", "max_commits": 10, "explain": "true", "force": "1",
                })
            )
        self.assertEqual(status, 200)
        self.assertEqual(response["history"], result)
        build.assert_called_once_with(
            self.project, "src/main.py", max_commits=10, explain=True, force=True,
        )

    def test_git_commit_and_file_diff_endpoints_forward_parameters(self):
        commit = {"sha": "abc123", "files": []}
        diff = {"file": "src/main.py", "rows": []}
        with patch("server.topics.git_commit", return_value=commit) as build_commit, \
             patch("server.topics.git_file_diff", return_value=diff) as build_diff:
            status, response = self._request("GET", "/api/projects/demo/git-commit?sha=abc123")
            self.assertEqual(status, 200)
            self.assertEqual(response["commit"], commit)
            build_commit.assert_called_once_with(self.project, "abc123")
            status, response = self._request(
                "GET", "/api/projects/demo/git-file-diff?" + urllib.parse.urlencode({
                    "sha": "abc123", "file": "src/main.py", "old_path": "src/app.py",
                })
            )
        self.assertEqual(status, 200)
        self.assertEqual(response["diff"], diff)
        build_diff.assert_called_once_with(
            self.project, "abc123", "src/main.py", old_path="src/app.py",
        )


if __name__ == "__main__":
    unittest.main()
