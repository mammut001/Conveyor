"""Chat-tier answer parsing and the history switch."""
from __future__ import annotations

import unittest

from handlers.chat import LastRequest, check_answer, history, pop_last, remember, reset, set_last


class EscalationTokenTests(unittest.TestCase):
    def test_token_is_recognised_with_the_case_and_spaces_that_are_stripped(self):
        for raw in ("[[ESCALATE]] need shell", "[[escalate]] need shell", "[[ ESCALATE ]] need shell"):
            with self.subTest(raw=raw):
                checked = check_answer(raw, set())
                self.assertTrue(checked.escalate)
                self.assertEqual(checked.reason, "need shell")
                self.assertEqual(checked.body, "")


class HistoryTurnsTests(unittest.TestCase):
    def setUp(self):
        reset()
        self.addCleanup(reset)

    def test_zero_turns_sends_no_earlier_turns_but_deep_still_finds_the_request(self):
        set_last("k", LastRequest(codex_prompt="查一下汇率", confirm=False))
        remember("k", "上一个问题", "上一个回答", 0)
        self.assertEqual(history("k", 0), [])
        self.assertEqual(pop_last("k").codex_prompt, "查一下汇率")

    def test_a_positive_limit_still_returns_recent_turns(self):
        remember("k", "问题", "回答", 2)
        self.assertEqual([m["content"] for m in history("k", 2)], ["问题", "回答"])


if __name__ == "__main__":
    unittest.main()
