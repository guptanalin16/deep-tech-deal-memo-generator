import json
import os
import unittest
from datetime import datetime, timedelta, timezone
from threading import Thread
from types import SimpleNamespace
from unittest.mock import patch

from requests import RequestException

with patch.dict(os.environ, ANTHROPIC_API_KEY="offline"):
    import app


def reply(text):
    return SimpleNamespace(content=[SimpleNamespace(text=text)], stop_reason="end_turn")


class InlineThread(Thread):
    """Run just the application worker synchronously during tests."""

    def start(self):
        self.run()


class MemoTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.dict(app.jobs, clear=True))
        self.alice = app.app.test_client()
        self.bob = app.app.test_client()
        self.create = self.enterContext(patch.object(app.client.messages, "create"))
        self.create.return_value = reply('{"executive_summary":"Synthetic memo"}')
        self.airtable = self.enterContext(patch.object(app, "req"))
        self.airtable.get.return_value.json.return_value = {"records": []}
        self.enterContext(patch.object(app, "AIRTABLE_TOKEN", "offline"))
        self.enterContext(patch.object(app, "Thread", InlineThread))

    def submit(self, client, **options):
        response = client.post("/run", json={"company": "Example", **options})
        self.assertEqual(response.status_code, 200)
        return {"job_id": response.json["job_id"]}

    def replay_last_write(self):
        payload = self.airtable.post.call_args.kwargs["json"]
        self.airtable.get.return_value.json.return_value = payload
        self.create.reset_mock()
        return payload["records"][0]["fields"]

    def test_invalid_requests_never_start_work(self):
        invalid = [
            [], {}, {"company": None}, {"company": "  "},
            {"company": "Example", "extra_info": None},
            {"company": "Example", "sector": "Unknown"},
            {"company": "Example", "sector": []},
            {"company": "Example", "research_mode": "unknown"},
            {"company": "Example", "force_refresh": "false"},
        ]
        for payload in invalid:
            with self.subTest(payload=payload):
                response = self.alice.post("/run", json=payload)
                self.assertEqual(response.status_code, 400)
                self.assertIn("error", response.json)
        self.assertFalse(app.jobs)
        self.create.assert_not_called()
        self.airtable.get.assert_not_called()

    def test_only_owner_can_read_results_and_events(self):
        job = self.submit(self.alice, extra_info="Private notes")
        self.submit(self.bob, company="Other")
        for endpoint in ("/status", "/stream"):
            with self.subTest(endpoint=endpoint):
                self.assertEqual(self.bob.get(endpoint, query_string=job).status_code, 404)
                self.assertEqual(self.alice.get(endpoint).status_code, 404)
        stream = self.alice.get("/stream", query_string=job)
        self.assertIn(b'"complete"', stream.data)
        self.assertIn(b"Example", stream.data)

    def test_later_job_does_not_replace_earlier_result(self):
        first = self.submit(self.alice, company="First")
        second = self.submit(self.alice, company="Second")
        self.assertEqual(self.alice.get("/status", query_string=first).json["company"], "First")
        self.assertNotEqual(first, second)

    def test_slot_reserved_before_worker_starts(self):
        with patch.object(InlineThread, "start", autospec=True) as start:
            job = self.submit(self.alice)
            rejected = self.bob.post("/run", json={"company": "Other"})
            start.assert_called_once()
        start.call_args.args[0].run()
        self.assertEqual(rejected.status_code, 409)
        self.assertNotIn("job_id", rejected.json)
        self.assertEqual(self.bob.get("/status", query_string=job).status_code, 404)
        self.submit(self.bob)

    @patch.object(app, "MAX_JOBS", 1)
    def test_failed_start_preserves_previous_job_and_releases_slot(self):
        previous = self.submit(self.alice)
        with patch.object(InlineThread, "start", side_effect=RuntimeError):
            failed = self.bob.post("/run", json={"company": "Other"})
        self.assertEqual(failed.status_code, 503)
        self.assertEqual(self.alice.get("/status", query_string=previous).status_code, 200)
        self.submit(self.bob)
        self.assertEqual(self.alice.get("/status", query_string=previous).status_code, 404)

    def test_worker_failure_releases_slot(self):
        self.create.side_effect = RuntimeError("internal detail")
        with self.assertLogs(app.app.logger, level="ERROR"):
            job = self.submit(self.alice)
        response = self.alice.get("/status", query_string=job)
        self.assertEqual(response.json["status"], "error")
        self.assertNotIn(b"internal detail", response.data)
        self.create.side_effect = None
        self.submit(self.bob)

    def test_personalized_results_never_use_shared_cache(self):
        for refresh in (False, True):
            self.submit(self.alice, extra_info="Private notes", force_refresh=refresh)
        self.airtable.get.assert_not_called()
        self.airtable.post.assert_not_called()

    def test_equivalent_automatic_research_is_reused(self):
        self.submit(self.alice)
        self.replay_last_write()
        job = self.submit(self.bob, company="  EXAMPLE  ")
        result = self.bob.get("/status", query_string=job).json
        self.assertTrue(result["from_cache"])
        self.assertEqual(result["sections"]["executive_summary"], "Synthetic memo")
        self.create.assert_not_called()

    def test_query_filters_by_escaped_company_sector_and_mode(self):
        self.submit(self.alice, company='  A "Quoted" Company  ',
                    sector="Space Tech", research_mode="standard")
        params = self.airtable.get.call_args.kwargs["params"]
        self.assertEqual(
            params["filterByFormula"],
            r'AND(LOWER({Company})="a \"quoted\" company", LOWER({Sector})="space tech", {ResearchMode}="standard")',
        )

    def test_mismatched_company_or_sector_is_a_cache_miss(self):
        for options in ({"company": "Other"}, {"sector": "Space Tech"}):
            with self.subTest(options=options):
                self.submit(self.alice, force_refresh=True)
                self.replay_last_write()
                job = self.submit(self.bob, **options)
                result = self.bob.get("/status", query_string=job).json
                self.assertFalse(result["from_cache"])
                self.assertEqual(self.create.call_count, 2)

    def test_fast_result_cannot_satisfy_deep_research(self):
        self.submit(self.alice, research_mode="haiku")
        self.replay_last_write()
        job = self.submit(self.bob, research_mode="sonnet")
        result = self.bob.get("/status", query_string=job).json
        self.assertFalse(result["from_cache"])
        self.assertIn("sonnet", self.create.call_args_list[0].kwargs["model"])

    def test_legacy_memo_with_unknown_origin_is_ignored(self):
        self.submit(self.alice)
        fields = self.replay_last_write()
        fields["ResultJSON"] = json.dumps({"executive_summary": "Private legacy memo"})
        job = self.submit(self.bob)
        result = self.bob.get("/status", query_string=job).json
        self.assertEqual(result["sections"]["executive_summary"], "Synthetic memo")
        self.assertFalse(result["from_cache"])

    def test_expired_result_is_regenerated(self):
        self.submit(self.alice)
        fields = self.replay_last_write()
        fields["Timestamp"] = (datetime.now(timezone.utc) - timedelta(weeks=9)).isoformat()
        self.submit(self.bob)
        self.assertEqual(self.create.call_count, 2)

    def test_refresh_skips_lookup_and_saves_new_result(self):
        self.submit(self.alice, force_refresh=True)
        self.airtable.get.assert_not_called()
        self.airtable.post.assert_called_once()

    @patch.object(app, "AIRTABLE_TOKEN", "")
    def test_disabled_cache_skips_airtable(self):
        job = self.submit(self.alice)
        result = self.alice.get("/status", query_string=job).json
        self.assertEqual(result["status"], "done")
        self.airtable.get.assert_not_called()
        self.airtable.post.assert_not_called()

    def test_failed_cache_write_preserves_memo_without_claiming_success(self):
        self.airtable.post.side_effect = RequestException("offline")
        job = self.submit(self.alice)
        result = self.alice.get("/status", query_string=job).json
        self.assertEqual(result["status"], "done")
        self.assertFalse(any("Result cached" in entry["msg"] for entry in result["log"]))
