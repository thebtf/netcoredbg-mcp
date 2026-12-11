"""Offline controls for the fixture-side provider observations; no desktop or processes."""

import unittest

from .provider_attach_consumer import provider_transition


class ProviderTransitionTests(unittest.TestCase):
    def setUp(self):
        self.before = dict(pid=41, processStartTicks="6821", hwnd="400", sequence=7,
                           target="original", sibling="unchanged", keyEvents=3,
                           textInputEvents=1, siblingChanges=2)
        self.after = {**self.before, "sequence": 9, "target": "Ж😀"}

    def test_exact_literal_and_empty_value_preserve_original_observations(self):
        for value in ("Ж😀", ""):
            after = {**self.after, "target": value}
            evidence = provider_transition(self.before, after, value)
            self.assertEqual(evidence, {"before": self.before, "after": after})

    def test_installed_result_requires_the_exact_outcome_and_both_independent_witnesses(self):
        from .native_provider_fields import field_result

        witness = {"readOnlyWitness": "read-only witness", "headingWitness": ["Provider attach fixture"]}
        before = {**self.before, **witness}
        after = {**self.after, **witness}
        completed = {"status": "PASS", "effect_state": "completed", "verified": True, "reason": "verified"}
        self.assertEqual(field_result(completed, before, after, "Ж😀", "verified")["after"], after)
        for data, observed in (({**completed, "verified": False}, after), (completed, {**after, "headingWitness": []}),
                               (completed, {**after, "readOnlyWitness": "changed"}), (completed, {**after, "target": "old"})):
            with self.subTest(data=data, observation=observed), self.assertRaises(ValueError):
                field_result(data, before, observed, "Ж😀", "verified")
        refused = {"status": "BLOCKED", "effect_state": "not_started", "verified": False, "reason": "value_unsupported"}
        unchanged = {**before, "sequence": 9}
        self.assertEqual(field_result(refused, before, unchanged, "forbidden", "value_unsupported")["after"], unchanged)
        with self.assertRaises(ValueError):
            field_result(refused, before, unchanged, "forbidden", "target_unavailable")
        with self.assertRaises(ValueError):
            field_result(refused, before, after, "Ж😀", "value_unsupported")

    def test_read_checks_the_field_and_observed_selection_not_just_a_pass_flag(self):
        from .native_provider_reads import check_read

        before = {**self.before, "target": "initial target", "selectionStart": 1, "selectionLength": 4,
                  "selectedText": "niti", "fieldFocused": False}
        after = {**before, "sequence": 10}
        selection = {"start": 1, "end": 5, "selected_text": "niti"}
        good = {"status": "PASS", "value": "initial target", "enabled": True, "visible": True,
                "focus_within": False, "selection": selection}
        check_read("state", good, before, after, False)
        for invalid in ({**good, "selection": {**selection, "start": 0}}, {**good, "focus_within": True},
                        {**good, "value": "initial sibling"}):
            with self.assertRaises(ValueError):
                check_read("state", invalid, before, after, False)
        with self.assertRaises(ValueError):
            check_read("alias", good, before, {**after, "selectedText": "other"}, False)
        with self.assertRaises(ValueError):
            check_read("exact", {"status": "PASS", "matched": True}, before, after, True)

    def test_historical_scoped_read_timeout_does_not_pass_for_native_or_changed_witness(self):
        from .native_provider_reads import read_observation

        before = {**self.before, "selectionStart": 1, "selectionLength": 4, "selectedText": "rigi"}
        after = {**before, "sequence": 9}
        error = {"error": "timed out"}
        self.assertEqual(read_observation("selector", error, before, after, True, published=True), error)
        for args, fallback, published in ((error, True, False), (error, False, True),
                                          ({"data": error}, True, True)):
            with self.subTest(args=args, fallback=fallback, published=published), self.assertRaises(ValueError):
                read_observation("selector", args, before, after, fallback, published=published)
        with self.assertRaises(ValueError):
            read_observation("selector", error, before, {**after, "target": "changed"}, True, published=True)

    def test_explicit_error_cannot_pass_with_otherwise_valid_read_data(self):
        from .native_provider_reads import read_observation

        before = {**self.before, "selectionStart": 1, "selectionLength": 4, "selectedText": "rigi"}
        after = {**before, "sequence": 9}
        valid = {"text": before["target"], "source": "ValuePattern", "status": "PASS"}
        self.assertEqual(read_observation("read", {"data": valid}, before, after, True, published=True), valid)
        with self.assertRaisesRegex(ValueError, "explicit provider error"):
            read_observation("selector", {"data": valid, "error": "timed out"}, before, after, True, published=True)

    def test_read_parity_keeps_truncation_visible_but_normalizes_local_focus(self):
        from .native_provider_reads import compare_cell

        good = {"text": "original", "source": "ValuePattern", "status": "PASS"}
        published = {"read": good, "state": {"focus_within": False}}
        native = {"read": good, "state": {"focus_within": True}}
        compare_cell("primary-launch", {"published": published, "native": native})
        native["read"] = {**good, "truncated": True}
        with self.assertRaisesRegex(ValueError, "primary-launch/read responses differ"):
            compare_cell("primary-launch", {"published": published, "native": native})

    def test_clipboard_rejects_stale_or_unbound_hosted_admission(self):
        from .native_provider_clipboard import require_host_admission

        env = {"GITHUB_JOB": "parity", "GITHUB_SHA": "a" * 40, "GITHUB_RUN_ID": "4",
               "GITHUB_RUN_ATTEMPT": "2", "PROVIDER_CLIPBOARD_SESSION": "3",
               "PROVIDER_CLIPBOARD_STATION": "WinSta0"}
        proof = dict(job="parity", sourceSha="a" * 40, runId=4, runAttempt=2, sessionId=3,
                     consoleSessionId=3, station="WinSta0", desktop="Default", clientProtocol=0,
                     topologyEligible=True, interactiveToken=True, userInteractive=True, batchToken=False,
                     clipboardOpened=False, accessorIdentitiesProven=False)
        require_host_admission(proof, env)
        for key, value in (("runAttempt", 1), ("sourceSha", "b" * 40), ("job", "clipboard-preflight"),
                           ("sessionId", 4), ("consoleSessionId", 4), ("clientProtocol", 2),
                           ("clipboardOpened", True), ("topologyEligible", False)):
            with self.subTest(key=key), self.assertRaises(ValueError):
                require_host_admission({**proof, key: value}, env)

    def test_release_stop_ack_is_not_native_detach_evidence(self):
        from .native_provider_fields import check_stop

        released = {"state": "idle", "data": {"success": True}}
        native = {"state": "unknown", "error": "CLR detach is unconfirmed; the attach owner is retained until safe cleanup."}
        check_stop(released, launched=False, published=True)
        check_stop(native, launched=False, published=False)
        for response, published in ((released, False), (native, True), ({"state": "idle"}, True)):
            with self.subTest(response=response), self.assertRaises(ValueError):
                check_stop(response, launched=False, published=published)

    def test_native_staged_adapter_stop_is_not_confirmation_of_detach(self):
        from .native_provider_fields import check_stop

        stopped = {"state": "idle", "next_actions": ["start_debug", "attach_debug", "get_progress"],
                   "message": "Debugger adapter stopped; CLR detach is unconfirmed.", "data": {"success": True}}
        check_stop(stopped, launched=False, published=False, native=True)
        for changed in ({"message": "detach observed"}, {"data": {"success": False}}, {"error": "unsafe"}):
            with self.subTest(changed=changed), self.assertRaises(ValueError):
                check_stop({**stopped, **changed}, launched=False, published=False, native=True)
        with self.assertRaises(ValueError):
            check_stop(stopped, launched=False, published=False)

    def test_stale_changed_or_incomplete_receiver_is_not_evidence(self):
        for key, value in (("pid", 42), ("processStartTicks", "6822"), ("hwnd", "401"),
                           ("sequence", 7), ("sequence", 6), ("target", "other"),
                           ("sibling", "other"), ("keyEvents", 4), ("textInputEvents", 2),
                           ("siblingChanges", 3), ("siblingChanges", 0), ("keyEvents", True)):
            with self.subTest(key=key, value=value), self.assertRaises(ValueError):
                provider_transition(self.before, {**self.after, key: value}, "Ж😀")
        for key in ("keyEvents", "textInputEvents", "siblingChanges"):
            before, after = self.before.copy(), self.after.copy()
            del before[key], after[key]
            with self.subTest(key=key, side="before"), self.assertRaises(ValueError):
                provider_transition(before, self.after, "Ж😀")
            with self.subTest(key=key, side="after"), self.assertRaises(ValueError):
                provider_transition(self.before, after, "Ж😀")
