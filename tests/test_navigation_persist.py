"""Path safety of the project boundary (symlinks, `..`, prefix siblings, relative paths)
and persistence round-trips including corrupt or oddly shaped state files."""

import json
import os
import stat
import sys
import tempfile
import unittest
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))
sys.path.insert(0, HERE)
from test_app import FakeTG, cfg  # noqa: E402

from agentbot import logs, navigation  # noqa: E402
from agentbot.config import Project  # noqa: E402
from agentbot.persist import Persist  # noqa: E402
from agentbot.state import Store  # noqa: E402


class NavigationSafetyTests(unittest.TestCase):
    def setUp(self):
        self._d = tempfile.TemporaryDirectory()
        self.addCleanup(self._d.cleanup)
        root = os.path.realpath(self._d.name)
        self.proj = os.path.join(root, "proj")
        self.evil = os.path.join(root, "proj-evil")        # shares the string prefix
        self.outside = os.path.join(root, "outside")
        for p in (os.path.join(self.proj, "src"), self.evil, self.outside):
            os.makedirs(p)
        self.cfg = cfg((Project("Proj", self.proj),))

    def allowed(self, path):
        return navigation.is_allowed_path(self.cfg, path)

    def test_inside_and_root_are_allowed(self):
        self.assertTrue(self.allowed(self.proj))
        self.assertTrue(self.allowed(os.path.join(self.proj, "src")))
        self.assertTrue(self.allowed(os.path.join(self.proj, "not-yet-created")))

    def test_prefix_sibling_is_not_inside(self):
        self.assertFalse(self.allowed(self.evil))
        self.assertIsNone(navigation.project_for_path(self.cfg, self.evil))

    def test_dotdot_escape_is_refused(self):
        self.assertFalse(self.allowed(os.path.join(self.proj, "src", "..", "..", "outside")))
        self.assertTrue(self.allowed(os.path.join(self.proj, "src", "..")))

    def test_symlink_inside_pointing_outside_is_refused(self):
        link = os.path.join(self.proj, "escape")
        os.symlink(self.outside, link)
        self.assertFalse(self.allowed(link))
        self.assertFalse(self.allowed(os.path.join(link, "x")))

    def test_symlink_outside_pointing_inside_is_allowed(self):
        link = os.path.join(self.outside, "into")
        os.symlink(os.path.join(self.proj, "src"), link)
        self.assertEqual(navigation.project_for_path(self.cfg, link).name, "Proj")

    def test_symlink_loop_does_not_hang_or_escape(self):
        a = os.path.join(self.proj, "a")
        b = os.path.join(self.proj, "b")
        os.symlink(b, a)
        os.symlink(a, b)
        # realpath on a loop stays a path under the project; it must not raise
        self.assertIsInstance(self.allowed(a), bool)

    def test_relative_project_path_never_matches(self):
        c = cfg((Project("rel", "relative/dir"), Project("Proj", self.proj)))
        self.assertEqual(navigation.project_for_path(c, self.proj).name, "Proj")
        self.assertIsNone(navigation.project_for_path(c, self.outside))

    def test_no_projects_in_restricted_mode_allows_nothing(self):
        self.assertFalse(navigation.is_allowed_path(cfg(()), self.proj))

    def test_free_navigation_allows_everything(self):
        c = cfg((), restrict_to_project=False)
        self.assertTrue(navigation.is_allowed_path(c, "/"))

    def test_first_matching_project_wins_for_nested_projects(self):
        inner = os.path.join(self.proj, "src")
        c = cfg((Project("Inner", inner), Project("Proj", self.proj)))
        self.assertEqual(navigation.project_for_path(c, inner).name, "Inner")
        self.assertEqual(navigation.project_for_path(c, self.proj).name, "Proj")

    def test_project_by_name_is_case_and_space_insensitive(self):
        self.assertEqual(navigation._project_by_name(self.cfg, "  proj ").path, self.proj)
        self.assertIsNone(navigation._project_by_name(self.cfg, "nope"))

    def test_project_root_falls_back_to_start_dir(self):
        st = Store(self.proj).get(1)
        st.cwd = os.path.join(self.proj, "src")
        self.assertEqual(navigation.project_root(self.cfg, st), self.proj)
        st.cwd = self.outside
        self.assertEqual(navigation.project_root(self.cfg, st), self.cfg.start_dir)

    def test_enter_dir_turns_agent_off_and_bumps_generation(self):
        st = Store(self.proj).get(1)
        st.active, st.session, st.gen = True, "s1", 4
        navigation.enter_dir(st, self.outside)
        self.assertEqual((st.cwd, st.active, st.session, st.gen),
                         (self.outside, False, None, 5))

    def test_send_projects_without_projects(self):
        tg = FakeTG()
        navigation.send_projects(tg, cfg(()), Store("/tmp").get(1), 1)
        self.assertIn("No configured projects", tg.sent[0][1])
        self.assertEqual(tg.markup, [])

    def test_send_projects_marks_current_and_tokens_resolve(self):
        c = cfg((Project("Proj", self.proj), Project("Out", self.outside)))
        st = Store(self.proj).get(1)
        tg = FakeTG()
        navigation.send_projects(tg, c, st, 1)
        _cid, text, markup = tg.markup[0]
        self.assertIn("Current: Proj", text)
        datas = [row[0]["callback_data"] for row in markup["inline_keyboard"]]
        self.assertEqual([st.nav_map[d[4:]] for d in datas], [self.proj, self.outside])
        for d in datas:
            self.assertLessEqual(len(d.encode()), 64)
        st.cwd = self.evil                          # outside every project: no "Current"
        navigation.send_projects(tg, c, st, 1)
        self.assertNotIn("Current:", tg.markup[1][1])


class PersistTests(unittest.TestCase):
    def setUp(self):
        self._d = tempfile.TemporaryDirectory()
        self.addCleanup(self._d.cleanup)
        self.path = os.path.join(self._d.name, "bot.log.state.json")

    def write(self, text):
        with open(self.path, "w", encoding="utf-8") as f:
            f.write(text)

    def test_last_handled_update_survives_a_restart(self):
        """CORE-E2E-21: the poll loop notes each update before it handles it."""
        p = Persist(self.path)
        self.assertIsNone(p.handled_upto("123"))
        p.mark_update(41, "123")
        p.mark_update(42, "123")
        self.assertEqual(Persist(self.path).handled_upto("123"), 42)
        # update ids are counted per bot: a new token starts its own sequence
        self.assertIsNone(Persist(self.path).handled_upto("456"))

    def test_only_the_last_few_ids_count_as_replayed(self):
        from agentbot.persist import replayed
        self.assertTrue(replayed(42, 42))
        self.assertTrue(replayed(40, 42))
        self.assertFalse(replayed(43, 42))
        self.assertFalse(replayed(5, 100000))          # a new sequence far below
        self.assertFalse(replayed(42, None))

    def test_old_or_damaged_update_marks_are_ignored(self):
        p = Persist(self.path)
        p.mark_update(42)
        self.assertEqual(p.handled_upto(), 42)
        self.assertIsNone(p.handled_upto(now=p.data["updates"]["t"] + 25 * 3600))
        # a clock that boots behind (no battery-backed clock, NTP not synced yet)
        self.assertEqual(p.handled_upto(now=p.data["updates"]["t"] - 3600), 42)
        for bad in ('{"updates": {"last": "42", "t": 1}}', '{"updates": [1]}',
                    '{"updates": {"last": 0, "t": 1}}', '{"updates": {"last": 5}}'):
            self.write(bad)
            self.assertIsNone(Persist(self.path).handled_upto(), bad)

    def test_round_trip_restores_every_persisted_field(self):
        p = Persist(self.path)
        st = Store("/tmp").get(5)
        st.cwd, st.backend, st.session, st.active = "/work", "codex", "th-1", True
        st.codex_model, st.codex_effort, st.claude_model = "gpt-x", "high", "opus"
        st.pending_continue = {"prompt": "go on", "fire_at": 1.5}
        st.running, st.proc = True, object()            # runtime fields: never persisted
        p.save_chat(5, st)

        store = Store("/start")
        Persist(self.path).restore(store)
        got = store.get(5)
        self.assertEqual((got.cwd, got.backend, got.session, got.active),
                         ("/work", "codex", "th-1", True))
        self.assertEqual((got.codex_model, got.codex_effort, got.claude_model),
                         ("gpt-x", "high", "opus"))
        self.assertEqual(got.pending_continue, {"prompt": "go on", "fire_at": 1.5})
        self.assertTrue(got.backend_chosen)             # active implies a chosen agent
        self.assertFalse(got.running)
        self.assertIsNone(got.proc)
        with open(self.path, encoding="utf-8") as f:
            raw = json.load(f)
        self.assertNotIn("running", raw["chats"]["5"])

    def test_inactive_chat_does_not_claim_an_agent_choice(self):
        p = Persist(self.path)
        st = Store("/tmp").get(2)
        st.backend = "cursor"
        p.save_chat(2, st)
        store = Store("/tmp")
        Persist(self.path).restore(store)
        self.assertEqual(store.get(2).backend, "cursor")
        self.assertFalse(store.get(2).backend_chosen)

    def test_state_file_is_private_and_no_tmp_left(self):
        p = Persist(self.path)
        p.inflight_set(1, "secret prompt")
        if os.name != "nt":  # Windows: no Unix modes
            self.assertEqual(stat.S_IMODE(os.stat(self.path).st_mode), 0o600)
        self.assertFalse(os.path.exists(self.path + ".tmp"))

    def test_inflight_prompt_is_masked_before_it_is_cut(self):
        p = Persist(self.path)
        token = "ghp_" + "a" * 36
        p.inflight_set(1, "x" * 170 + " " + token)      # the token crosses the 200 cut
        with open(self.path, encoding="utf-8") as f:
            raw = f.read()
        self.assertNotIn("ghp_aaaa", raw.replace("ghp_[hidden]", ""))
        self.assertIn("[hidden]", raw)

    def test_a_failing_write_is_logged_once_and_leaves_no_tmp(self):
        p = Persist(self.path)
        real_replace = os.replace

        def full_disk(src, dst):
            raise OSError(28, "No space left on device")
        with mock.patch.object(os, "replace", full_disk), \
                mock.patch.dict(logs._last_warned, clear=True), \
                self.assertLogs("agentbot.persist", "WARNING") as logged:
            p.inflight_set(1, "a")
            p.inflight_set(2, "b")                        # same failure: not logged again
        self.assertEqual(len(logged.output), 1)
        self.assertIn("No space left on device", logged.output[0])
        self.assertFalse(os.path.exists(self.path + ".tmp"))
        self.assertIs(os.replace, real_replace)

    def test_tilde_is_expanded(self):
        self.assertFalse(Persist("~/x.json").path.startswith("~"))

    def test_corrupt_json_starts_empty_and_is_overwritten(self):
        self.write("{not json")
        p = Persist(self.path)
        self.assertEqual(p.data, {"chats": {}, "inflight": {}, "updates": {}})
        p.save_chat(1, Store("/tmp").get(1))
        with open(self.path, encoding="utf-8") as f:
            self.assertIn("1", json.load(f)["chats"])

    def test_non_dict_json_is_ignored(self):
        self.write("[1, 2, 3]")
        self.assertEqual(Persist(self.path).data, {"chats": {}, "inflight": {}, "updates": {}})

    def test_binary_garbage_is_ignored(self):
        with open(self.path, "wb") as f:
            f.write(b"\xff\xfe\x00garbage")
        self.assertEqual(Persist(self.path).data["chats"], {})

    def test_non_numeric_chat_ids_are_skipped_on_restore(self):
        self.write(json.dumps({"chats": {"abc": {"cwd": "/x"}, "7": {"cwd": "/y"}}}))
        store = Store("/tmp")
        Persist(self.path).restore(store)
        self.assertEqual([cid for cid, _ in store.items()], [7])
        self.assertEqual(store.get(7).cwd, "/y")

    def test_unknown_keys_in_saved_chat_are_ignored(self):
        self.write(json.dumps({"chats": {"3": {"cwd": "/z", "proc": "evil", "gen": 99}}}))
        store = Store("/tmp")
        Persist(self.path).restore(store)
        st = store.get(3)
        self.assertEqual(st.cwd, "/z")
        self.assertIsNone(st.proc)
        self.assertEqual(st.gen, 0)

    def test_inflight_journal(self):
        p = Persist(self.path)
        p.inflight_set(1, "x" * 500)
        p.inflight_set(2, "second")
        self.assertEqual(len(p.data["inflight"]["1"]["prompt"]), 200)
        p.inflight_clear(2)
        p.inflight_clear(99)                          # unknown: no error
        again = Persist(self.path)                    # the journal survives a restart
        self.assertEqual([(e["chat_id"], e["prompt"]) for e in again.pop_pending()],
                         [(1, "x" * 200)])
        self.assertEqual(again.pop_pending(), [])
        self.assertEqual(Persist(self.path).pop_pending(), [])   # cleared on disk too

    def test_inflight_entry_keeps_agent_folder_card_and_pid(self):
        p = Persist(self.path)
        p.inflight_set(5, "fix it", backend="codex", cwd="/w/proj")
        p.inflight_update(5, card=321, pid=4242)
        p.inflight_update(5, card=None, pid=True, other=9)     # ignored: not a real id/field
        p.inflight_update(6, card=1)                  # no run for that chat: nothing added
        [e] = Persist(self.path).pop_pending()
        self.assertEqual({k: e[k] for k in ("chat_id", "prompt", "backend", "cwd", "card", "pid")},
                         {"chat_id": 5, "prompt": "fix it", "backend": "codex",
                          "cwd": "/w/proj", "card": 321, "pid": 4242})
        self.assertIsInstance(e["started"], float)

    def test_inflight_update_after_the_run_ended_writes_nothing(self):
        p = Persist(self.path)
        p.inflight_set(1, "x")
        p.inflight_clear(1)
        os.remove(self.path)
        p.inflight_update(1, card=5, pid=6)
        self.assertFalse(os.path.exists(self.path))
        self.assertEqual(p.data["inflight"], {})

    def test_stale_inflight_entries_are_dropped_silently(self):
        now = 1_800_000_000.0
        self.write(json.dumps({"chats": {}, "inflight": {
            "1": {"prompt": "old", "started": now - 25 * 3600},
            "2": {"prompt": "fresh", "started": now - 3600, "backend": "claude"},
            "3": {"prompt": "future", "started": now + 7200},
            "4": {"prompt": "bad time", "started": "yesterday"},
            "5": ["not", "a", "dict"],
            "6": {"prompt": 7, "backend": None, "card": "12", "pid": -3,
                  "started": now}}}))
        got = Persist(self.path).pop_pending(now=now)
        self.assertEqual([e["chat_id"] for e in got], [2, 6])
        self.assertEqual(got[1], {"chat_id": 6, "started": now, "prompt": "", "backend": "",
                                  "cwd": "", "card": None, "pid": None})
        self.assertEqual(Persist(self.path).pop_pending(now=now), [])   # all gone

    def test_inflight_entry_from_an_older_version_is_kept(self):
        self.write(json.dumps({"chats": {}, "inflight": {"8": "the old prompt"}}))
        [e] = Persist(self.path).pop_pending()
        self.assertEqual((e["chat_id"], e["prompt"], e["backend"], e["started"]),
                         (8, "the old prompt", "", None))

    def test_clearing_unknown_inflight_does_not_write(self):
        p = Persist(self.path)
        p.inflight_clear(1)
        self.assertFalse(os.path.exists(self.path))

    def test_unwritable_location_never_raises(self):
        p = Persist(os.path.join(self._d.name, "missing-dir", "s.json"))
        p.save_chat(1, Store("/tmp").get(1))          # OSError swallowed
        p.inflight_set(1, "x")
        self.assertEqual([e["prompt"] for e in p.pop_pending()], ["x"])  # still in memory

    def test_null_chats_section_does_not_crash_restore(self):
        self.write(json.dumps({"chats": None, "inflight": {}}))
        Persist(self.path).restore(Store("/tmp"))

    def test_non_numeric_inflight_key_does_not_crash_startup(self):
        self.write(json.dumps({"chats": {}, "inflight": {"abc": "p", "4": "q"}}))
        self.assertEqual([(e["chat_id"], e["prompt"]) for e in Persist(self.path).pop_pending()],
                         [(4, "q")])


if __name__ == "__main__":
    unittest.main()
