"""Integration: the real bot process end to end (Telegram update -> routing -> agent CLI ->
streaming -> Telegram), with a fake Bot API and fake agent CLIs. No network, no tokens."""

import json
import os
import time
import unittest

from .harness import BotProcess, BotTestCase


class PromptFlow(BotTestCase):
    """Claude, the default first pick of the free edition."""

    def test_help_lists_agent_commands(self):
        self.say("/help")
        self.expect("/claude")
        self.say("/start")
        self.expect("🏠 kickagents")                  # /start opens the button panel
        self.assertTrue(self.tg.calls_of("setMyCommands"), "command menu was not set")

    def test_text_before_choosing_an_agent_is_kept_and_runs_after_the_pick(self):
        self.say("do something")
        self.expect("Task saved")
        self.assertFalse(self.calls("do something"), "agent must not run before the pick")
        self.click("h:a:claude")
        self.expect("echo: do something")

    def test_prompt_runs_agent_in_project_with_expected_flags(self):
        self.activate("claude")
        self.ask("p-flags please", "echo: p-flags please")
        call = self.calls("p-flags please")[-1]
        self.assertEqual(call["agent"], "claude")
        self.assertEqual(os.path.realpath(call["cwd"]), os.path.realpath(self.bot.project))
        for flag in ("--output-format", "stream-json", "--permission-mode", "acceptEdits"):
            self.assertIn(flag, call["argv"])
        self.assertIsNone(call["session"], "first prompt of a conversation must not resume")
        self.assertFalse(call["sees_bot_token"], "the agent process must not inherit the bot token")

    def test_second_prompt_resumes_the_session_and_new_clears_it(self):
        self.activate("claude")
        self.ask("p-one", "echo: p-one")
        first = self.calls("p-one")[-1]
        self.ask("p-two", "echo: p-two")
        second = self.calls("p-two")[-1]
        self.assertEqual(second["session"], f"claude-sess-{first['pid']}")
        self.say("/new")
        self.expect("New conversation")
        self.ask("p-three", "echo: p-three")
        self.assertIsNone(self.calls("p-three")[-1]["session"])

    def test_whoami_reports_agent_and_session(self):
        self.activate("claude")
        self.ask("p-who", "echo: p-who")
        sid = f"claude-sess-{self.calls('p-who')[-1]['pid']}"
        self.say("/whoami")
        self.expect(f"session: {sid}")
        self.assertIn("backend: claude", self.text())

    def test_tool_use_is_streamed_and_final_answer_rendered(self):
        self.activate("claude")
        self.ask("[[scenario:tool]] check", "The file looks fine.")
        text = self.text()
        self.assertIn("example.py", text)                 # the tool call was shown
        self.assertNotIn("**Done.**", text)               # markdown was rendered, not raw

    def test_a_notice_from_a_stopped_background_task_does_not_eat_the_task(self):
        # live E2E: after Stop ended a background `sleep`, the next task got no answer:
        # the bot ended at Claude's empty turn for the notice and killed Claude mid-answer
        self.activate("claude")
        self.ask("[[scenario:stale]] say the word", "PINEAPPLE")
        text = self.text()
        self.assertNotIn("🧹", text)
        self.assertNotIn("incomplete", text)

    def test_an_answer_about_401_and_rate_limits_is_not_a_block(self):
        # live E2E: numbers 1..1200 contained "401" and the bot said "not logged in"
        self.activate("claude")
        self.ask("[[scenario:talk]] explain", "rate limit quota")
        time.sleep(0.5)
        text = self.text()
        self.assertNotIn("🔑", text)                      # the "not logged in" notice
        self.assertNotIn("🛑 Usage limit", text)

    def test_progress_card_then_the_agents_words_then_the_answer_in_order(self):
        self.activate("claude")
        self.ask("[[scenario:tool]] check", "The file looks fine.")
        msgs = [m for m in self.tg.chat_messages(self.uid) if not m.get("deleted")]
        texts = [m["text"] for m in msgs]
        card = next(i for i, t in enumerate(texts) if "example.py" in t)
        words = next(i for i, t in enumerate(texts) if t == "reading the file…")
        answer = next(i for i, t in enumerate(texts) if "The file looks fine." in t)
        self.assertLess(card, words, texts)
        self.assertLess(words, answer, texts)                # chronological, nothing merged
        self.assertEqual(texts[card], "🔧 Read · example.py")      # the old step message
        self.assertIsNone(msgs[card]["markup"] and msgs[card]["markup"].get("inline_keyboard")
                          or None)                          # a closed record: no Stop button
        self.assertEqual(texts[answer], "Done. The file looks fine.")   # bold parsed as HTML

    def test_a_quick_answer_is_written_into_the_card_and_nothing_vanishes(self):
        # owner: the first message (the "starting…" card) disappeared when the agent
        # answered at once; now the card itself becomes the answer
        self.activate("claude")
        before = len(self.tg.chat_messages(self.uid))
        self.ask("p-quick", "echo: p-quick")
        time.sleep(0.5)
        msgs = self.tg.chat_messages(self.uid)[before:]
        self.assertFalse([m for m in msgs if m.get("deleted")], msgs)
        cards = [m for m in msgs if "echo: p-quick" in m["text"]]
        self.assertEqual(len(cards), 1, msgs)                  # once, not card + new message
        self.assertGreaterEqual(cards[0]["edits"], 1)         # it was the card, edited
        self.assertFalse((cards[0]["markup"] or {}).get("inline_keyboard"))   # no Stop left

    def test_stop_button_on_the_card_stops_the_agent(self):
        self.activate("claude")
        self.say("[[scenario:slow]] wait")
        self.tg.wait_for(lambda: self.calls("scenario:slow"), 10, "slow agent start")
        self.click("r:stop:")
        self.expect("🛑 Stopped after")
        pid = self.calls("scenario:slow")[-1]["pid"]
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline and _alive(pid):
            time.sleep(0.1)
        self.assertFalse(_alive(pid), "agent process survived Stop")
        self.assertNotIn("slow finished", self.text())

    def test_permission_request_is_allowed_from_telegram(self):
        self.activate("claude")
        self.say("[[scenario:perm]] push it")
        self.expect("🔐 Claude wants to use Bash")
        self.expect("git push origin main")
        self.click("ap:", timeout=10)                    # the first button: Allow
        self.expect("ran: git push origin main", timeout=15)
        self.expect("✅ Allowed")

    def test_permission_request_denied_and_always_rule(self):
        self.activate("claude")
        done0 = self.finished_prompts()
        self.say("[[scenario:permrm]] clean")
        self.expect("🔐 Claude wants to use Bash")
        mid, data = self.tg.wait_for(lambda: self.tg.find_button(self.uid, "ap:"), 10, "buttons")
        rid = data.split(":")[1]
        self.tg.push_callback(self.uid, f"ap:{rid}:n", mid)
        self.expect("not allowed: The owner denied this.", timeout=15)
        self.expect("❌ Denied")
        self.tg.wait_for(lambda: self.finished_prompts() > done0, 10, "first turn to end")
        # "Always allow" stores a rule: the next identical request passes without a card
        first_mid = mid
        self.say("[[scenario:permrm]] clean again")
        mid, data = self.tg.wait_for(
            lambda: (lambda b: b if b and b[0] != first_mid else None)(
                self.tg.find_button(self.uid, "ap:")), 10, lambda: "second card; chat:\n" + self.text())
        rid = data.split(":")[1]
        self.tg.push_callback(self.uid, f"ap:{rid}:a", mid)
        self.expect("Allowed, and from now on: Bash: rm", timeout=15)
        self.expect("ran: rm -rf build", timeout=15)
        self.tg.wait_for(lambda: self.finished_prompts() > done0 + 1, 10, "second turn to end")
        cards = len(self.tg.calls_of("sendMessage"))
        self.ask("[[scenario:permrm]] and again", "ran: rm -rf build")
        texts = [c["params"].get("text", "") for c in self.tg.calls_of("sendMessage")[cards:]]
        self.assertFalse([t for t in texts if t.startswith("🔐")], "a rule must skip the card")

    def test_long_answer_is_split_under_telegram_limit(self):
        self.activate("claude")
        self.ask("[[scenario:long]] go", "END-OF-LONG")
        msgs = [m["text"] for m in self.tg.chat_messages(self.uid)]
        self.assertTrue(all(len(t) <= 4096 for t in msgs), [len(t) for t in msgs])
        body = "\n".join(msgs)
        self.assertIn("line 0000", body)
        self.assertIn("line 0149", body)

    def test_cancel_stops_a_running_agent(self):
        self.activate("claude")
        self.say("[[scenario:slow]] wait")
        self.tg.wait_for(lambda: self.calls("scenario:slow"), 10, "slow agent start")
        # the agent printed a line and went silent: the line must show up anyway
        self.expect("working on it", timeout=5)
        self.say("more please")
        self.expect("already running")
        self.say("/cancel")
        self.expect("Interrupted")
        pid = self.calls("scenario:slow")[-1]["pid"]
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline and _alive(pid):
            time.sleep(0.1)
        self.assertFalse(_alive(pid), "agent process survived /cancel")
        self.assertNotIn("slow finished", self.text())

    def test_usage_limit_is_explained(self):
        self.activate("claude")
        self.ask("[[scenario:limit]] x", "Usage limit reached")

    def test_not_logged_in_is_explained(self):
        self.activate("claude")
        self.ask("[[scenario:auth]] x", "not logged in")

    def test_secrets_in_answers_are_masked(self):
        self.activate("claude")
        self.ask("[[scenario:secret]] x", "keep it safe")
        sent = " ".join(str(c["params"].get("text", "")) for c in self.tg.calls)
        self.assertNotIn("sk-ant-api03-AAAA", sent)

    def test_new_file_from_the_agent_is_sent_as_document(self):
        self.activate("claude")
        self.ask("[[scenario:file]] x", "I wrote report.txt")
        doc = self.tg.wait_for(lambda: [c for c in self.tg.calls_of("sendDocument")
                                        if str(c["params"].get("chat_id")) == str(self.uid)],
                               10, "sendDocument")[-1]
        self.assertEqual(doc["params"]["document"]["filename"], "report.txt")
        self.assertEqual(doc["params"]["document"]["data"], b"generated by the agent\n")

    def test_send_marker_attaches_an_existing_file_and_is_hidden(self):
        self.activate("claude")
        self.ask("[[scenario:send]] x", "here you go")
        doc = self.tg.wait_for(lambda: [c for c in self.tg.calls_of("sendDocument")
                                        if str(c["params"].get("chat_id")) == str(self.uid)],
                               10, "sendDocument")[-1]
        self.assertEqual(doc["params"]["document"]["filename"], "notes.md")
        self.assertNotIn("[[send:", self.text())

    def test_crash_and_missing_answer_are_reported(self):
        self.activate("claude")
        # the stream ended without a result event: partial text is kept and flagged
        self.ask("[[scenario:noresult]] x", "turn may be incomplete")
        self.assertIn("partial thoughts", self.text())
        # the CLI died with an error: the user is told, with the CLI's own message
        before = self.text()
        self.ask("[[scenario:crash]] y", "⚠️")
        self.assertNotEqual(before, self.text())
        self.expect("fake crash")            # the CLI's message can come a moment after "⚠️"

    def test_attachment_is_saved_and_passed_to_the_agent(self):
        self.activate("claude")
        self.tg.push_document(self.uid, "data.csv", b"a,b\n1,2\n", caption="p-attach sum it")
        self.expect("Saved 1 file")
        self.expect("echo: p-attach sum it")
        prompt = self.calls("p-attach")[-1]["prompt"]
        self.assertIn("[Attached file saved at:", prompt)
        path = prompt.split("[Attached file saved at: ")[1].split("]")[0]
        with open(path, "rb") as f:
            self.assertEqual(f.read(), b"a,b\n1,2\n")
        self.assertTrue(path.startswith(os.path.realpath(self.bot.home)) or
                        path.startswith(self.bot.home))

    def test_free_edition_keeps_one_agent_per_chat(self):
        self.activate("claude")
        self.say("/codex")
        self.expect("free edition uses one agent")

    def test_stop_deactivates(self):
        self.activate("claude")
        self.say("/stop")
        self.expect("deactivated")
        self.say("p-after-stop")                 # a new task simply starts a new session
        self.expect("new session")
        self.expect("echo: p-after-stop")

    def test_too_long_prompt_is_refused(self):
        self.activate("claude")
        self.say("/whoami")                      # a message shorter than the burst threshold
        self.expect("chat_id")
        self.tg.push_document(self.uid, "x.txt", b"x", caption="y" * 40000)
        self.expect("Message too long")


class CodexFlow(BotTestCase):
    """`codex exec` (approvals off): the plain stream path."""
    EXTRA_ENV = {"TG_AGENT_APPROVALS": "0"}

    def test_codex_prompt_resume_and_tool(self):
        self.activate("codex")
        self.ask("p-cx1", "echo: p-cx1")
        first = self.calls("p-cx1")[-1]
        self.assertEqual(first["agent"], "codex")
        self.assertEqual(first["argv"][0], "exec")
        self.assertIn("--json", first["argv"])
        self.ask("p-cx2", "echo: p-cx2")
        second = self.calls("p-cx2")[-1]
        self.assertEqual(second["argv"][:3], ["exec", "resume", f"codex-sess-{first['pid']}"])
        self.ask("[[scenario:tool]] p-cx3", "The file looks fine.")
        self.assertIn("cat /tmp/example.py", self.text())

    def test_codex_logged_out_shows_only_the_login_notice(self):
        # live E2E: the raw "codex error: unexpected status 401 ..." came first
        self.activate("codex")
        self.say("[[scenario:unauth]] hi")
        self.expect("🔑")
        self.assertNotIn("401", self.text())

    def test_codex_status_shows_model(self):
        self.activate("codex")
        self.ask("p-cx-model", "echo: p-cx-model")
        self.assertIn("gpt-fake", self.text())


class CursorFlow(BotTestCase):
    def test_cursor_prompt_and_resume(self):
        self.activate("cursor")
        self.ask("p-cu1", "echo: p-cu1")
        first = self.calls("p-cu1")[-1]
        self.assertEqual(first["agent"], "cursor")
        self.assertNotIn("--force", first["argv"])            # approvals: not full-auto
        self.ask("p-cu2", "echo: p-cu2")
        self.assertEqual(self.calls("p-cu2")[-1]["session"], f"cursor-sess-{first['pid']}")


class BlockedActions(BotTestCase):
    """Cursor with the OS sandbox on runs `-p` and cannot ask while it runs: the bot shows
    what it skipped and "Allow and continue" resumes the same session with those actions
    allowed once."""
    EXTRA_ENV = {"TG_AGENT_SANDBOX": "1"}

    def run_blocked(self, agent):
        self.activate(agent)
        self.ask("[[scenario:block]] make it", "I could not run touch probe.txt")
        done = self.finished_prompts()
        self.expect("was not allowed to")
        self.expect("touch probe.txt")
        first = self.calls("scenario:block")[-1]
        self.click("ab:")
        self.expect("✅ Allowed: continuing")
        self.expect("echo: The owner approved the actions", timeout=15)
        cont = self.calls("owner approved")[-1]
        self.assertIn("touch probe.txt", cont["prompt"])
        self.tg.wait_for(lambda: self.finished_prompts() > done, 10, "continuation to end")
        self.assertEqual(cont["session"], f"{agent}-sess-{first['pid']}")   # same session
        return first, cont

    def test_cursor_allow_and_continue(self):
        first, cont = self.run_blocked("cursor")
        self.assertNotIn("--force", first["argv"])
        self.assertIn("--force", cont["argv"])

    def test_skip_keeps_restrictions(self):
        self.activate("cursor")
        self.ask("[[scenario:block]] make it", "I could not run touch probe.txt")
        mid, data = self.tg.wait_for(lambda: self.tg.find_button(self.uid, "ab:"), 10, "buttons")
        self.tg.push_callback(self.uid, data[:-1] + "n", mid)
        self.expect("❌ Skipped")
        self.ask("p-next", "echo: p-next")
        self.assertNotIn("--force", self.calls("p-next")[-1]["argv"])


class CodexLiveApprovals(BotTestCase):
    """Codex runs over its app-server: it asks in the chat while it runs and Allow
    continues the same turn (no restart, same session)."""

    def test_codex_asks_in_the_chat_and_continues_the_same_run(self):
        self.activate("codex")
        self.ask("p-cx0", "echo: p-cx0")
        first = self.calls("p-cx0")[-1]
        self.assertTrue(first.get("appserver"))
        self.say("[[scenario:block]] make it")
        self.expect("🔐 Codex wants to use Bash", timeout=10)
        self.expect("touch probe.txt", timeout=10)
        self.click("ap:", timeout=10)
        self.expect("ran: touch probe.txt", timeout=15)
        call = self.calls("scenario:block")[-1]
        self.assertTrue(call.get("appserver"))
        self.assertEqual(call["session"], first["session"])
        self.assertEqual(len(self.calls("scenario:block")), 1)   # one run, no restart
        self.assertNotIn("was not allowed to", self.text())

    def test_codex_denied_command_is_not_offered_again(self):
        self.activate("codex")
        done = self.finished_prompts()
        self.say("[[scenario:permrm]] clean")
        self.expect("rm -rf build", timeout=10)
        mid, data = self.tg.wait_for(lambda: self.tg.find_button(self.uid, "ap:"), 10, "buttons")
        self.tg.push_callback(self.uid, data[:-1] + "n", mid)
        self.expect("I could not run rm -rf build", timeout=15)
        self.tg.wait_for(lambda: self.finished_prompts() > done, 10, "run to end")
        self.assertNotIn("was not allowed to", self.text())


class CursorLiveApprovals(BotTestCase):
    """Cursor runs over ACP: it asks in the chat while it runs and Allow continues the
    same run (no restart, no second session)."""

    def test_cursor_asks_in_the_chat_and_continues_the_same_run(self):
        self.activate("cursor")
        self.ask("p-cu0", "echo: p-cu0")
        first = self.calls("p-cu0")[-1]
        self.say("[[scenario:block]] make it")
        self.expect("touch probe.txt", timeout=10)
        self.click("ap:", timeout=10)
        self.expect("ran: touch probe.txt", timeout=15)
        call = self.calls("scenario:block")[-1]
        self.assertTrue(call.get("acp"))
        self.assertEqual(call["session"], first["session"])
        self.assertNotIn("was not allowed to", self.text())


class DefaultAgent(BotTestCase):
    EXTRA_ENV = {"TG_AGENT_DEFAULT_AGENT": "codex"}

    def test_default_agent_needs_no_choice_and_blocks_others(self):
        self.activate("codex")
        self.ask("p-def", "echo: p-def")
        self.assertEqual(self.calls("p-def")[-1]["agent"], "codex")
        self.say("/claude")
        self.expect("free edition uses one agent")


class FreeNavigationIsPro(unittest.TestCase):
    def test_free_edition_refuses_to_start_with_free_navigation(self):
        bot = BotProcess({"TG_AGENT_FREE_NAVIGATION": "1"}, projects=False)
        try:
            with self.assertRaises(AssertionError) as cm:
                bot.start()
            self.assertIn("Free navigation is a Pro feature", str(cm.exception))
        finally:
            bot.close()


def _alive(pid):
    if os.name == "nt":                   # os.kill(pid, 0) would end the process there
        import subprocess
        out = subprocess.run(["tasklist", "/FI", f"PID eq {pid}", "/NH", "/FO", "CSV"],
                             capture_output=True, text=True).stdout
        return f'"{pid}"' in out
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    # a zombie (killed, not yet reaped by the bot) counts as stopped
    try:
        with open(f"/proc/{pid}/stat") as f:
            return f.read().split()[2] != "Z"
    except OSError:
        import subprocess
        st = subprocess.run(["ps", "-o", "stat=", "-p", str(pid)], capture_output=True, text=True)
        return bool(st.stdout.strip()) and not st.stdout.strip().startswith("Z")


class SecretCanary(BotTestCase):
    """The bot token is a canary: after real flows (tasks, tools, approvals, errors) it must
    not appear in anything the bot writes or hands to others."""

    def test_bot_token_never_leaks(self):
        from .harness import TOKEN
        self.activate("claude")
        self.ask("[[scenario:tool]] look", "The file looks fine.")
        self.ask("[[scenario:secret]] show", "keep it safe")
        self.say("[[scenario:perm]] push")
        self.click("ap:", timeout=10)
        self.expect("ran: git push origin main", timeout=15)
        self.say("/diag")
        self.expect("Audit log", timeout=15)
        texts = [str(c["params"].get("text", "")) + str(c["params"].get("caption", ""))
                 for c in self.tg.calls]
        self.assertFalse([t for t in texts if TOKEN in t], "token in a message to Telegram")
        for call in self.bot.agent_calls():
            self.assertNotIn(TOKEN, json.dumps(call["argv"]), "token in agent argv")
            self.assertFalse(call["sees_bot_token"], "token in agent environment")
        with open(self.bot.env["TG_AGENT_LOG"], encoding="utf-8") as f:
            self.assertNotIn(TOKEN, f.read(), "token in the audit log")
        self.assertNotIn(TOKEN, self.bot.output(), "token in the bot's own output")


class QuickButtons(BotTestCase):
    """The persistent keyboard under the text field: labels act as commands, typed text
    never does."""

    def test_buttons_are_shown_and_act_as_commands(self):
        self.activate("claude")
        self.say("/start")
        self.tg.wait_for(lambda: any((m["markup"] or {}).get("keyboard")
                                     for m in self.tg.chat_messages(self.uid)), 10, "keyboard")
        board = next(m["markup"] for m in self.tg.chat_messages(self.uid)
                     if (m["markup"] or {}).get("keyboard"))
        self.assertTrue(board["is_persistent"])
        self.say("[[scenario:slow]] wait")
        self.tg.wait_for(lambda: self.calls("scenario:slow"), 10, "slow agent start")
        self.say("⏹ Stop")
        self.expect("Interrupted")
        self.assertFalse(self.calls("⏹ Stop"))              # never sent to the agent
        self.say("🆕 New session")
        self.expect("New")
        self.assertFalse(self.calls("🆕 New session"))
