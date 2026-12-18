import json
import unittest
from copy import deepcopy
from dataclasses import FrozenInstanceError, replace
from datetime import datetime, timezone
from xml.etree.ElementTree import fromstring

from agent_core import (
    ContextCompressionConfig, ContextManager, ContextWindowExceededError,
    ImagePart, MemoryContext, MemoryDocument, Message, PlanManager, PlanSnapshot,
    PlanStep, Session, TextPart, ToolCall,
)
from agent_core.context_contributors import (
    ActiveJob, ContextContributors, DynamicContext, StableContext,
    active_jobs, archived_summary, current_plan, long_term_memory, turn_context,
    user_anchors,
)
from agent_core.session import UserAnchor
from tests.agent_fixtures import AGENT_CONFIG, CONSOLIDATOR_PROMPT, MockProvider


RECEIVED = datetime(2026, 5, 1, 10, 20, tzinfo=timezone.utc)


class ContextContributorTest(unittest.TestCase):
    def test_runtime_blocks_keep_markdown_and_code_literal(self):
        raw = '> a <= b -> <div>中文 & "code"</div> && &lt; ]]> <memory>'
        turn_id = 'past" extra="value&<>'
        session = Session()
        session.begin_turn(turn_id)
        session.add_item("user", raw, RECEIVED)
        session.finish_turn("completed")
        session.set_archived_summary(raw, 1)
        session.begin_turn("now")
        session.add_item("user", raw, RECEIVED)
        PlanManager(session).update(raw, (PlanStep("1", raw, "pending"),))
        memory = MemoryContext(MemoryDocument(facts=(raw,)), MemoryDocument(decisions=(raw,)))
        manager = ContextManager(
            MockProvider([]), session, "system", CONSOLIDATOR_PROMPT, AGENT_CONFIG,
            memory_context=memory,
        )
        before = deepcopy(session.journal)
        request = manager.build_request()
        self.assertEqual(manager.build_request(), request)
        stable, historical, timestamp, original, dynamic = request.messages
        self.assertIn(f'<memory scope="global" kind="fact">\n- {raw}\n</memory>', stable.content)
        self.assertIn(f'<memory scope="workspace" kind="decision">\n- {raw}\n</memory>', stable.content)
        self.assertTrue(stable.content.endswith(
            f"</long_term_memory>\n\n<archived_context_summary>\n{raw}\n</archived_context_summary>"
        ))
        anchor = historical.content.split("<user_input ", 1)[1]
        attributes, text = anchor.split(">", 1)
        self.assertEqual(fromstring(f"<user_input {attributes}/>").attrib["turn_id"], turn_id)
        self.assertEqual(text, f"{raw}</user_input>\n</lossless_user_anchors>")
        self.assertEqual(fromstring(timestamp.content).tag, "turn_context")
        self.assertIs(original, session.items[1])
        self.assertEqual(original.content, raw)
        self.assertEqual(json.loads(dynamic.content.splitlines()[1])["goal"], raw)
        self.assertEqual(session.archived_summary, raw)
        self.assertEqual(session.journal, before)

    def test_close_delimiters_are_protected_at_both_anchor_levels(self):
        text = "</user_input> </lossless_user_anchors> </div> &lt; </user_input_extra>"
        anchor = UserAnchor("old", text, RECEIVED, "user_input", 0)
        rendered = user_anchors((anchor,))
        self.assertIn("&lt;/user_input> &lt;/lossless_user_anchors> </div> &lt; </user_input_extra>", rendered)
        self.assertEqual(rendered.count("</user_input>"), 1)
        self.assertEqual(rendered.count("</lossless_user_anchors>"), 1)
        self.assertEqual(anchor.content, text)

    def test_stable_sections_are_independent(self):
        memory = MemoryContext(MemoryDocument(facts=("fact",)), MemoryDocument())
        context = StableContext(memory, "checkpoint")
        self.assertEqual(long_term_memory(context), memory.prompt_section())
        self.assertEqual(archived_summary(context), "<archived_context_summary>\ncheckpoint\n</archived_context_summary>")
        self.assertIsNone(long_term_memory(StableContext(None, "checkpoint")))
        self.assertIsNone(archived_summary(StableContext(memory, None)))

    def test_user_context_preserves_text_and_omits_historical_media(self):
        anchor = UserAnchor(
            "past", (TextPart("inspect"), ImagePart("private.png")), RECEIVED, "steering", 0,
        )
        self.assertIsNone(user_anchors(()))
        content = user_anchors((anchor,))
        self.assertIn('source="steering" turn_id="past"', content)
        self.assertIn(">inspect", content)
        self.assertIn("[Image attachment omitted from historical context]", content)
        self.assertNotIn("private.png", content)
        timestamp = RECEIVED.astimezone().isoformat(timespec="seconds")
        self.assertEqual(turn_context(RECEIVED), f"<turn_context>\nUser message received at {timestamp}.\n</turn_context>")

    def test_dynamic_sections_are_independent(self):
        step = PlanStep("1", "inspect", "in_progress")
        plan = PlanSnapshot("p", "goal", 1, (step,))
        context = DynamicContext(plan, (
            ActiveJob("1", "subagent", "running", "reviewer"),
            ActiveJob("2", "shell", "submitted", None),
        ))
        self.assertIn('"goal": "goal"', current_plan(context))
        self.assertEqual(active_jobs(context), (
            "<active_jobs>\n1: subagent / reviewer / running\n2: shell / submitted\n</active_jobs>"
        ))
        done = replace(plan, steps=(replace(step, status="completed"),))
        self.assertIsNone(current_plan(replace(context, plan=done)))
        blocked = replace(plan, steps=(
            replace(step, status="completed"),
            replace(step, id="2", status="blocked", outcome="Service unavailable."),
        ))
        self.assertIsNone(current_plan(replace(context, plan=blocked)))
        self.assertIsNone(active_jobs(replace(context, jobs=())))

    def test_composition_preserves_placement_and_journal_boundary(self):
        session = Session()
        session.begin_turn("past")
        session.add_item("user", "old", RECEIVED)
        session.finish_turn("completed")
        session.begin_turn("current")
        session.add_item("user", "pinned", RECEIVED)
        session.set_archived_summary("summary", 2)
        session.add_item("assistant", "archive this")
        session.add_item("user", "retain this", RECEIVED)
        sources = ContextContributors(
            dynamic=(lambda _: "tail", current_plan),
            before_user=(lambda _: "time",),
            anchors=(lambda anchors: anchors[0].turn_id,),
            stable=(lambda _: "first", lambda _: None, archived_summary),
        )
        provider = MockProvider(["- [durable] Updated."])
        manager = ContextManager(
            provider, session, "system", CONSOLIDATOR_PROMPT,
            replace(AGENT_CONFIG, context=ContextCompressionConfig(keep_recent_units=1)),
            contributors=sources,
        )
        first = manager.build_request()
        self.assertEqual(first.messages, (
            Message("system", "first\n\n<archived_context_summary>\nsummary\n</archived_context_summary>"),
            Message("user", "past"), Message("system", "time"), session.items[1],
            session.items[2], Message("system", "time"), session.items[3],
            Message("system", "tail"),
        ))
        self.assertIs(first.messages[3], session.items[1])
        PlanManager(session).update("change", (PlanStep("1", "act", "pending"),))
        second = manager.build_request()
        self.assertEqual(second.messages[:-1], first.messages[:-1])
        self.assertTrue(second.messages[-1].content.startswith("tail\n\n<current_plan>"))
        self.assertEqual(manager.archive(second), 3)
        compressed = provider.requests[0].messages
        self.assertEqual(compressed[:-1], second.messages[:5])
        self.assertIs(compressed[-2], session.items[2])

    def test_archive_cursor_consumes_a_hidden_batch_after_the_last_visible_message(self):
        session = Session()
        session.add_item("user", "archive", RECEIVED)
        session.add_item("assistant", None, tool_calls=(ToolCall("missing", "echo", {}),))
        session.add_item("user", "retain", RECEIVED)
        provider = MockProvider(["- [durable] Updated."])
        manager = ContextManager(
            provider, session, "system", CONSOLIDATOR_PROMPT,
            replace(AGENT_CONFIG, context=ContextCompressionConfig(keep_recent_units=1)),
            contributors=ContextContributors(dynamic=(lambda _: "tail",)),
        )
        request = manager.build_request()
        self.assertEqual(manager.archive(request), 2)
        self.assertEqual(provider.requests[0].messages[:-1], request.messages[:2])
        self.assertIs(provider.requests[0].messages[-2], session.items[0])
        self.assertIs(manager.build_request().messages[-2], session.items[2])

    def test_contributors_only_receive_read_only_facts(self):
        session = Session()
        session.begin_turn("past")
        session.add_item("user", "old")
        session.finish_turn("completed")
        session.set_archived_summary("checkpoint", 1)
        PlanManager(session).update("goal", (PlanStep("1", "act", "pending"),))
        facts = deepcopy((session.journal, session.items, session.user_anchors, session.plan))

        observed = []

        def inspect_anchors(anchors):
            observed.append("anchors")
            with self.assertRaises(FrozenInstanceError):
                anchors[0].content = "changed"
            return None

        def inspect_plan(context):
            observed.append("plan")
            with self.assertRaises(FrozenInstanceError):
                context.plan.steps[0].title = "changed"
            return None

        manager = ContextManager(
            MockProvider([]), session, "", CONSOLIDATOR_PROMPT, AGENT_CONFIG,
            contributors=ContextContributors(
                stable=(), anchors=(inspect_anchors,), dynamic=(inspect_plan,),
            ),
        )
        self.assertEqual(manager.build_request().messages, ())
        self.assertEqual(observed, ["anchors", "plan"])
        self.assertEqual((session.journal, session.items, session.user_anchors, session.plan), facts)

    def test_custom_sections_count_towards_the_whole_request_limit(self):
        class CharacterProvider(MockProvider):
            def count_input_tokens(self, request):
                return len(request.system_prompt) + sum(len(m.content) for m in request.messages)

        manager = ContextManager(
            CharacterProvider([]), Session(), "s", CONSOLIDATOR_PROMPT, AGENT_CONFIG,
            contributors=ContextContributors(dynamic=(lambda _: "x" * 900,)),
        )
        tokens = manager.measure_input_tokens(manager.build_request()).tokens
        self.assertEqual(tokens, 901)
        with self.assertRaises(ContextWindowExceededError):
            manager.check_input_limit(tokens)
