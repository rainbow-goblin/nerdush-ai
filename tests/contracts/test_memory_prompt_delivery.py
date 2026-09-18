import unittest

from nerdush.contracts.base import digest
from nerdush.contracts.invariants import check_delivery, check_persisted, check_prompt
from nerdush.contracts.memory import check_memory_append
from nerdush.contracts.persistence import DeliveryPart
from nerdush.contracts.prompting import DynamicBlock, ToolSchema
from tests.contracts.fixtures import fixture, issue, payload


class MemoryPromptDeliveryTests(unittest.TestCase):
    def setUp(self):
        self.f = fixture()

    def test_append_validated_pair_to_l1(self):
        f = self.f
        memory = f.memory.model_copy(update={"turns": f.memory.turns + (f.persisted.canonical,)})
        check_memory_append(f.memory, memory)
        self.assertEqual(memory.turns[-1].user_text, f.turn.user_text)
        self.assertEqual(memory.turns[-1].assistant_text, f.outcome.draft.text)

    def test_e_to_d_then_new_e_without_dynamic_tool_history(self):
        f = self.f
        memory = f.memory.model_copy(update={"turns": f.memory.turns + (f.persisted.canonical,)})
        turn = f.turn.model_copy(update={"turn_id": "turn-2", "request_key": "request-2", "user_text": "And their logs?",
                                         "memory_snapshot_digest": memory.fingerprint()})
        plan = f.plan.model_copy(update={"turn_id": turn.turn_id, "input_digest": turn.fingerprint(),
                                         "memory_snapshot_digest": memory.fingerprint()})
        prompt = f.prompt.model_copy(update={"turn_id": turn.turn_id, "history": memory.turns, "current_user_text": turn.user_text,
                                             "dynamic_suffix": (DynamicBlock(kind="request", text="New suffix"),)})
        check_prompt(turn, memory, plan, prompt)
        self.assertEqual(prompt.history[:-1], f.prompt.history)
        self.assertNotEqual(prompt.logical_prefix_digest, f.prompt.logical_prefix_digest)
        self.assertNotIn("dynamic_suffix", type(prompt.history[-1]).model_fields)

    def test_l1_rewrite_rejected(self):
        changed = self.f.prior.model_copy(update={"assistant_text": "Rewritten history"})
        with self.assertRaises(ValueError):
            check_memory_append(self.f.memory, self.f.memory.model_copy(update={"turns": (changed,)}))

    def test_l1_truncation_inside_active_segment_rejected(self):
        with self.assertRaises(ValueError):
            check_memory_append(self.f.memory, self.f.memory.model_copy(update={"turns": ()}))

    def test_stable_l2_snapshot_cannot_change_as_archive_job_finishes(self):
        for update in ({"stable_snapshot_id": "new-snapshot"}, {"stable_catalog": self.f.ref("replacement")}):
            with self.subTest(update=update), self.assertRaises(ValueError):
                check_memory_append(self.f.memory, self.f.memory.model_copy(update=update))

    def test_dynamic_l2_and_l3_may_change_without_mutating_stable_l2(self):
        changed = self.f.memory.model_copy(update={"dynamic_state": payload({"latest": "update"}),
                                                  "retrieved_segments": (self.f.ref("retrieved", "archive"),)})
        check_memory_append(self.f.memory, changed)

    def test_history_gap_and_duplicate_rejected(self):
        for addition in (self.f.prior, self.f.persisted.canonical.model_copy(update={"sequence": 3})):
            with self.subTest(addition=addition), self.assertRaises(ValueError):
                self.f.memory.model_copy(update={"turns": (self.f.prior, addition)})

    def test_scope_and_segment_switch_are_not_append_operations(self):
        for update in ({"segment_id": "next-segment"},):
            with self.assertRaises(ValueError):
                check_memory_append(self.f.memory, self.f.memory.model_copy(update=update))

    def test_raw_tool_message_cannot_be_a_canonical_turn(self):
        with self.assertRaises(ValueError):
            self.f.memory.model_copy(update={"turns": (self.f.tool_result,)})

    def test_e_and_f_are_excluded_from_logical_prefix(self):
        f = self.f
        changed = f.prompt.model_copy(update={"current_user_text": "Different E", "dynamic_suffix": (
            DynamicBlock(kind="knowledge", text="New RAG content"),)})
        self.assertEqual(changed.logical_prefix_digest, f.prompt.logical_prefix_digest)

    def test_system_tools_catalog_history_change_prefix(self):
        tool = ToolSchema(name="monitoring.read", description="Read", arguments=payload({"type": "object"}))
        for update in ({"system_text": "Different policy"}, {"tools": (tool,)},
                       {"stable_catalog_text": "Changed C"}, {"history": ()}):
            with self.subTest(update=update):
                self.assertNotEqual(self.f.prompt.logical_prefix_digest,
                                    self.f.prompt.model_copy(update=update).logical_prefix_digest)

    def test_provider_and_model_failover_change_cache_lineage(self):
        for update in ({"provider_id": "fallback"}, {"model_id": "fallback"}):
            with self.subTest(update=update):
                prompt = self.f.prompt.model_copy(update={"lineage": self.f.prompt.lineage.model_copy(update=update)})
                self.assertNotEqual(prompt.logical_prefix_digest, self.f.prompt.logical_prefix_digest)

    def test_each_candidate_must_fit_its_own_context_window(self):
        for update in ({"context_window_tokens": 1500}, {"estimated_input_tokens": 1001}):
            with self.subTest(update=update), self.assertRaises(ValueError):
                self.f.prompt.model_copy(update=update)

    def test_current_turn_cannot_already_be_in_history(self):
        with self.assertRaises(ValueError):
            self.f.prompt.model_copy(update={"history": (self.f.persisted.canonical,)})

    def test_prompt_c_must_match_frozen_artifact_content(self):
        prompt = self.f.prompt.model_copy(update={"stable_catalog_text": "Async mutation of C"})
        with self.assertRaises(ValueError):
            check_prompt(self.f.turn, self.f.memory, self.f.plan, prompt)

    def test_prompt_cannot_rewrite_current_user_or_history(self):
        for update in ({"current_user_text": "Different question"}, {"history": ()}):
            with self.subTest(update=update), self.assertRaises(ValueError):
                check_prompt(self.f.turn, self.f.memory, self.f.plan, self.f.prompt.model_copy(update=update))

    def test_commit_requires_intake_memory_compare_and_swap_digest(self):
        with self.assertRaises(ValueError):
            self.f.commit.model_copy(update={"expected_memory_digest": "0" * 64})

    def test_receipt_cannot_change_canonical_answer(self):
        canonical = self.f.persisted.canonical.model_copy(update={"assistant_text": "Changed after validation"})
        with self.assertRaises(ValueError):
            check_persisted(self.f.commit, self.f.persisted.model_copy(update={"canonical": canonical}))

    def test_receipt_cannot_claim_a_different_commit(self):
        with self.assertRaises(ValueError):
            check_persisted(self.f.commit, self.f.persisted.model_copy(update={"commit_digest": "0" * 64}))

    def test_pending_commit_is_not_a_sent_delivery(self):
        self.assertEqual(self.f.delivery.status, "pending")
        with self.assertRaises(ValueError):
            self.f.delivery.model_copy(update={"status": "sent"})

    def test_sent_requires_remote_acknowledgement(self):
        part = self.f.delivery.parts[0]
        with self.assertRaises(ValueError):
            part.model_copy(update={"status": "sent", "attempts": 1})
        sent = part.model_copy(update={"status": "sent", "attempts": 1, "remote_ack": "remote:1"})
        delivery = self.f.delivery.model_copy(update={"status": "sent", "parts": (sent,)})
        check_delivery(self.f.turn, self.f.persisted, delivery)

    def test_partial_delivery_tracks_each_part(self):
        part = self.f.delivery.parts[0].model_copy(update={"status": "sent", "attempts": 1, "remote_ack": "remote:1"})
        pending = DeliveryPart(part_id="part:2", content_digest=digest("second chunk"), status="pending", attempts=0)
        delivery = self.f.delivery.model_copy(update={"status": "partial", "parts": (part, pending)})
        self.assertEqual(delivery.parts[1].attempts, 0)

    def test_unknown_send_result_never_becomes_sent(self):
        part = self.f.delivery.parts[0].model_copy(update={"status": "unknown", "attempts": 1, "problem": issue("timeout")})
        delivery = self.f.delivery.model_copy(update={"status": "unknown", "parts": (part,)})
        with self.assertRaises(ValueError):
            delivery.model_copy(update={"status": "sent"})

    def test_wrong_delivery_destination_or_receipt_rejected(self):
        for update in ({"destination": "wrong-chat"}, {"persisted_turn_digest": "0" * 64}):
            with self.subTest(update=update), self.assertRaises(ValueError):
                check_delivery(self.f.turn, self.f.persisted, self.f.delivery.model_copy(update=update))

    def test_reused_request_key_does_not_hide_wrong_turn(self):
        other = self.f.turn.model_copy(update={"turn_id": "different-turn"})
        with self.assertRaises(ValueError):
            check_delivery(other, self.f.persisted, self.f.delivery)
