"""RLT_31: dynamic workspace discovery and deterministic notification behavior."""
import copy
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "tools"))
import space_watch as sw


def agent(name, status="working", seq=1, workspace="w68", pane=None):
    return dict(name=name, agent="codex", agent_status=status, state_change_seq=seq,
                workspace_id=workspace, pane_id=pane or f"pane-{name}")


class FakeHerdr:
    def __init__(self):
        self.rows = [agent("watcher2"), agent("toy-builder"), agent("orch", workspace="w-main")]
        self.sent = []
        self.fail = False
        self.list_calls = 0
        self.get_calls = []

    def agents(self):
        self.list_calls += 1
        return copy.deepcopy(self.rows)

    def get(self, name):
        self.get_calls.append(name)
        return copy.deepcopy(next(a for a in self.rows if a.get("name") == name or a.get("pane_id") == name))

    def notify(self, name, message):
        if self.fail:
            raise sw.WatchError("notification_unconfirmed")
        self.sent.append((name, message))
        target = next(a for a in self.rows if a.get("name") == name)
        target.update(agent_status="working", state_change_seq=target["state_change_seq"] + 1)
        return sw.state(target)


class SpaceWatchTests(unittest.TestCase):
    def setUp(self):
        self.client = FakeHerdr()
        self.env = {"HERDR_ENV": "1", "HERDR_PANE_ID": "pane-watcher2"}
        self.watch = sw.SpaceWatch("w68", "orch", None, self.client, self.env)

    def test_baseline_and_unchanged_are_silent(self):
        self.assertEqual([], self.watch.poll())
        self.assertEqual([], self.watch.poll())
        self.assertEqual([], self.client.sent)
        self.assertEqual(2, self.client.list_calls)
        self.assertNotIn("orch", self.watch.previous)
        self.assertNotIn("watcher2", self.watch.previous)
        self.assertEqual(["orch", "pane-toy-builder", "orch", "pane-toy-builder"], self.client.get_calls)

    def test_unconfirmed_notification_continues_without_resending(self):
        self.watch.poll()
        self.client.rows[1]["agent_status"] = "done"
        self.client.fail = True
        self.assertEqual(1, len(self.watch.poll()))
        self.client.fail = False
        self.assertEqual([], self.watch.poll())
        self.assertEqual([], self.client.sent)
        self.client.rows.append(agent("new-worker"))
        self.assertEqual(1, len(self.watch.poll()))
        self.assertEqual(1, len(self.client.sent))

    def test_shell_monitor_survives_watcher_agent_disappearance(self):
        pane = {"pane_id": "pane-watcher2", "workspace_id": "w68"}
        self.client.pane = lambda identity: copy.deepcopy(pane)
        self.client.rows = self.client.rows[1:]
        self.watch.poll()
        self.client.rows[0]["agent_status"] = "done"
        self.assertEqual(1, len(self.watch.poll()))
        self.assertEqual(1, len(self.client.sent))

    def test_deferred_before_submission_is_coalesced_then_sent_once(self):
        self.watch.poll()
        baseline = copy.deepcopy(self.watch.previous)
        self.client.rows[1]["agent_status"] = "done"
        with patch.object(self.client, "notify", side_effect=sw.NotificationDeferred("notification_target_not_ready")):
            self.assertEqual(1, len(self.watch.poll()))
            self.assertEqual(1, len(self.watch.poll()))
        self.assertEqual(baseline, self.watch.previous)
        self.assertEqual([], self.client.sent)
        self.watch.poll()
        self.assertEqual(1, len(self.client.sent))
        self.watch.poll()
        self.assertEqual(1, len(self.client.sent))

    def test_transient_read_failure_recovers_without_consuming_delta(self):
        self.watch.poll()
        self.client.rows[1]["agent_status"] = "done"
        inventory = self.client.agents
        calls = 0
        def sometimes_unavailable():
            nonlocal calls
            calls += 1
            if calls == 1:
                raise sw.WatchError("herdr_command_failed")
            return inventory()
        sleeps = 0
        def stop_after_recovery(seconds):
            nonlocal sleeps
            self.assertEqual(120, seconds)
            sleeps += 1
            if sleeps == 2:
                raise KeyboardInterrupt
        with patch.object(self.client, "agents", side_effect=sometimes_unavailable):
            with self.assertRaises(KeyboardInterrupt):
                sw.run(self.watch, sleep=stop_after_recovery)
        self.assertEqual(1, len(self.client.sent))

    def test_runtime_hard_guard_is_not_retried(self):
        self.watch.env["RELAY_RECEIPT"] = ""
        with patch("time.sleep") as sleep:
            with self.assertRaisesRegex(sw.WatchError, "relay_receipt_present"):
                sw.run(self.watch)
            sleep.assert_not_called()

    def test_duplicate_runtime_is_rejected_and_release_is_reusable(self):
        env = {"HERDR_SESSION": "rlt36-unittest-single-instance"}
        guard = sw.acquire_instance("unit-space", env)
        try:
            with self.assertRaisesRegex(sw.WatchError, "monitor_instance_conflict"):
                sw.acquire_instance("unit-space", env)
        finally:
            guard.close()
        sw.acquire_instance("unit-space", env).close()

    def test_exit_notice_attempts_once_and_does_not_replay_unknown_change(self):
        self.watch.last_unconfirmed_message = "original-unknown-change"
        with patch.object(self.client, "notify", side_effect=sw.WatchError("notification_unconfirmed")) as notify:
            sw.notify_exit(self.watch, "interrupted")
        self.assertEqual(1, notify.call_count)
        self.assertIn("watcher-stopped", notify.call_args.args[1])
        self.assertNotIn("original-unknown-change", notify.call_args.args[1])
        self.assertEqual("original-unknown-change", self.watch.last_unconfirmed_message)

    def test_dynamic_new_final_including_names_without_prefix(self):
        self.watch.poll()
        self.client.rows.extend([agent("toy-final"), agent("reviewer-no-toy-prefix")])
        changes = self.watch.poll()
        self.assertEqual(2, len(changes))
        self.assertIn("toy-final", self.client.sent[-1][1])
        self.assertIn("reviewer-no-toy-prefix", self.client.sent[-1][1])

    def test_report_1257_working_to_done_once(self):
        self.client.rows.append(agent("toy-final"))
        self.watch.poll()
        self.client.rows[-1].update(agent_status="done", state_change_seq=2)
        self.assertEqual(1, len(self.watch.poll()))
        for _ in range(3):
            self.assertEqual([], self.watch.poll())
        self.assertEqual(1, len(self.client.sent))
        self.assertIn("working:1:pane-toy-final -> done:2:pane-toy-final", self.client.sent[0][1])

    def test_sequence_change_without_status_change(self):
        self.watch.poll()
        self.client.rows[1]["state_change_seq"] += 1
        self.assertEqual(1, len(self.watch.poll()))

    def test_status_change_without_sequence_change(self):
        self.watch.poll()
        self.client.rows[1]["agent_status"] = "done"
        self.assertEqual(1, len(self.watch.poll()))

    def test_self_and_principal_orchestrator_are_excluded_inside_workspace(self):
        self.client.rows[2]["workspace_id"] = "w68"
        self.watch.poll()
        self.client.rows[0]["state_change_seq"] += 1
        self.client.rows[2]["state_change_seq"] += 1
        self.client.rows[2]["agent_status"] = "done"
        self.assertEqual([], self.watch.poll())
        self.assertEqual([], self.client.sent)
        self.assertNotIn("orch", self.watch.previous)
        self.assertNotIn("watcher2", self.watch.previous)
        # A worker with a similar name is still monitored, no prefix filtering.
        self.client.rows.append(agent("orch-reviewer"))
        self.assertEqual(1, len(self.watch.poll()))

    def test_full_notification_lifecycle_has_no_orchestrator_echo(self):
        self.client.rows[2]["workspace_id"] = "w68"
        self.watch.poll()
        self.client.rows[1]["agent_status"] = "done"
        self.assertEqual(1, len(self.watch.poll()))
        for _ in range(3):
            self.client.rows[2].update(agent_status="done",
                                      state_change_seq=self.client.rows[2]["state_change_seq"] + 1)
            self.assertEqual([], self.watch.poll())
        self.assertEqual(1, len(self.client.sent))

    def test_other_worker_changed_during_notify_is_reported_next_poll(self):
        self.client.rows[2]["workspace_id"] = "w68"
        self.watch.poll()
        self.client.rows[1]["agent_status"] = "done"
        notify = self.client.notify
        def concurrent(name, message):
            self.client.rows[1]["state_change_seq"] += 1
            return notify(name, message)
        with patch.object(self.client, "notify", side_effect=concurrent):
            self.watch.poll()
        self.assertEqual(1, len(self.watch.poll()))

    def test_recipient_identity_rediscovered_after_replacement(self):
        self.client.rows[2]["workspace_id"] = "w68"
        self.watch.poll()
        self.client.rows[2]["pane_id"] = "replacement"
        self.assertEqual([], self.watch.poll())
        self.assertNotIn("orch", self.watch.previous)

    def test_recipient_excluded_by_pane_even_when_list_has_no_name(self):
        self.client.rows[2]["workspace_id"] = "w68"
        original = self.client.agents
        def inventory():
            rows = original()
            rows[2].pop("name")
            return rows
        with patch.object(self.client, "agents", side_effect=inventory):
            self.watch.poll()
            self.client.rows[2]["state_change_seq"] += 1
            self.assertEqual([], self.watch.poll())
        self.assertNotIn("pane-orch", self.watch.previous)

    def test_unnamed_agents_use_pane_not_kind_labels(self):
        self.client.rows.extend([agent("anonymous-a"), agent("anonymous-b")])
        for row in self.client.rows[-2:]:
            row.pop("name")
        self.watch.poll()
        self.client.rows[-1]["agent_status"] = "done"
        self.assertEqual(1, len(self.watch.poll()))
        self.assertIn("pane-anonymous-b", self.client.sent[0][1])
        self.assertNotIn("codex", self.client.get_calls)

    def test_departure_and_reentry(self):
        self.watch.poll()
        self.client.rows[1]["workspace_id"] = "other"
        self.assertIn("-> absent", self.watch.poll()[0])
        self.client.rows[1]["workspace_id"] = "w68"
        self.assertIn("absent ->", self.watch.poll()[0])

    def test_replacement_with_same_status_and_sequence(self):
        self.watch.poll()
        self.client.rows[1]["pane_id"] = "replacement"
        self.assertEqual(1, len(self.watch.poll()))

    def test_failed_notification_preserves_unknown_event_without_replay(self):
        self.watch.poll()
        self.client.rows[1]["agent_status"] = "done"
        self.client.fail = True
        self.assertEqual(1, len(self.watch.poll()))
        self.assertIn("-> done", self.watch.last_unconfirmed_message)
        self.client.fail = False
        self.assertEqual([], self.watch.poll())
        self.assertEqual([], self.client.sent)

    def test_missing_seq_and_failed_get_fail_closed(self):
        self.watch.poll()
        baseline = copy.deepcopy(self.watch.previous)
        del self.client.rows[1]["state_change_seq"]
        with self.assertRaises(sw.WatchError):
            self.watch.poll()
        self.assertEqual(baseline, self.watch.previous)
        self.assertEqual([], self.client.sent)

    def test_workspace_identity_and_self_target_are_checked(self):
        for own, notify, env in [("not-here", "orch", self.env),
                                  ("toy-builder", "orch", self.env),
                                  ("watcher2", "watcher2", self.env),
                                  (None, "orch", {"HERDR_ENV": "1"})]:
            with self.subTest(own=own, notify=notify, env=env):
                with self.assertRaises(sw.WatchError):
                    sw.SpaceWatch("w68", notify, own, self.client, env).poll()

    def test_list_get_race_is_not_false_disappearance(self):
        self.watch.poll()
        get = self.client.get
        def moved_member(name):
            if name == "pane-toy-builder":
                return agent("toy-builder", workspace="elsewhere")
            return get(name)
        with patch.object(self.client, "get", side_effect=moved_member):
            with self.assertRaises(sw.WatchError):
                self.watch.poll()
        self.assertEqual([], self.client.sent)

    def test_polls_at_120_seconds_with_no_files(self):
        def stop(seconds):
            self.assertEqual(120, seconds)
            raise KeyboardInterrupt
        with patch("builtins.open", side_effect=AssertionError("unexpected file write")):
            with self.assertRaises(KeyboardInterrupt):
                sw.run(self.watch, sleep=stop)

    def test_environment_and_receipt_before_any_command(self):
        for env in [{}, {"HERDR_ENV": "0"}, {"HERDR_ENV": "1", "RELAY_RECEIPT": ""}]:
            with self.subTest(env=env):
                with patch.dict(os.environ, env, clear=True), patch("subprocess.run") as run:
                    self.assertEqual(2, sw.main(["--workspace", "w68", "--notify", "orch"]))
                    run.assert_not_called()

    def test_hc_terminal_id_dual_track_environment_and_identity(self):
        hc_env = {"HC_TERMINAL_ID": "t7", "HC_SESSION": "s1"}
        sw.check_environment(hc_env)
        client = FakeHerdr()
        client.rows = [agent("orch", pane="hc-sp1:t1"), agent("watcher2", pane="hc-sp1:t7"), agent("exec1", pane="hc-sp1:t9")]
        watch = sw.SpaceWatch("w68", "orch", None, client, hc_env)
        snap = watch.snapshot()
        self.assertEqual(set(snap), {"exec1"})


class HerdrDeliveryTests(unittest.TestCase):
    def reply(self, result=None, *, code=0, raw=None):
        return subprocess.CompletedProcess([], code,
            raw if raw is not None else json.dumps({"result": result}).encode(), b"secret stderr")

    def test_busy_target_submission_needs_no_state_transition(self):
        replies = [self.reply({"agent": agent("orch", seq=10)}),
                   self.reply({"type": "agent_prompted"}),
                   self.reply({"agent": agent("orch", seq=10)})]
        with patch("subprocess.run", side_effect=replies) as run:
            sw.Herdr().notify("orch", "event")
        self.assertEqual(2, run.call_count)

    def test_submission_is_pinned_to_exact_pane_and_uses_no_wait_or_keys(self):
        replies = [self.reply({"agent": agent("orch", seq=10)}),
                   self.reply({"type": "agent_prompted"}),
                   self.reply({"agent": agent("orch", seq=11)})]
        with patch("subprocess.run", side_effect=replies) as run:
            sw.Herdr().notify("orch", "event")
        self.assertEqual(["herdr", "agent", "prompt", "pane-orch", "event"], run.call_args_list[1].args[0])
        self.assertTrue(all("send-keys" not in c.args[0] for c in run.call_args_list))

    def test_submitted_event_does_not_claim_prompt_consumption(self):
        replies = [self.reply({"agent": agent("orch")}),
                   self.reply({"type": "agent_prompted"}),
                   self.reply({"agent": agent("orch")})]
        with patch("subprocess.run", side_effect=replies):
            returned = sw.Herdr().notify("orch", "event")
        self.assertEqual(1, returned.seq)

    def test_idle_or_done_target_can_be_submitted_without_observed_working(self):
        for status in ("idle", "done"):
            replies = [self.reply({"agent": agent("orch", seq=10)}),
                       self.reply({"type": "agent_prompted"}),
                       self.reply({"agent": agent("orch", seq=11, status=status)})]
            with self.subTest(status=status), patch("subprocess.run", side_effect=replies) as run:
                sw.Herdr().notify("orch", "event")
                self.assertEqual(2, run.call_count)

    def test_approval_or_unknown_ui_is_deferred_without_submission(self):
        for status in ("blocked", "unknown"):
            with self.subTest(status=status), patch("subprocess.run", return_value=self.reply({"agent": agent("orch", status=status)})) as run:
                with self.assertRaises(sw.NotificationDeferred):
                    sw.Herdr().notify("orch", "event")
                self.assertEqual(1, run.call_count)

    def test_rejected_timeout_or_invalid_reply_does_not_send_enter(self):
        for bad in [self.reply(code=1), self.reply(raw=b"not json"),
                    self.reply({"type": "wrong"}), subprocess.TimeoutExpired("herdr", 15)]:
            replies = [self.reply({"agent": agent("orch")}), bad]
            with self.subTest(bad=bad), patch("subprocess.run", side_effect=replies) as run:
                with self.assertRaises(sw.WatchError):
                    sw.Herdr().notify("orch", "event")
                self.assertEqual(2, run.call_count)

    def test_error_payload_and_duplicate_or_malformed_inventory(self):
        for raw in [b'{"error": {"message":"private"}}', b'[]', b'{"result": {"agents": [1]}}']:
            with patch("subprocess.run", return_value=self.reply(raw=raw)):
                with self.assertRaises(sw.WatchError):
                    sw.Herdr().agents()


class ProtocolTests(unittest.TestCase):
    def test_three_docs_and_watcher_dispatch_use_fixed_workspace_scope(self):
        root = Path(__file__).resolve().parent.parent / "skill"
        for rel in ["SKILL.md", "references/adapter-codex.md", "references/adapter-claude-code.md"]:
            text = (root / rel).read_text(encoding="utf-8")
            link = 'references/watcher.md' if rel == 'SKILL.md' else 'watcher.md'
            self.assertIn('](' + link + ')', text, rel)
            section = (root/'references/watcher.md').read_text(encoding="utf-8")
            for token in ["space_watch.py", "workspace_id", "排除 watcher 自身和主编排", "--workspace", "--notify", "120", "存活", "不再", "phase=watcher", "--self"]:
                self.assertIn(token, section, rel)
            self.assertIn("不按名字前缀", section)



if __name__ == "__main__":
    unittest.main()
