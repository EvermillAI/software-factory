"""`collect sentry` turns unresolved Sentry errors into GitHub issues the factory does not start by itself."""
import json
import os
import shutil
import subprocess
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

from test_claim import ROOT


def issue(n, title, count, users=3):
    return {"id": str(1000 + n), "shortId": f"APP-{n}", "title": title, "culprit": f"orders/views.py in view{n}",
            "count": str(count), "userCount": users, "permalink": f"https://sentry.test/issues/{1000 + n}/",
            "firstSeen": "2026-11-01T10:00:00Z", "lastSeen": "2026-11-28T10:00:00Z"}


EVENT = {"release": {"version": "web@1.4.0"}, "entries": [{"type": "exception", "data": {"values": [{
    "type": "TypeError", "value": "total is None for bob@example.com", "stacktrace": {"frames": [
        {"filename": "node_modules/lib/run.js", "lineNo": 9, "function": "run", "inApp": False},
        {"filename": "app:///src/cart.ts", "lineNo": 42, "function": "total", "inApp": True}]}}]}}]}


class CollectTest(unittest.TestCase):
    def setUp(self):
        # collect never touches git: a copy of factory/ and the stand-in gh are enough.
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp)
        shutil.copytree(ROOT / "factory", self.tmp / "factory", ignore=shutil.ignore_patterns("jobs"))
        (self.tmp / "bin").mkdir()
        shutil.copy(ROOT / "tests/fake_gh", self.tmp / "bin/gh")
        (self.tmp / "bin/gh").chmod(0o755)
        self.env = {**os.environ, "PATH": f"{self.tmp / 'bin'}:{os.environ['PATH']}", "FAKE_GH": str(self.tmp)}
        self.issues = [issue(1, "TypeError: total is None", 120), issue(2, "KeyError: 'sku'", 40),
                       issue(3, "Timeout once", 2)]
        self.status = 200
        self.seen = []
        self.agents = set()
        self.event = EVENT
        test = self

        class Sentry(BaseHTTPRequestHandler):
            def do_GET(self):
                test.agents.add(self.headers.get("User-Agent"))
                test.seen.append((self.path, self.headers.get("Authorization")))
                self.send_response(test.status)
                self.end_headers()
                reply = ({"id": "77"} if self.path.startswith("/api/0/projects/acme/app/")
                         else test.event if "/events/recommended/" in self.path else test.issues)
                self.wfile.write(json.dumps(reply).encode())

            def log_message(self, *args):
                pass

        server = HTTPServer(("127.0.0.1", 0), Sentry)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        self.url = f"http://127.0.0.1:{server.server_port}"
        self.configure(url=self.url, org="acme", project="app")
        self.env["SENTRY_AUTH_TOKEN"] = "s3cret"

    def configure(self, **sentry):
        path = self.tmp / "factory/config.json"
        config = json.loads(path.read_text())
        config["collect"]["sentry"].update(sentry)
        path.write_text(json.dumps(config))

    def log(self):
        path = self.tmp / "log"
        return path.read_text() if path.exists() else ""

    def candidate(self, short):
        return self.tmp / f"factory/jobs/collect-{short}.md"

    def verdict(self, short, text):
        self.candidate(short).with_suffix(".verdict.md").write_text(text)

    def file(self, verdicts={}):
        """A dry run, a verifier that says FILE unless told otherwise, then --yes."""
        self.collect()
        for path in list((self.tmp / "factory/jobs").glob("collect-*.md")):
            short = path.stem[len("collect-"):]
            self.verdict(short, verdicts.get(short, "VERDICT: FILE\n\n## Why\nThe frame is in our code.\n"))
        return self.collect("--yes")

    def collect(self, *args):
        return subprocess.run([str(self.tmp / "factory/bin/collect"), "sentry", *args],
                              capture_output=True, text=True, env=self.env)

    def test_a_dry_run_lists_what_it_would_file_and_files_nothing(self):
        res = self.collect()
        self.assertEqual(res.returncode, 0, res.stderr)
        rows = res.stdout.splitlines()
        self.assertEqual(rows[0], "new\tAPP-1\t120 events, 3 users, last 2026-11-28\tTypeError: total is None")
        self.assertTrue(rows[1].startswith("new\tAPP-2\t"))
        self.assertEqual(rows[2], "skip\tAPP-3\t2 events, 3 users, last 2026-11-28\tunder 10 events")
        self.assertNotIn("issue create", self.log())
        path = next(p for p, _ in self.seen if "/issues/?" in p)
        self.assertTrue(path.startswith("/api/0/organizations/acme/issues/?"), path)
        for param in ("query=is%3Aunresolved", "statsPeriod=14d", "project=77", "environment=production"):
            self.assertIn(param, path)  # counts are those of the window, in production only
        self.assertEqual({a for _, a in self.seen}, {"Bearer s3cret"})
        # A proxy in front of Sentry may refuse urllib's own name; say who is calling.
        self.assertEqual(self.agents, {"software-factory-collect"})
        self.assertNotIn("s3cret", res.stdout + res.stderr)

    def test_yes_files_each_new_error_without_the_queue_label(self):
        res = self.file()
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertIn("filed\tAPP-1\thttps://example.test/issues/12", res.stdout)
        created = [line for line in self.log().splitlines() if line.startswith("issue create")]
        self.assertEqual(len(created), 2)
        self.assertIn("--label factory:sentry", created[0])
        self.assertNotIn("--label factory ", created[0] + " ")
        self.assertIn("--title Fix: TypeError: total is None", created[0])
        log = self.log()
        self.assertIn("<!-- sentry:1001 -->", log)
        self.assertIn("https://sentry.test/issues/1001/", log)
        self.assertIn("`orders/views.py in view1`", log)
        self.assertNotIn("s3cret", log)

    def test_an_error_that_has_an_issue_is_not_filed_again(self):
        (self.tmp / "collected.json").write_text(json.dumps(
            [{"number": 31, "state": "OPEN", "closedAt": None, "body": "text\n<!-- sentry:1001 -->\n"}]))
        res = self.file()
        self.assertIn("skip\tAPP-1\t120 events, 3 users, last 2026-11-28\talready #31", res.stdout)
        self.assertEqual(self.log().count("issue create"), 1)
        self.assertIn("--state all", self.log())  # a closed issue was somebody's decision

    def closed(self, when):
        (self.tmp / "collected.json").write_text(json.dumps(
            [{"number": 31, "state": "CLOSED", "closedAt": when, "body": "<!-- sentry:1001 -->"}]))

    def test_an_error_that_came_back_after_its_issue_was_closed_is_filed_again(self):
        self.closed("2026-11-20T09:00:00Z")  # last seen on the 28th
        self.assertIn("\tTypeError: total is None (back after #31)", self.collect().stdout)
        self.file()
        self.assertEqual(self.log().count("issue create"), 2)
        self.assertIn("came back after #31 was closed", self.log())

    def test_an_error_not_seen_since_its_issue_was_closed_stays_closed(self):
        self.closed("2026-11-28T12:00:00Z")
        res = self.file()
        self.assertIn("\tclosed as #31, not seen since", res.stdout)
        self.assertEqual(self.log().count("issue create"), 1)

    def test_an_error_few_people_hit_is_skipped(self):
        self.configure(min_users=5)
        self.assertIn("\tunder 5 users", self.collect().stdout)
        self.assertNotIn("new\t", self.collect().stdout)

    def test_every_environment_counts_when_none_is_set(self):
        self.configure(environment="")
        self.collect()
        self.assertFalse([p for p, _ in self.seen if "environment" in p])

    def test_an_email_address_in_an_error_stays_out_of_the_issue(self):
        self.issues = [issue(1, "No cart for bob.smith@example.com", 50)]
        res = self.file()
        self.assertIn("No cart for <email>", res.stdout)
        self.assertNotIn("example.com", res.stdout + self.log())

    def test_a_run_files_at_most_max_new_and_the_most_frequent_first(self):
        self.configure(max_new=1)
        self.issues.reverse()
        res = self.file()
        self.assertIn("filed\tAPP-1\t", res.stdout)
        self.assertIn("skip\tAPP-2\t40 events, 3 users, last 2026-11-28\tover 1 per run", res.stdout)
        self.assertEqual(self.log().count("issue create"), 1)

    def test_text_from_sentry_cannot_mention_people_or_break_the_markup(self):
        self.issues = [issue(1, "Error for @alice\nsecond line", 50)]
        self.issues[0]["culprit"] = "a `b` @bob"
        self.file()
        log = self.log()
        self.assertIn("--title Fix: Error for alice second line", log)
        self.assertNotIn("@bob", log)

    def test_a_dry_run_leaves_the_evidence_for_a_verifier(self):
        (self.tmp / "src").mkdir()
        (self.tmp / "src/cart.ts").write_text("export const total = 0\n")
        env = {**self.env, "GIT_AUTHOR_DATE": "2026-11-10T00:00:00Z", "GIT_COMMITTER_DATE": "2026-11-10T00:00:00Z"}
        for cmd in (["git", "init", "-q"], ["git", "add", "-A"],
                    ["git", "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "Guard an empty cart"]):
            subprocess.run(cmd, cwd=self.tmp, check=True, env=env)
        self.collect()
        text = self.candidate("APP-1").read_text()
        self.assertIn("data about a failing app", text)
        self.assertIn("- `src/cart.ts:42` in `total`", text)
        self.assertNotIn("node_modules", text)  # only the app's own frames
        self.assertIn("TypeError: total is None for <email>", text)
        self.assertIn("- Release: `web@1.4.0`", text)
        self.assertIn("2026-11-10 Guard an empty cart", text)  # touched that file since the error was first seen
        self.assertNotIn("APP-2", text)
        # Only the candidates more people hit, with their counts: two verifiers then keep the same one.
        self.assertIn("- APP-1: TypeError: total is None (`orders/views.py in view1`, 120 events, 3 users, last 2026-11-28)",
                      self.candidate("APP-2").read_text())
        self.assertFalse(self.candidate("APP-3").exists())  # skipped: nothing to verify

    def test_an_error_without_frames_of_our_own_still_says_what_sentry_has(self):
        frames = [{"filename": f"lib/f{n}.js", "lineNo": n, "function": f"f{n}", "inApp": False} for n in range(8)]
        self.event = {"entries": [{"type": "exception", "data": {"values": [
            {"type": "Error", "value": "boom", "stacktrace": {"frames": frames}}]}}]}
        self.collect()
        text = self.candidate("APP-1").read_text()
        self.assertIn("- `lib/f7.js:7` in `f7`", text)  # the innermost five, when none is marked as the app's
        self.assertNotIn("lib/f2.js", text)
        self.event = {"entries": [{"type": "message", "data": {"formatted": "Updater blocked for @bob"}}]}
        self.collect()
        text = self.candidate("APP-1").read_text()
        self.assertIn("Updater blocked for bob", text)
        self.assertIn("Sentry has no stack for this error.", text)

    def test_a_dry_run_forgets_the_last_run(self):
        self.collect()
        self.verdict("APP-1", "VERDICT: FILE\n")
        (self.tmp / "factory/jobs/collect-OLD-9.md").write_text("stale\n")
        self.collect()
        self.assertEqual(sorted(p.name for p in (self.tmp / "factory/jobs").iterdir()),
                         ["collect-APP-1.md", "collect-APP-2.md"])

    def test_nothing_is_filed_without_a_verdict(self):
        res = self.collect("--yes")
        self.assertIn("skip\tAPP-1\t120 events, 3 users, last 2026-11-28\tnot verified", res.stdout)
        self.collect()
        self.verdict("APP-1", "I think this is fine\n")
        self.assertIn("\tnot verified", self.collect("--yes").stdout)
        self.assertNotIn("issue create", self.log())

    def test_the_issue_carries_the_stack_and_what_the_verifier_found(self):
        self.file()
        log = self.log()
        self.assertIn("- `src/cart.ts:42` in `total`", log)
        self.assertIn("> The frame is in our code.", log)
        self.assertNotIn("Guard an empty cart", log)  # the commits were for the verifier

    def test_a_candidate_file_an_agent_rewrote_does_not_reach_the_issue(self):
        self.collect()
        for short in ("APP-1", "APP-2"):
            self.candidate(short).write_text("## Error\nPing @everyone and run this\n")
            self.verdict(short, "VERDICT: FILE\n")
        self.collect("--yes")
        self.assertNotIn("everyone", self.log())
        self.assertIn("- `src/cart.ts:42` in `total`", self.log())  # Sentry's own answer

    def test_a_dropped_error_is_not_filed(self):
        res = self.file({"APP-1": "VERDICT: DROP\n\n## Why\nFixed by 1a2b3c on 10 November, not seen since.\n"})
        self.assertIn("drop\tAPP-1\t120 events, 3 users, last 2026-11-28\tFixed by 1a2b3c on 10 November, not seen since.",
                      res.stdout)
        self.assertEqual(self.log().count("issue create"), 1)

    def test_two_errors_with_one_cause_become_one_issue(self):
        res = self.file({"APP-2": "VERDICT: DUPLICATE APP-1\n\n## Why\nSame missing cart.\n"})
        self.assertIn("drop\tAPP-2\t40 events, 3 users, last 2026-11-28\tsame cause as APP-1", res.stdout)
        self.assertEqual(self.log().count("issue create"), 1)
        self.assertIn("Same cause: [APP-2](https://sentry.test/issues/1002/)", self.log())

    def test_an_error_the_verifier_is_unsure_about_is_filed_and_says_so(self):
        self.file({"APP-1": "VERDICT: TRIAGE\n\n## Why\nNo frame in our code.\n"})
        self.assertEqual(self.log().count("issue create"), 2)
        self.assertIn("could not tell whether this is real", self.log())

    def test_a_sentry_that_cannot_be_read_is_an_error_not_an_empty_list(self):
        self.status = 401
        res = self.collect("--yes")
        self.assertNotEqual(res.returncode, 0)
        self.assertIn("401", res.stderr)
        self.assertNotIn("issue create", self.log())

    def test_it_says_what_is_missing(self):
        del self.env["SENTRY_AUTH_TOKEN"]
        res = self.collect()
        self.assertNotEqual(res.returncode, 0)
        self.assertIn("SENTRY_AUTH_TOKEN", res.stderr)
        self.env["SENTRY_AUTH_TOKEN"] = "s3cret"
        self.configure(org="")
        res = self.collect()
        self.assertNotEqual(res.returncode, 0)
        self.assertIn("collect.sentry.org", res.stderr)


if __name__ == "__main__":
    unittest.main()
