import base64
from datetime import date, datetime, timedelta
import io
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from scripts import dsh_weekly
from scripts import run_scheduled_weekly as weekly
from scripts import weekly_tc
from scripts.weekly_tc import tc_rows, update_tc


WEEK = date(2026, 11, 9)
TC_BASE = (
    "assessment_date,value_usd_per_dmt,change_usd_per_dmt,source_url,source_note\n"
    "2026-11-06,-247.35,0.33,https://www.metal.com/copper/201910240001,SMM baseline\n"
)
POINT = {
    "assessment_date": "2026-11-13",
    "value_usd_per_dmt": "-241.75",
    "source_url": "https://www.metal.com/copper/201910240001",
    "source_note": "SMM verified observation",
}


class ScheduledWeeklyTest(unittest.TestCase):
    def test_state_write_retries_a_windows_file_sharing_conflict(self):
        conflict = PermissionError("Status file in use")
        conflict.winerror = 5
        with patch.object(weekly, "atomic_write_json", side_effect=[conflict, None]) as write, \
                patch.object(weekly, "sleep") as sleep:
            weekly.write_state(Path("state.json"), {"status": "running"})
        self.assertEqual(write.call_count, 2)
        sleep.assert_called_once_with(0.25)

    def test_run_git_network_retries_transient_tls_proxy_and_timeout(self):
        tls_error = RuntimeError(
            "git exited with code 128: fatal: unable to access "
            "'https://github.com/zheminlin266/Copper_Gold_Silver_Info.git/': "
            "schannel: failed to receive handshake, SSL/TLS connection failed"
        )
        proxy_error = RuntimeError(
            "git exited with code 128: fatal: unable to access: Received HTTP code 502 from proxy after CONNECT"
        )
        calls = []
        heartbeats = []
        log = io.StringIO()

        def fake_git(*args):
            calls.append(args)
            if len(calls) == 1:
                raise tls_error
            if len(calls) == 2:
                raise TimeoutError("git exceeded 120.0s")
            if len(calls) == 3:
                raise proxy_error
            return "ok"

        with patch.object(weekly, "sleep") as sleep:
            result = weekly.run_git_network(
                fake_git, "fetch", "origin", "refs/heads/main:refs/remotes/origin/main",
                log=log, heartbeat=heartbeats.append,
            )
        self.assertEqual(result, "ok")
        self.assertEqual(len(calls), 4)
        self.assertEqual([c.args[0] for c in sleep.call_args_list], [2, 4, 8])
        self.assertEqual(len(heartbeats), 3)
        self.assertIn("Transient git fetch failure", log.getvalue())

    def test_run_git_network_fails_fast_on_non_transient_errors(self):
        for message in (
            "git exited with code 128: fatal: Authentication failed",
            "git exited with code 1: ! [rejected] HEAD -> main (non-fast-forward)",
            "git exited with code 128: The requested URL returned error: 403",
        ):
            calls = []

            def fake_git(*args):
                calls.append(args)
                raise RuntimeError(message)

            with patch.object(weekly, "sleep") as sleep, self.assertRaises(RuntimeError):
                weekly.run_git_network(fake_git, "push", "origin", "HEAD:refs/heads/main")
            self.assertEqual(len(calls), 1)
            sleep.assert_not_called()

    def test_verify_publication_waits_for_pre_push_sha_retries_per_call_and_caches_immutable_sha(self):
        report = json.loads((weekly.ROOT / "data/weekly/2026-11-09.json").read_text(encoding="utf-8"))
        base_sha = "1" * 40
        new_sha = "2" * 40
        report_b64 = base64.b64encode(json.dumps(report).encode("utf-8")).decode("ascii")
        tc_b64 = base64.b64encode(TC_BASE.encode("utf-8")).decode("ascii")
        counts = {"commits": 0, "report": 0, "tc": 0, "runs": 0}

        def fake_execute(arguments, log, **kwargs):
            endpoint = arguments[-1]
            if endpoint.endswith("/commits/main"):
                counts["commits"] += 1
                if counts["commits"] == 1:
                    return json.dumps({"sha": base_sha})
                if counts["commits"] == 2:
                    return "truncated-json"
                return json.dumps({"sha": new_sha})
            if f"contents/data/weekly/2026-11-09.json?ref={new_sha}" in endpoint:
                counts["report"] += 1
                if counts["report"] == 1:
                    raise weekly.Pending("Transient GitHub API failure: EOF")
                return json.dumps({"content": report_b64})
            if f"contents/{weekly.TC_PATH}?ref={new_sha}" in endpoint:
                counts["tc"] += 1
                return json.dumps({"content": tc_b64})
            if "actions/workflows/validate.yml/runs" in endpoint:
                self.assertIn("per_page=100", endpoint)
                counts["runs"] += 1
                if counts["runs"] == 1:
                    return json.dumps({"workflow_runs": [{
                        "head_sha": new_sha, "head_branch": "main", "event": "push",
                        "run_number": 1, "status": "in_progress", "conclusion": None,
                    }]})
                return json.dumps({"workflow_runs": [{
                    "head_sha": new_sha, "head_branch": "main", "event": "push",
                    "run_number": 1, "status": "completed", "conclusion": "success",
                }]})
            raise AssertionError(f"Unexpected endpoint: {endpoint}")

        with TemporaryDirectory() as temp:
            root = Path(temp)
            (root / "data/weekly").mkdir(parents=True)
            (root / "data/2026-11-08.json").write_text("{}", encoding="utf-8")
            (root / "data/weekly/2026-11-09.json").write_text(json.dumps(report), encoding="utf-8")
            (root / weekly.TC_PATH).write_text(TC_BASE, encoding="utf-8")
            log = io.StringIO()
            with patch.object(weekly, "ROOT", root), \
                    patch.object(weekly, "execute", side_effect=fake_execute), \
                    patch.object(weekly, "verify_pages"), \
                    patch.object(weekly, "sleep") as sleeping:
                sha = weekly.verify_publication(
                    report, log, heartbeat=lambda _: None, env={},
                    poll_timeout=600, pre_push_sha=base_sha,
                )
            self.assertEqual(sha, new_sha)
            # report content failed once (per-call retry=2s), succeeded on call 2, and was cached across the CI poll.
            self.assertEqual(counts["report"], 2)
            self.assertEqual(counts["tc"], 1)
            self.assertEqual(counts["runs"], 2)
            # Outer wait for pre_push_sha (15s), per-call retry on truncated commits JSON (2s),
            # per-call retry on report EOF (2s), outer wait for in_progress CI (30s).
            self.assertEqual([c.args[0] for c in sleeping.call_args_list], [15, 2, 2, 30])

    def test_window_for_monday_start_catchup_and_year_boundary(self):
        for now, expected in [
            ("2026-11-15T23:59:59+00:00", "2026-11-02"),
            ("2026-11-16T00:00:00+00:00", "2026-11-09"),
            ("2026-11-17T17:00:00+08:00", "2026-11-09"),
            ("2027-01-04T08:00:00+08:00", "2026-12-28"),
        ]:
            self.assertEqual(str(weekly.week_for_run(datetime.fromisoformat(now))), expected)

    def test_append_only_tc_is_idempotent_and_uses_actual_assessment_date(self):
        point = {**POINT, "assessment_date": "2026-11-12"}
        text, status = update_tc(TC_BASE, point, WEEK)
        self.assertEqual(status, "updated")
        self.assertTrue(text.startswith(TC_BASE))
        self.assertEqual(tc_rows(text)[-1]["assessment_date"], "2026-11-12")
        self.assertEqual(tc_rows(text)[-1]["change_usd_per_dmt"], "5.60")
        self.assertEqual(update_tc(text, point, WEEK), (text, "existing"))
        self.assertEqual(update_tc(TC_BASE, None, WEEK), (TC_BASE, "unavailable"))
        with self.assertRaisesRegex(ValueError, "conflicts"):
            update_tc(text, {**point, "value_usd_per_dmt": "-242.00"}, WEEK)
        with self.assertRaisesRegex(ValueError, "outside"):
            update_tc(TC_BASE, POINT, date(2026, 11, 16))

    def test_fetch_smm_weekly_tc_existing_found_fallback_missing_and_conflict(self):
        # Already in CSV: no network call needed.
        called = []
        existing_csv, _ = update_tc(TC_BASE, POINT, WEEK)
        result = weekly_tc.fetch_smm_weekly_tc(
            WEEK, tc_csv_text=existing_csv, fetcher=lambda url: called.append(url),
        )
        self.assertEqual(result["status"], "existing")
        self.assertIsNone(result["tc"])
        self.assertEqual(called, [])

        # Both history and product API agree.
        def agree_fetcher(url):
            if "get_mixen_history_prices" in url:
                return {"code": 0, "data": [{
                    "ProductID": 201910240001, "Average": -241.75, "Vchange": 5.6,
                    "unit": "$/dmt", "RenewDate": "2026-11-13", "is_mixed": 0,
                }]}
            return {"code": 0, "data": {"productInfo": {
                "productId": "201910240001", "productName": "SMM Copper Concentrate Index (Weekly)",
                "latestPrice": {"metalsPrice": {
                    "productId": "201910240001", "average": -241.75, "vchange": 5.6,
                    "renewDate": "2026-11-13", "unit": "$/dmt", "isMixed": 0,
                }},
            }}}

        found = weekly_tc.fetch_smm_weekly_tc(WEEK, tc_csv_text=TC_BASE, fetcher=agree_fetcher)
        self.assertEqual(found["status"], "found")
        self.assertTrue(found["cross_checked_product_api"])
        self.assertEqual(found["calculated_change_usd_per_dmt"], "5.60")
        self.assertEqual(found["tc"]["value_usd_per_dmt"], "-241.75")

        # History fails, product API provides fallback.
        def product_only(url):
            if "get_mixen_history_prices" in url:
                raise RuntimeError("temporary outage")
            return agree_fetcher(url)

        fallback = weekly_tc.fetch_smm_weekly_tc(WEEK, tc_csv_text=TC_BASE, fetcher=product_only)
        self.assertEqual(fallback["status"], "found")
        self.assertIn("get_product_info", fallback["tc"]["source_url"])

        # History and product disagree -> conflict.
        def conflict_fetcher(url):
            payload = agree_fetcher(url)
            if "get_product_info" in url:
                payload["data"]["productInfo"]["latestPrice"]["metalsPrice"]["average"] = -240.00
            return payload

        conflict = weekly_tc.fetch_smm_weekly_tc(WEEK, tc_csv_text=TC_BASE, fetcher=conflict_fetcher)
        self.assertEqual(conflict["status"], "conflict")
        self.assertIsNone(conflict["tc"])

        # Mixed-only row is rejected -> missing.
        def mixed_only(url):
            if "get_mixen_history_prices" in url:
                return {"code": 0, "data": [{
                    "ProductID": 201910240001, "Average": -241.75, "Vchange": 5.6,
                    "unit": "$/dmt", "RenewDate": "2026-11-13", "is_mixed": 1,
                }]}
            return {"code": 0, "data": {"productInfo": {"productId": "201910240001", "latestPrice": {}}}}

        missing = weekly_tc.fetch_smm_weekly_tc(WEEK, tc_csv_text=TC_BASE, fetcher=mixed_only)
        self.assertEqual(missing["status"], "missing")
        self.assertIsNone(missing["tc"])

    def test_prepare_retry_preserves_timestamp_and_does_not_duplicate_tc(self):
        report = json.loads((weekly.ROOT / "data/weekly/2026-11-09.json").read_text(encoding="utf-8"))
        draft = {"report": report, "tc": POINT, "tc_note": "SMM checked"}
        with TemporaryDirectory() as temp:
            root = Path(temp)
            tc_path = root / weekly.TC_PATH
            tc_path.parent.mkdir()
            tc_path.write_text(TC_BASE, encoding="utf-8")
            target_dir = root / "data/weekly"
            target_dir.mkdir()
            target = target_dir / "2026-11-09.json"
            first_run = root / "first"
            second_run = root / "second"
            first_run.mkdir()
            second_run.mkdir()
            with patch.object(weekly, "ROOT", root):
                first, status = weekly.prepare_report(draft, target, WEEK, lambda _: None, first_run)
                self.assertEqual(status, "updated")
                second, status = weekly.prepare_report(draft, target, WEEK, lambda _: None, second_run)
                self.assertEqual(status, "existing")
            self.assertEqual(first, second)
            self.assertEqual(len(tc_rows(tc_path.read_text(encoding="utf-8"))), 2)

    def test_dsh_weekly_lease_takeover_already_verified_and_idempotent_draft(self):
        report = json.loads((weekly.ROOT / "data/weekly/2026-11-09.json").read_text(encoding="utf-8"))
        report.pop("generated_at", None)
        draft = {"report": report, "tc": POINT, "tc_note": "SMM verified"}
        base_sha = "a" * 40

        with TemporaryDirectory() as temp:
            root = Path(temp)
            (root / "data/weekly").mkdir(parents=True)
            (root / weekly.TC_PATH).write_text(TC_BASE, encoding="utf-8")
            (root / weekly.WEEKLY_PROMPT).write_text("# Weekly prompt\n", encoding="utf-8")
            ls_tree_result = {"present": False}

            def fake_execute(arguments, log, **kwargs):
                if arguments[0] == "git" and arguments[1] == "ls-tree":
                    return "data/weekly/2026-11-09.json" if ls_tree_result["present"] else ""
                return ""

            with patch.object(weekly, "ROOT", root), \
                    patch.object(weekly, "sync_checkout", return_value=base_sha), \
                    patch.object(weekly, "require_clean_scope"), \
                    patch.object(weekly, "execute", side_effect=fake_execute):
                first = dsh_weekly.prepare(WEEK, lease_minutes=35, owner="primary")
                self.assertEqual(first["action"], "research")
                self.assertIn("lease_expires_at", first)

                # Second concurrent prepare sees active lease and does not duplicate research.
                blocked = dsh_weekly.prepare(WEEK, lease_minutes=35, owner="fallback")
                self.assertEqual(blocked["action"], "in_progress")
                self.assertEqual(blocked["lease"]["owner"], "primary")

                # Force takeover reclaims lease cleanly.
                reclaimed = dsh_weekly.prepare(WEEK, lease_minutes=35, force_takeover=True, owner="fallback")
                self.assertEqual(reclaimed["action"], "research")

                # Validate draft does not checkpoint or clear lease.
                draft_file = Path(reclaimed["draft"])
                draft_file.write_text(json.dumps(draft, ensure_ascii=False), encoding="utf-8")
                validated = dsh_weekly.validate_draft(draft_file, WEEK)
                self.assertEqual(validated["status"], "valid")
                self.assertEqual(validated["tc_status"], "updated")
                self.assertFalse((dsh_weekly.week_dir(WEEK) / "draft.json").exists())
                self.assertTrue(dsh_weekly.lease_path(WEEK).exists())

                # accept_draft checkpoints, clears lease, and is idempotent on identical retry.
                dsh_weekly.accept_draft(draft_file, WEEK)
                self.assertTrue((dsh_weekly.week_dir(WEEK) / "draft.json").is_file())
                self.assertFalse(dsh_weekly.lease_path(WEEK).exists())
                dsh_weekly.accept_draft(draft_file, WEEK)

                # Conflicting draft is rejected.
                conflict_draft = {**draft, "tc_note": "different"}
                draft_file.write_text(json.dumps(conflict_draft, ensure_ascii=False), encoding="utf-8")
                with self.assertRaisesRegex(ValueError, "different saved draft"):
                    dsh_weekly.accept_draft(draft_file, WEEK)

                # Prepare after draft exists returns resume.
                resumed = dsh_weekly.prepare(WEEK)
                self.assertEqual(resumed["action"], "resume")

                # Prepare after publication + matching state.json reports already_verified=True.
                ls_tree_result["present"] = True
                (dsh_weekly.week_dir(WEEK) / "state.json").write_text(
                    json.dumps({"week_start": str(WEEK), "status": "success", "verified_main_sha": base_sha}),
                    encoding="utf-8",
                )
                verified = dsh_weekly.prepare(WEEK)
                self.assertEqual(verified["action"], "verify")
                self.assertTrue(verified["already_verified"])
                self.assertEqual(verified["verified_main_sha"], base_sha)

    def test_dsh_weekly_expired_lease_allows_automatic_takeover(self):
        base_sha = "b" * 40
        with TemporaryDirectory() as temp:
            root = Path(temp)
            (root / "data/weekly").mkdir(parents=True)
            (root / weekly.TC_PATH).write_text(TC_BASE, encoding="utf-8")
            (root / weekly.WEEKLY_PROMPT).write_text("# Weekly prompt\n", encoding="utf-8")
            with patch.object(weekly, "ROOT", root), \
                    patch.object(weekly, "sync_checkout", return_value=base_sha), \
                    patch.object(weekly, "require_clean_scope"), \
                    patch.object(weekly, "execute", return_value=""):
                lease = dsh_weekly.lease_path(WEEK)
                lease.parent.mkdir(parents=True)
                expired = (datetime.now(weekly.BEIJING) - timedelta(minutes=5)).isoformat(timespec="seconds")
                lease.write_text(json.dumps({"expires_at": expired, "owner": "dead-run"}), encoding="utf-8")
                plan = dsh_weekly.prepare(WEEK, lease_minutes=35, owner="fallback")
                self.assertEqual(plan["action"], "research")


if __name__ == "__main__":
    unittest.main()

