"""The UI reviewer's before/after screenshots reach the PR when the review round ends."""
import unittest

from test_claim import sh
from test_gate import JobWithPR


class ShotsTest(JobWithPR):
    def setUp(self):
        super().setUp()
        self.state(stage="review", pr_url="https://github.com/acme/app/pull/3")
        (self.dir / "round-1/review-code.md").write_text("VERDICT: PASS\n")
        self.shots = self.dir / "round-1/shots"
        # Stands in for ffmpeg: writes its last argument, or fails like a machine without it.
        ffmpeg = self.tmp / "bin/ffmpeg"
        ffmpeg.write_text('#!/bin/sh\n[ -e "$FAKE_GH/no-ffmpeg" ] && exit 127\nfor out; do :; done\nprintf gif > "$out"\n')
        ffmpeg.chmod(0o755)

    def shoot(self, *names):
        self.shots.mkdir(exist_ok=True)
        for name in names:
            (self.shots / name).write_bytes(b"png " + name.encode())

    def approve(self):
        res = self.job(self.a, "advance", "7", "approve")
        self.assertEqual(res.returncode, 0, res.stderr)
        return res

    def test_the_pr_shows_each_page_before_and_after(self):
        self.shoot("orders-desktop.before.png", "orders-desktop.after.png", "orders-phone.after.png")
        self.approve()
        commit = self.origin("rev-parse", "factory/shots").strip()
        self.assertEqual(self.origin("show", f"{commit}:orders-desktop.after.png"),
                         "png orders-desktop.after.png")
        log = self.log()
        self.assertIn("pr comment 3", log)
        self.assertIn("Factory: screenshots (round 1)", log)
        raw = f"https://github.com/acme/app/blob/{commit}"
        self.assertIn(f'| orders-desktop | <img src="{raw}/orders-desktop.before.png?raw=true" width="400"> '
                      f'| <img src="{raw}/orders-desktop.after.png?raw=true" width="400"> |', log)
        self.assertIn(f'| orders-phone | new | <img src="{raw}/orders-phone.after.png?raw=true" width="400"> |', log)

    def test_a_round_without_screenshots_posts_nothing(self):
        self.approve()
        self.assertNotIn("screenshots", self.log())
        self.assertNotIn("factory/shots", self.remote_heads())

    def test_a_later_job_adds_to_the_same_branch(self):
        self.shoot("orders.after.png")
        self.approve()
        first = self.origin("rev-parse", "factory/shots").strip()
        self.state(stage="review")
        self.shoot("orders.after.png", "cart.after.png")
        self.approve()
        self.assertEqual(self.origin("rev-parse", "factory/shots^").strip(), first)  # the first comment's images stay

    def test_the_shots_branch_is_not_a_claim(self):
        self.shoot("orders.after.png")
        self.approve()
        self.assertIn("refs/heads/factory/shots", self.remote_heads())
        self.assertEqual(self.job(self.b, "create", "8").returncode, 0)

    def test_a_recording_plays_on_the_pr_as_a_gif(self):
        self.shoot("checkout.after.mp4")
        self.approve()
        commit = self.origin("rev-parse", "factory/shots").strip()
        self.assertEqual(self.origin("show", f"{commit}:checkout.after.gif"), "gif")
        raw = f"https://github.com/acme/app/blob/{commit}"
        self.assertIn(f'checkout: [video]({raw}/checkout.after.mp4?raw=true)', self.log())
        self.assertIn(f'<img src="{raw}/checkout.after.gif?raw=true" width="600">', self.log())
        self.assertNotIn("| Page |", self.log())  # no screenshots, no table

    def test_without_ffmpeg_the_recording_is_a_link(self):
        (self.tmp / "no-ffmpeg").touch()
        self.shoot("orders.after.png", "checkout.after.mp4")
        self.approve()
        self.assertIn("checkout: [video](", self.log())
        self.assertNotIn(".gif", self.log())
        self.assertIn("| orders | new |", self.log())

    def to_gate(self, **reviewers):
        self.state(stage="build", agents={"reviewers": reviewers})
        (self.dir / "build.md").write_text("STATUS: READY\n")
        sh("git", "push", "-q", "origin", "factory/7", cwd=self.tree)
        (self.tmp / "prs.json").write_text('[{"number": 3, "url": "https://github.com/acme/app/pull/3"}]')
        res = self.job(self.a, "advance", "7", "gate")
        self.assertEqual(res.returncode, 0, res.stderr)

    def test_the_ui_reviewer_gets_a_checkout_of_the_commit_the_branch_started_from(self):
        before = self.a / ".worktrees" / "007-add-dark-mode-before"
        self.to_gate(code="sonnet", ui="haiku")
        self.assertTrue((before / "factory").is_dir())
        self.assertFalse((before / "feature.txt").exists())  # the branch added it
        (self.dir / "round-1/checks.md").write_text(f"GATE: PASS\nCOMMIT: {self.head()}\n")
        (self.dir / "round-1/review-ui.md").write_text("VERDICT: PASS\n")
        self.assertEqual(self.job(self.a, "advance", "7", "review").returncode, 0)
        self.approve()
        self.assertFalse(before.exists())

    def test_a_checkout_that_cannot_be_made_does_not_hold_up_the_job(self):
        stale = self.a / ".worktrees" / "007-add-dark-mode-before"
        stale.mkdir()
        (stale / "left-behind").write_text("not a worktree\n")
        self.state(stage="build", agents={"reviewers": {"ui": "haiku"}})
        (self.dir / "build.md").write_text("STATUS: READY\n")
        sh("git", "push", "-q", "origin", "factory/7", cwd=self.tree)
        (self.tmp / "prs.json").write_text('[{"number": 3, "url": "https://github.com/acme/app/pull/3"}]')
        res = self.job(self.a, "advance", "7", "gate")
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertIn("before screenshots", res.stderr)

    def test_a_job_that_waits_for_a_person_keeps_no_checkout(self):
        before = self.a / ".worktrees" / "007-add-dark-mode-before"
        self.to_gate(ui="haiku")
        self.assertTrue(before.exists())
        (self.dir / "round-1/checks.md").write_text(f"GATE: FAIL\nCOMMIT: {self.head()}\n")
        self.state(round_limit=1)
        res = self.job(self.a, "advance", "7", "needs-human")
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertFalse(before.exists())

    def test_a_job_without_a_ui_reviewer_gets_no_such_checkout(self):
        self.to_gate(code="sonnet")
        self.assertFalse((self.a / ".worktrees" / "007-add-dark-mode-before").exists())

    def test_a_failed_upload_does_not_hold_up_the_job(self):
        self.shoot("orders.after.png")
        sh("git", "remote", "set-url", "--push", "origin", str(self.tmp / "nowhere"), cwd=self.a)
        res = self.approve()
        self.assertIn("screenshots", res.stderr)
        self.assertNotIn("pr comment", self.log())


if __name__ == "__main__":
    unittest.main()
