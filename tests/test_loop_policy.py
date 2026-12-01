import unittest
from unittest.mock import Mock

from agent_core.loop_policy import (
    ToolCallLimitExceededError, ToolCallRepetitionGuard, TurnContinuationPolicy,
)
from agent_core.tools import ToolCall
from agent_core.turn_control import AgentCancelled, TurnControl


class LoopPolicyTest(unittest.TestCase):
    def setUp(self) -> None:
        self.control = TurnControl()
        self.guard = ToolCallRepetitionGuard(1)
        self.call = ToolCall("one", "echo", {"text": "same"})
        self.append = Mock()
        self.jobs = Mock(return_value=False)
        self.policy = TurnContinuationPolicy(
            self.control, self.guard, self.jobs, self.append,
        )

    def test_rejected_batch_does_not_commit_a_partial_count(self) -> None:
        with self.assertRaises(ToolCallLimitExceededError):
            self.guard.check((self.call, self.call))
        self.guard.check((self.call,))

    def test_job_result_resets_repetition_and_keeps_turn_open(self) -> None:
        self.guard.check((self.call,))
        self.jobs.return_value = True
        self.assertTrue(self.policy.after_response())
        self.guard.check((self.call,))
        self.assertTrue(self.control.steer("next", "continue"))

    def test_pending_jobs_do_not_hold_turn_open(self) -> None:
        self.assertFalse(self.policy.after_response())
        self.assertFalse(self.control.steer("late", "too late"))

    def test_cancel_before_completion_prevents_completion(self) -> None:
        self.control.cancel()
        with self.assertRaises(AgentCancelled):
            self.policy.after_response()
        self.append.assert_not_called()

    def test_steering_at_completion_is_consumed_before_closing(self) -> None:
        self.guard.check((self.call,))
        self.control.steer("steer", "one more thing")
        self.assertTrue(self.policy.after_response())
        self.guard.check((self.call,))
        self.assertFalse(self.policy.after_response())
        self.assertFalse(self.control.steer("late", "too late"))

    def test_external_cancel_at_finish_does_not_return_success(self) -> None:
        external = TurnControl()
        control = TurnControl(external)
        original_finish = control.finish

        def finish():
            external.cancel()
            return original_finish()

        control.finish = finish
        policy = TurnContinuationPolicy(control, self.guard, self.jobs, self.append)
        with self.assertRaises(AgentCancelled):
            policy.after_response()
