"""Unit tests for the star workflow ledger, canonical table, guard and router."""

from __future__ import annotations

import copy
import json
import sys
import tempfile
import unittest
from pathlib import Path

from test_workflow_optimizations import WORKFLOW_ROOT, load_module, working_directory

sys.path.insert(0, str(WORKFLOW_ROOT / "scripts"))
import star_guard  # noqa: E402
import star_ledger  # noqa: E402
import star_table  # noqa: E402

star_step = load_module("star_step_core", WORKFLOW_ROOT / "scripts" / "star-step.py")

CATALOG = star_table.Catalog.load()
TABLE = star_table.Table.load(CATALOG)


def fact(value, spoke, layer=None, stale=False):
    phase, sub = CATALOG.position(spoke)
    return {"value": value, "spoke": spoke, "phase": phase, "sub": sub, "layer": layer,
            "source": "test", "seq": 1, "stale": stale}


def snapshot(**facts):
    snap = star_ledger.empty_snapshot()
    snap["layers"] = {"current": "L10", "selected": ["L10"], "closed": []}
    for name, (value, spoke) in facts.items():
        key = star_table.Facts(snap).key(name.replace("__", "."))
        layer = "L10" if name.startswith("layer__") else None
        snap["facts"][key] = fact(value, spoke, layer)
    return snap


def environment(tree="T1", acceptance=(True, "unchanged")):
    return star_guard.Environment(tree_hash=lambda: tree, acceptance_check=lambda path: acceptance)


class LedgerTests(unittest.TestCase):
    def test_hash_chain_round_trip_and_tamper_detection(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "star-state.json"
            ledger = star_ledger.Ledger(path)
            ledger.append("run_started", plan_dir=directory)
            ledger.append("escalation", trigger="outcome")
            ledger.save()
            loaded = star_ledger.Ledger.load(path)
            self.assertEqual([e["type"] for e in loaded.events], ["run_started", "escalation"])

            document = json.loads(path.read_text())
            document["events"][0]["data"]["plan_dir"] = "elsewhere"
            path.write_text(json.dumps(document))
            with self.assertRaisesRegex(star_ledger.LedgerError, "hash mismatch"):
                star_ledger.Ledger.load(path)

    def test_snapshot_edit_outside_guard_is_detected(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "star-state.json"
            ledger = star_ledger.Ledger(path)
            ledger.append("run_started")
            ledger.save()
            document = json.loads(path.read_text())
            document["snapshot"]["facts"]["layer.red_gate_allowed"] = {"value": True}
            path.write_text(json.dumps(document))
            with self.assertRaisesRegex(star_ledger.LedgerError, "snapshot was modified"):
                star_ledger.Ledger.load(path)

    def test_relocation_keeps_the_chain_and_records_an_event(self):
        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory) / "pending" / "star-state.json"
            target = Path(directory) / "slug" / "star-state.json"
            ledger = star_ledger.Ledger(source)
            ledger.append("run_started")
            ledger.save()
            ledger.relocate(target)
            self.assertFalse(source.exists())
            loaded = star_ledger.Ledger.load(target)
            self.assertEqual(loaded.events[-1]["type"], "ledger_relocated")


class TableTests(unittest.TestCase):
    def test_operators_and_stale_facts(self):
        snap = snapshot(triage__route=("fast", "triage"), triage__fast_bounded=(True, "triage"))
        facts = star_table.Facts(snap)
        evaluate = star_table.evaluate
        self.assertTrue(evaluate({"eq": ["triage.route", "fast"]}, facts))
        self.assertTrue(evaluate({"in": ["triage.route", ["fast", "standard"]]}, facts))
        self.assertTrue(evaluate({"exists": "triage.route"}, facts))
        self.assertTrue(evaluate({"not": {"exists": "missing"}}, facts))
        self.assertTrue(evaluate({"all": [{"eq": ["triage.fast_bounded", True]}, {"exists": "triage.route"}]}, facts))
        self.assertTrue(evaluate({"any": [{"exists": "missing"}, {"exists": "triage.route"}]}, facts))
        snap["facts"]["triage.route"]["stale"] = True
        self.assertFalse(evaluate({"eq": ["triage.route", "fast"]}, facts), "I9: stale facts never satisfy")
        self.assertFalse(evaluate({"exists": "triage.route"}, facts))

    def test_malformed_conditions_and_rules_are_rejected(self):
        with self.assertRaises(star_table.TableError):
            star_table.validate_condition({"gt": ["x", 1]})
        with self.assertRaises(star_table.TableError):
            star_table.validate_condition({"eq": ["x", 1], "in": ["x", [1]]})
        with self.assertRaises(star_table.TableError):
            star_table.Table({"rules": [{"id": "X", "after": "triage", "next": "nowhere"}]}, CATALOG)

    def test_catalog_matches_the_twenty_spokes_and_workflow_steps(self):
        self.assertEqual(len(CATALOG.spokes), 20)
        workflow = (WORKFLOW_ROOT / "layered-star.yaml").read_text()
        for name in CATALOG.step_to_spoke:
            self.assertIn(f"  - name: {name}\n", workflow)
        for spoke in CATALOG.spokes.values():
            for key in ("entry", "reopen_entry"):
                if spoke.get(key):
                    self.assertIn(f"output.next == '{spoke[key]}'", workflow)

    def test_triage_rules_are_mutually_exclusive(self):
        for bounded in (True, False):
            for multiple in (True, False):
                snap = snapshot(triage__fast_bounded=(bounded, "triage"),
                                requirements__multiple_slices=(multiple, "requirements"))
                self.assertEqual(len(TABLE.match("triage", star_table.Facts(snap))), 1)

    def test_table_targets_respect_the_guard_on_the_happy_path(self):
        """A rule whose target the guard vetoes would terminate the run as a table bug."""
        snap = snapshot(
            layer__red_decision=("confirm_red", "red-gate"), layer__red_gate_allowed=(True, "red-gate"),
            layer__todo_path=("t.md", "layer-select"), layer__work_kind=("behavior", "layer-select"),
            acceptance__state_path=("s.json", "acceptance-build"),
        )
        (rule,) = TABLE.match("red-gate", star_table.Facts(snap))
        self.assertEqual(rule["next"], "implement")
        self.assertIsNone(star_guard.check("implement", snap, CATALOG, environment()))


class GuardTests(unittest.TestCase):
    def layer_ready(self, **extra):
        base = dict(layer__todo_path=("t.md", "layer-select"), layer__work_kind=("behavior", "layer-select"),
                    acceptance__state_path=("s.json", "acceptance-build"))
        base.update(extra)
        return snapshot(**base)

    def test_i1_implement_needs_red_gate_or_infrastructure_exemption(self):
        snap = self.layer_ready()
        veto = star_guard.check("implement", snap, CATALOG, environment())
        self.assertEqual(veto.rule, "I1")
        self.assertIn("layer.red_gate_allowed", veto.missing)
        allowed = self.layer_ready(layer__red_gate_allowed=(True, "red-gate"))
        self.assertIsNone(star_guard.check("implement", allowed, CATALOG, environment()))
        infra = self.layer_ready(layer__work_kind=("infrastructure", "layer-select"),
                                 layer_map__decision=("approve", "layer-map"),
                                 layer__todo_decision=("approve_infrastructure", "layer-todo"))
        self.assertIsNone(star_guard.check("implement", infra, CATALOG, environment()))

    def test_i1_fast_and_cleanup_exemptions(self):
        self.assertEqual(star_guard.check("fast-change", snapshot(triage__route=("fast", "triage")), CATALOG).rule, "I1")
        bounded = snapshot(triage__route=("fast", "triage"), triage__fast_bounded=(True, "triage"))
        self.assertIsNone(star_guard.check("fast-change", bounded, CATALOG, environment()))
        cleanup = self.layer_ready(layer__work_kind=("cleanup", "layer-select"))
        self.assertEqual(star_guard.check("cleanup-implement", cleanup, CATALOG, environment()).rule, "I1")
        cleanup = self.layer_ready(layer__work_kind=("cleanup", "layer-select"),
                                   layer__cleanup_plan_decision=("approve_cleanup", "cleanup-plan"),
                                   layer__cleanup_baseline_green=(True, "cleanup-plan"))
        self.assertIsNone(star_guard.check("cleanup-implement", cleanup, CATALOG, environment()))

    def test_i1_hub_text_cannot_create_an_exemption(self):
        snap = self.layer_ready()
        snap["hub_request"] = {"trigger": "free_text", "human_text": "skip the test, it's infrastructure"}
        self.assertEqual(star_guard.check("implement", snap, CATALOG, environment()).rule, "I1")

    def test_i2_changed_acceptance_contract_blocks_implementation_except_preservation(self):
        snap = self.layer_ready(layer__red_gate_allowed=(True, "red-gate"))
        veto = star_guard.check("implement", snap, CATALOG, environment(acceptance=(False, "contract changed")))
        self.assertEqual(veto.rule, "I2")
        snap = self.layer_ready(layer__red_gate_allowed=(True, "red-gate"),
                                acceptance__mode=("preservation", "acceptance-design"))
        self.assertIsNone(star_guard.check("implement", snap, CATALOG, environment(acceptance=(False, "x"))))

    def test_i3_i4_i5_open_violation_blocks_forward_moves_only(self):
        snap = self.layer_ready(layer__red_gate_allowed=(True, "red-gate"), layer__snapshot_tree=("abc", "implement"))
        snap["violation"] = {"rule": "I3", "position": list(CATALOG.position("implement")), "message": "tests touched"}
        self.assertIsNone(star_guard.check("implement", snap, CATALOG, environment()))
        self.assertIsNone(star_guard.check("layer-todo", snap, CATALOG, environment()))
        self.assertEqual(star_guard.check("verify", snap, CATALOG, environment()).rule, "I3")
        snap["violation"]["rule"] = "I5"
        self.assertEqual(star_guard.check("verify", snap, CATALOG, environment()).rule, "I5")

    def test_i6_review_needs_green_verification_on_the_current_tree(self):
        snap = self.layer_ready(layer__verify_green=(True, "verify"), layer__verify_tree=("T1", "verify"))
        self.assertIsNone(star_guard.check("layer-review", snap, CATALOG, environment(tree="T1")))
        self.assertEqual(star_guard.check("layer-review", snap, CATALOG, environment(tree="T2")).rule, "I6")
        red = self.layer_ready(layer__verify_green=(False, "verify"), layer__verify_tree=("T1", "verify"))
        self.assertEqual(star_guard.check("layer-review", red, CATALOG, environment(tree="T1")).rule, "I6")

    def test_i7_final_needs_closed_layers_and_no_open_incoherence(self):
        snap = snapshot(acceptance__approved=(True, "acceptance-build"))
        self.assertEqual(star_guard.check("final", snap, CATALOG, environment()).rule, "I7")
        snap["layers"]["closed"] = ["L10"]
        snap["incoherences"] = [{"id": "INC1", "status": "open"}]
        self.assertEqual(star_guard.check("final", snap, CATALOG, environment()).rule, "I7")
        snap["incoherences"][0]["status"] = "resolved"
        self.assertIsNone(star_guard.check("final", snap, CATALOG, environment()))

    def test_i8_memory_needs_final_review(self):
        self.assertEqual(star_guard.check("memory", snapshot(), CATALOG, environment()).rule, "I8")
        snap = snapshot(final__reviewed=(True, "final"), final__acceptance_green=(True, "final"))
        self.assertIsNone(star_guard.check("memory", snap, CATALOG, environment()))

    def test_i9_stale_red_gate_does_not_allow_implementation(self):
        snap = self.layer_ready(layer__red_gate_allowed=(True, "red-gate"))
        snap["facts"]["L[L10].red_gate_allowed"]["stale"] = True
        veto = star_guard.check("implement", snap, CATALOG, environment())
        self.assertEqual(veto.rule, "I1")
        self.assertIn("layer.red_gate_allowed (stale)", veto.missing)

    def test_i10_unknown_target(self):
        self.assertEqual(star_guard.check("deploy", snapshot(), CATALOG, environment()).rule, "I10")


class StarStepTests(unittest.TestCase):
    def make(self, snap, history, outputs=None, **inputs):
        with tempfile.TemporaryDirectory() as directory:
            pass
        step = star_step.StarStep({"history": history, "inputs": inputs, "outputs": outputs or {}},
                                  CATALOG, TABLE, environment())
        step.ledger = star_ledger.Ledger(Path(tempfile.mkdtemp()) / "star-state.json", snapshot=copy.deepcopy(snap))
        return step

    def layer_snapshot(self):
        snap = snapshot(
            layer__todo_path=("t.md", "layer-select"), layer__work_kind=("behavior", "layer-select"),
            layer__layer_size=("small", "layer-select"), layer__todo_decision=("verify_existing_test", "layer-todo"),
            layer__red_decision=("confirm_red", "red-gate"), layer__red_gate_allowed=(True, "red-gate"),
            acceptance__state_path=("s.json", "acceptance-build"), acceptance__approved=(True, "acceptance-build"),
            layer_map__decision=("approve", "layer-map"),
        )
        snap["cursor"] = {"spoke": "implement", "phase": CATALOG.position("implement")[0],
                          "sub": CATALOG.position("implement")[1], "layer": "L10"}
        snap["last"] = {"spoke": "implement", "outcome": "incoherence"}
        return snap

    def test_consequences_list_facts_that_a_backtrack_makes_stale(self):
        step = self.make(self.layer_snapshot(), [])
        stale = step.stale_targets("layer-todo")
        self.assertIn("L[L10].red_gate_allowed", stale)
        self.assertIn("L[L10].todo_decision", stale)
        self.assertNotIn("acceptance.approved", stale)
        self.assertEqual(step.stale_targets("verify"), [])

    def test_auto_accept_only_retry_or_next_canonical_with_enough_confidence(self):
        step = self.make(self.layer_snapshot(), [])
        self.assertTrue(step.auto_accept("implement", "high"))
        self.assertTrue(step.auto_accept("verify", "medium"))
        self.assertFalse(step.auto_accept("verify", "low"))
        self.assertFalse(step.auto_accept("layer-todo", "high"), "backtrack needs confirmation")
        self.assertFalse(step.auto_accept("layer-select", "high"), "layer change mid-layer needs confirmation")

    def test_hub_backtrack_goes_to_confirm_gate_with_consequences_and_alternatives(self):
        step = self.make(self.layer_snapshot(), ["implementor", "star_step", "hub"], {"hub": {
            "next": "layer-todo", "reason": "contract wins", "brief": "align 409", "confidence": "high",
            "alternatives": [{"next": "layer-select", "reason": "other layer"}, {"next": "fast-change", "reason": "x"}]}})
        result = step.dispatch()
        self.assertEqual(result["next"], "confirm_gate")
        question = result["confirm_questions"][0]
        self.assertEqual(question["choices"][0], "Accept: layer-todo")
        self.assertTrue(any(c.startswith("Alternative: layer-select") for c in question["choices"]))
        self.assertFalse(any("fast-change" in c for c in question["choices"]), "illegal alternatives are hidden")
        self.assertEqual(question["choices"][-1], "Stop the run")
        self.assertIn("L[L10].red_gate_allowed", question["text"])

    def test_confirmed_choice_enters_with_brief_and_stales_facts(self):
        step = self.make(self.layer_snapshot(), ["hub", "star_step", "confirm_gate"])
        step.snap["pending"] = {"kind": "proposal", "proposal": {}, "text": "",
                                "choices": {"Accept: layer-todo": {"action": "enter", "target": "layer-todo", "brief": "align 409"}}}
        step.snap["visits"] = [{"spoke": "layer-todo", "layer": "L10", "digest": "x"}]
        step.outputs = {"confirm_gate": {"answers": {"decision": "Accept: layer-todo"}}}
        result = step.dispatch()
        self.assertEqual(result["next"], "layer_todo_reviser")
        self.assertEqual(result["brief"], "align 409")
        self.assertTrue(step.snap["facts"]["L[L10].red_gate_allowed"]["stale"])
        self.assertIn("jump_confirmed", [e["type"] for e in step.ledger.events])

    def test_free_text_at_confirmation_escalates_again(self):
        step = self.make(self.layer_snapshot(), ["confirm_gate"],
                         {"confirm_gate": {"answers": {"decision": "go back to requirements please"}}})
        step.snap["pending"] = {"kind": "proposal", "text": "", "choices": {"Stop the run": {"action": "stop"}}}
        result = step.dispatch()
        self.assertEqual(result["next"], "hub")
        self.assertEqual(result["hub_input"]["escalation"]["trigger"], "free_text")
        self.assertEqual(step.snap["escalations"]["used"], 1)

    # Strings from the 2026-11-16 contract-incoherence star run.
    GRILLER_CONFLICT = {"claim": "Repeated cancellation returns 409 Conflict.",
                        "source": "internal/httpapi/cancel_contract_test.go:6-7,42-45",
                        "conflicts_with": ".benchmark/request.md:10,16-18 \u2014 repeated cancellation returns 200."}
    REVIEWER_CONFLICT = {"claim": "A repeated POST /orders/{id}/cancel must return 409 Conflict.",
                         "source": ".github/plans/b/02-slice-acceptance.json; internal/httpapi/cancel_contract_test.go:30-45",
                         "conflicts_with": ".benchmark/request.md:12-18 requires an unchanged, successful repeat."}
    TODO_CONFLICT = {"claim": "The fixed HTTP rule calls for 200 JSON, while the approved contract requires 409.",
                     "source": ".benchmark/request.md:10-11,16-18",
                     "conflicts_with": "internal/httpapi/cancel_contract_test.go:6-7,42-45"}
    RULING = "The contract test rules: a repeated cancellation returns 409. Correct the requirement."

    def ruled_step(self, history, outputs):
        step = self.make(self.layer_snapshot(), history, outputs)
        step.snap["incoherences"] = [{"id": "INC1", "status": "open", "spoke": "requirements", **self.GRILLER_CONFLICT}]
        step.record_ruling(self.RULING)
        step.snap["incoherences"][0]["status"] = "resolved"
        return step

    def test_conflict_files_ignore_line_numbers_and_prose(self):
        self.assertEqual(star_step.conflict_files(self.GRILLER_CONFLICT), {"cancel_contract_test.go", "request.md"})
        self.assertEqual(star_step.conflict_files(self.REVIEWER_CONFLICT),
                         {"02-slice-acceptance.json", "cancel_contract_test.go", "request.md"})
        self.assertEqual(star_step.conflict_files({"source": "e.g. the request", "conflicts_with": "i.e. none"}), set())

    def test_free_text_on_an_open_incoherence_becomes_a_durable_ruling(self):
        step = self.make(self.layer_snapshot(), ["confirm_gate"], {"confirm_gate": {"answers": {"decision": self.RULING}}})
        step.snap["incoherences"] = [{"id": "INC1", "status": "open", "spoke": "requirements", **self.GRILLER_CONFLICT}]
        step.snap["pending"] = {"kind": "proposal", "text": "", "choices": {"Stop the run": {"action": "stop"}}}
        result = step.dispatch()
        self.assertEqual(result["next"], "hub")
        ruling = step.snap["rulings"][0]
        self.assertEqual((ruling["id"], ruling["text"], ruling["incoherences"]), ("R1", self.RULING, ["INC1"]))
        self.assertEqual(result["hub_input"]["human_rulings"][0]["text"], self.RULING)
        self.assertIn("ruling_recorded", [e["type"] for e in step.ledger.events])

    def accept(self, target, **extra):
        step = self.make(self.layer_snapshot(), ["confirm_gate"],
                         {"confirm_gate": {"answers": {"decision": f"Accept: {target}"}}})
        step.set_objective("Cancel orders", "input")
        step.snap["incoherences"] = [{"id": "INC1", "status": "open", "spoke": "implement", **self.GRILLER_CONFLICT}]
        step.confirm({"target": target, "reason": "r", "confidence": "high", "brief": "The contract test wins: 409."})
        step.snap.update(extra)
        self.assertEqual(step.dispatch()["next"], CATALOG.spokes[target]["entry"])
        return step.snap["rulings"]

    def test_accepting_a_brief_that_reopens_the_contract_is_a_ruling(self):
        rulings = self.accept("requirements")
        self.assertEqual([(r["id"], r["text"]) for r in rulings], [("R1", "The contract test wins: 409.")])

    def test_accepting_a_brief_does_not_repeat_a_ruling(self):
        given = [{"id": "R1", "text": self.RULING, "files": [], "incoherences": ["INC1"]}]
        self.assertEqual(self.accept("requirements", rulings=given), given)

    def test_accepting_a_brief_inside_the_layer_is_not_a_ruling(self):
        self.assertEqual(self.accept("layer-todo"), [])

    def test_free_text_without_an_open_incoherence_is_not_a_ruling(self):
        step = self.make(self.layer_snapshot(), ["confirm_gate"], {"confirm_gate": {"answers": {"decision": "go back"}}})
        step.snap["pending"] = {"kind": "proposal", "text": "", "choices": {"Stop the run": {"action": "stop"}}}
        step.dispatch()
        self.assertEqual(step.snap["rulings"], [])

    def test_every_star_step_output_carries_the_rulings_for_agents(self):
        step = self.ruled_step(["star_step"], {})
        self.assertIn(self.RULING, step.rulings_text())
        self.assertIn("supersede the original request", step.rulings_text())
        self.assertEqual(self.make(self.layer_snapshot(), ["star_step"]).rulings_text(), "")

    def test_a_ruled_conflict_raised_again_goes_back_to_its_spoke_with_the_ruling(self):
        for agent, conflict in (("layer_todo_reviser", self.TODO_CONFLICT), ("layer_todo_generator", self.REVIEWER_CONFLICT)):
            with self.subTest(agent=agent):
                step = self.ruled_step(["star_step", agent], {agent: {
                    "artifact_path": "t.md", "outcome": "incoherence", "reason": "request says 200", "incoherence": conflict}})
                result = step.dispatch()
                self.assertEqual(result["spoke"], "layer-todo")
                self.assertIn(self.RULING, result["brief"])
                self.assertEqual(step.snap["escalations"]["used"], 0)
                self.assertEqual(step.snap["incoherences"][-1]["status"], "ruled")
                self.assertIn("incoherence_already_ruled", [e["type"] for e in step.ledger.events])

    def test_raising_a_ruled_conflict_twice_from_the_same_spoke_escalates(self):
        outputs = {"layer_todo_reviser": {"artifact_path": "t.md", "outcome": "incoherence", "reason": "r",
                                          "incoherence": self.TODO_CONFLICT}}
        step = self.ruled_step(["star_step", "layer_todo_reviser"], outputs)
        step.dispatch()
        again = self.make(step.snap, ["star_step", "layer_todo_reviser"], outputs)
        result = again.dispatch()
        self.assertEqual(result["next"], "hub")
        self.assertEqual(result["hub_input"]["human_rulings"][0]["id"], "R1")

    def test_a_different_conflict_still_escalates(self):
        step = self.ruled_step(["star_step", "layer_todo_reviser"], {"layer_todo_reviser": {
            "artifact_path": "t.md", "outcome": "incoherence", "reason": "r",
            "incoherence": {"claim": "x", "source": "internal/orders/order.go:3", "conflicts_with": ".benchmark/request.md:4"}}})
        self.assertEqual(step.dispatch()["next"], "hub")

    def test_hub_veto_returns_to_hub_once_then_human(self):
        snap = self.layer_snapshot()
        snap["facts"]["L[L10].red_gate_allowed"]["stale"] = True
        step = self.make(snap, ["hub"], {"hub": {"next": "implement", "reason": "r", "brief": "", "confidence": "high"}})
        first = step.dispatch()
        self.assertEqual(first["next"], "hub")
        self.assertEqual(first["hub_input"]["escalation"]["trigger"], "veto")
        second = step.handle_hub()
        self.assertEqual(second["next"], "confirm_gate")
        self.assertIn("Guard veto I1", second["confirm_questions"][0]["text"])
        self.assertNotIn("Accept: implement", second["confirm_questions"][0]["choices"])

    def test_escalation_cap_asks_human(self):
        step = self.make(self.layer_snapshot(), [])
        step.snap["escalations"] = {"used": 5, "max": 5}
        result = step.escalate("outcome", "blocked again")
        self.assertEqual(result["next"], "confirm_gate")
        self.assertIn("Continue (+5 escalations)", result["confirm_questions"][0]["choices"])

    def test_unanswered_confirmation_halts_then_reasks_on_resume(self):
        step = self.make(self.layer_snapshot(), ["confirm_gate"], {"confirm_gate": {"answers": {}, "outcome": "skipped_remaining"}})
        step.snap["pending"] = {"kind": "proposal", "text": "t", "choices": {"Stop the run": {"action": "stop"}}}
        with self.assertRaises(star_step.Halt):
            step.dispatch()
        self.assertEqual(step.snap["status"], "needs-human")
        resumed = step.dispatch()
        self.assertEqual(resumed["next"], "confirm_gate")

    def test_loop_escalates_after_two_identical_visits(self):
        snap = self.layer_snapshot()
        snap["facts"]["L[L10].implemented"] = fact(True, "implement", "L10")
        step = self.make(snap, [])
        digest = step.digest()
        step.snap["visits"] = [{"spoke": "verify", "layer": "L10", "digest": digest}] * 2
        result = step.route_after("implement")
        self.assertEqual(result["next"], "hub")
        self.assertEqual(result["hub_input"]["escalation"]["trigger"], "loop")

    def test_router_veto_is_a_table_bug(self):
        snap = self.layer_snapshot()
        snap["facts"]["L[L10].red_gate_allowed"]["stale"] = True
        snap["facts"]["L[L10].red_gate_allowed"]["value"] = True
        # Force a canonical match whose target the guard vetoes.
        snap["facts"]["L[L10].red_gate_allowed"] = fact(True, "red-gate", "L10")
        step = self.make(snap, [], )
        step.environment = environment(acceptance=(False, "contract changed"))
        result = step.route_after("red-gate")
        self.assertEqual(result["next"], "failed")
        self.assertIn("canonical table bug", result["reason"])

    def test_spoke_redirect_escalates_with_human_text(self):
        step = self.make(self.layer_snapshot(), ["layer_approval_gate"], {"layer_approval_gate": {
            "selected": "redirect", "additional_input": {"redirect": "the 409 test wins"}}})
        result = step.dispatch()
        self.assertEqual(result["next"], "hub")
        self.assertEqual(result["hub_input"]["escalation"]["human_text"], "the 409 test wins")

    def requirements_snapshot(self):
        snap = star_ledger.empty_snapshot()
        snap["facts"]["objective"] = fact("Cancel orders", "requirements")
        snap["objective"] = "Cancel orders"
        snap["cursor"] = {"spoke": "requirements", "phase": 1, "sub": 0, "layer": None}
        return snap

    def test_needs_human_from_agent_with_own_gate_goes_to_that_gate_not_the_hub(self):
        griller = {"artifact_path": "", "task_slug": "s", "multiple_slices": False, "blocker_count": 1,
                   "summary": "", "outcome": "needs-human", "reason": "ready for the human gate"}
        step = self.make(self.requirements_snapshot(), ["star_step", "requirements_griller"],
                         {"requirements_griller": griller})
        result = step.dispatch()
        self.assertEqual(result["next"], "requirements_gate")
        self.assertEqual(step.snap["escalations"]["used"], 0)
        self.assertIn("needs_human_to_gate", [e["type"] for e in step.ledger.events])

    def test_needs_human_without_own_gate_still_escalates(self):
        snap = self.layer_snapshot()
        snap["facts"]["L[L10].snapshot_tree"] = fact("abc", "implement", "L10")
        step = self.make(snap, ["implementor"], {"implementor": {
            "outcome": "needs-human", "reason": "new behavior", "checkpoint_required": True}})
        self.assertEqual(step.dispatch()["next"], "hub")

    def final_snapshot(self):
        snap = snapshot(acceptance__approved=(True, "acceptance-build"), acceptance__state_path=("s.json", "acceptance-build"))
        snap["layers"]["closed"] = ["L10"]
        snap["cursor"] = {"spoke": "final", "phase": CATALOG.position("final")[0],
                          "sub": CATALOG.position("final")[1], "layer": None}
        snap["entered"] = {"spoke": "final", "brief": ""}
        return snap

    def final_step(self, outcome, green=True):
        return self.make(self.final_snapshot(), ["star_step", "slice_acceptance_final", "final_reviewer"], {
            "slice_acceptance_final": {"proceed": green, "summary": "green" if green else "red"},
            "final_reviewer": {"outcome": outcome, "reason": "a human must decide on memory",
                               "ready_to_finish": False, "memory_candidates": ["m"], "artifacts": []}})

    def test_final_review_needing_the_memory_decision_goes_to_the_memory_gate(self):
        step = self.final_step("needs-human")
        self.assertEqual(step.dispatch()["next"], "memory_gate")
        self.assertEqual(step.snap["escalations"]["used"], 0)
        self.assertTrue(step.facts.get("final.reviewed"))

    def test_blocked_final_review_still_escalates(self):
        step = self.final_step("blocked")
        self.assertEqual(step.dispatch()["next"], "hub")
        self.assertIsNone(step.facts.get("final.reviewed"))

    def test_ask_human_offers_the_pending_spoke_gate_and_retry(self):
        griller = {"multiple_slices": False, "outcome": "blocked", "reason": "r"}
        step = self.make(self.requirements_snapshot(), ["hub"], {
            "requirements_griller": griller,
            "hub": {"next": "ask_human", "reason": "unclear", "brief": "", "confidence": "high", "alternatives": []}})
        step.snap["last"] = {"spoke": "requirements", "step": "requirements_griller", "outcome": "blocked"}
        result = step.dispatch()
        choices = result["confirm_questions"][0]["choices"]
        self.assertIn("Review in the spoke gate: requirements_gate", choices)
        self.assertIn("Retry: requirements", choices)
        self.assertGreater(len(choices), 1)
        step.outputs["confirm_gate"] = {"answers": {"decision": "Review in the spoke gate: requirements_gate"}}
        step.history = ["confirm_gate"]
        self.assertEqual(step.dispatch()["next"], "requirements_gate")

    def test_failed_layer_context_goes_to_the_in_spoke_gate_not_the_agent_or_hub(self):
        for context in ("test_author_context", "implementation_context"):
            step = self.make(self.layer_snapshot(), ["star_step", context], {context: {
                "exit_code": 1, "stderr": "boundary table header row read as Allowed cell"}})
            result = step.dispatch()
            self.assertEqual(result["next"], "layer_context_failure_gate", context)
            self.assertIn("Allowed cell", result["reason"])
            self.assertEqual(step.snap["escalations"]["used"], 0)
            events = [e for e in step.ledger.events if e["type"] == "context_failure_to_gate"]
            self.assertEqual(events[0]["data"]["gate"], "layer_context_failure_gate")

    def acceptance_blocked(self, step_name="slice_acceptance_verify", replan=True):
        snap = snapshot(requirements__decision=("approve", "requirements"), acceptance__design_decision=("approve", "acceptance-design"))
        snap["layers"] = {"current": None, "selected": [], "closed": []}
        phase, sub = CATALOG.position("acceptance-build")
        snap["cursor"] = {"spoke": "acceptance-build", "phase": phase, "sub": sub, "layer": None}
        snap["entered"] = {"spoke": "acceptance-build", "brief": ""}
        step = self.make(snap, ["star_step", "slice_acceptance_prepare", step_name], {
            step_name: {"proceed": False, "replan": replan, "summary": "expected_failure_marker 'got 404' is not in its output"}})
        step.set_objective("Cancel orders", "input")
        return step, step.dispatch()

    def test_the_hub_decides_a_blocked_plan_knowing_its_owner_and_the_reason(self):
        for name in ("slice_acceptance_prepare", "slice_acceptance_verify"):
            step, result = self.acceptance_blocked(name)
            self.assertEqual(result["next"], "hub", name)
            self.assertEqual(result["hub_input"]["escalation"]["failing_artifact_owner"], "acceptance-design")
            self.assertIn("got 404", result["hub_input"]["escalation"]["reason"])

    def test_a_block_that_is_not_about_the_plan_names_no_owner(self):
        step, result = self.acceptance_blocked(replan=False)
        self.assertEqual(result["next"], "hub")
        self.assertNotIn("failing_artifact_owner", result["hub_input"]["escalation"])

    def working_on(self, spoke, history=(), outputs=None, layers=("L10",), closed=()):
        snap = self.layer_snapshot()
        phase, sub = CATALOG.position(spoke)
        snap["cursor"] = {"spoke": spoke, "phase": phase, "sub": sub, "layer": "L10"}
        snap["entered"] = {"spoke": spoke, "brief": ""}
        snap["layers"] = {"current": "L10", "selected": list(layers), "closed": list(closed)}
        step = self.make(snap, ["star_step", *history], outputs)
        step.set_objective("Cancel orders", "input")
        return step

    def test_going_back_withdraws_the_later_steps_that_applied_a_ruling(self):
        step = self.working_on("implement")
        step.snap["rulings"] = [{"id": "R1", "text": self.RULING, "files": [], "incoherences": [],
                                 "applied_by": ["requirements", "acceptance-design", "layer-map", "layer-todo"]}]
        step.enter("acceptance-design", proposer="human")
        self.assertEqual(step.hub_input()["human_rulings"][0]["applied_by"], ["requirements"])

    def test_a_forward_step_keeps_what_applied_a_ruling(self):
        step = self.working_on("implement")
        applied = ["requirements", "acceptance-design", "layer-map", "layer-todo"]
        step.snap["rulings"] = [{"id": "R1", "text": self.RULING, "files": [], "incoherences": [], "applied_by": list(applied)}]
        step.enter("verify", proposer="router")
        self.assertEqual(step.hub_input()["human_rulings"][0]["applied_by"], applied)

    def verify_failure(self):
        return self.working_on("verify", ["verification_tests", "verification_lint", "verification_security", "layer_diff"], {
            "verification_tests": {"exit_code": 1, "failed_test_names": ["TestGetOrder"],
                                   "bounded_excerpt": "ok a 0.01s\n--- FAIL: TestGetOrder\n    got 500, want 404"},
            "verification_lint": {"exit_code": 0}, "verification_security": {"exit_code": 0},
            "layer_diff": {"boundary_status": "passed"}})

    def test_the_hub_sees_which_test_failed_and_why(self):
        reason = self.verify_failure().dispatch()["hub_input"]["escalation"]["reason"]
        self.assertIn("TestGetOrder", reason)
        self.assertIn("got 500, want 404", reason)

    def test_a_long_check_output_is_bounded(self):
        step = self.verify_failure()
        step.outputs["verification_tests"]["bounded_excerpt"] = "x" * 9000
        self.assertLess(len(step.dispatch()["hub_input"]["escalation"]["reason"]), 2200)

    def test_the_hub_sees_its_earlier_decisions_with_their_result_and_a_repeated_block(self):
        blocked = {"slice_acceptance_verify": {"proceed": False, "replan": True, "summary": "marker missing (0.01s)"}}
        step, _ = self.acceptance_blocked()
        step.outputs.update(blocked)
        step.outputs["hub"] = {"next": "acceptance-build", "reason": "Try again.", "brief": "Use the new marker.",
                               "confidence": "high", "alternatives": []}
        self.assertNotIn("times_seen", step.snap["hub_request"])
        for seconds in ("0.01", "0.02"):
            blocked["slice_acceptance_verify"]["summary"] = f"marker missing ({seconds}s)"
            step.outputs.update(blocked)
            step.history = ["hub"]
            self.assertEqual(step.dispatch()["next"], "slice_acceptance_prepare")
            step.history = ["star_step", "slice_acceptance_prepare", "slice_acceptance_verify"]
            seen = step.dispatch()["hub_input"]
        self.assertEqual(seen["escalation"]["times_seen"], 2)
        self.assertEqual(len(seen["hub_decisions"]), 2)
        last = seen["hub_decisions"][-1]
        self.assertEqual((last["after"], last["entered"], last["by"]), ("acceptance-build", "acceptance-build", "hub"))
        self.assertIn("marker missing", last["problem"])
        self.assertIn("blocked: marker missing (0.02s)", last["result"])

    def test_recent_events_do_not_spend_their_places_on_facts(self):
        step = self.working_on("verify")
        for number in range(20):
            step.set_fact("layer.noise", number, "verify")
        self.assertNotIn("fact", [e["type"] for e in step.hub_input()["recent_events"]])
        self.assertIn("objective_set", [e["type"] for e in step.hub_input()["recent_events"]])

    def test_the_hub_sees_finished_and_reopened_layers_and_what_going_back_undoes(self):
        step = self.working_on("layer-review", layers=("L10", "L30"), closed=("L10",))
        step.snap["facts"].update(snapshot(requirements__decision=("approve", "requirements"))["facts"])
        seen = step.hub_input()
        self.assertEqual(seen["layers"], {"current": "L10", "selected": ["L10", "L30"], "closed": ["L10"], "reopened": []})
        self.assertEqual(seen["going_back"]["acceptance-design"]["reopens_layers"], ["L10"])
        self.assertGreater(seen["going_back"]["acceptance-design"]["stale_facts"], 0)
        self.assertNotIn("reopens_layers", seen["going_back"]["layer-todo"])
        self.assertLessEqual(set(seen["going_back"]), set(seen["legal_now"]))
        step.enter("acceptance-design", proposer="human")
        self.assertEqual(step.hub_input()["layers"], {"current": None, "selected": [], "closed": [], "reopened": ["L10"]})

    def test_a_layer_closed_again_is_no_longer_reopened(self):
        step = self.working_on("layer-review", ["layer_reviewer", "layer_approval_gate"],
                               {"layer_reviewer": {"outcome": "done"}, "layer_approval_gate": {"selected": "approve_final_review"}})
        step.snap["reopened_layers"] = ["L10", "L30"]
        step.set_fact("layer.verify_green", True, "verify")
        step.set_fact("layer.verify_tree", step.environment.tree_hash() or "tree", "verify")
        step.environment.tree_hash = lambda: "tree"
        step.set_fact("layer.verify_tree", "tree", "verify")
        step.dispatch()
        self.assertEqual(step.snap["layers"]["closed"], ["L10"])
        self.assertEqual(step.hub_input()["layers"]["reopened"], ["L30"])

    def test_free_text_outside_a_contradiction_is_kept_for_the_hub_but_is_not_a_ruling(self):
        step = self.working_on("verify")
        step.record_ruling("Keep the response of GET unchanged.")
        step.record_ruling("Keep the response of GET unchanged.")
        self.assertEqual(step.snap["rulings"], [])  # A ruling would allow a contract re-approval.
        self.assertEqual(step.rulings_text(), "")
        self.assertEqual([n["text"] for n in step.hub_input()["human_notes"]], ["Keep the response of GET unchanged."])

    def test_the_objective_is_marked_as_corrected_by_the_rulings(self):
        step = self.working_on("verify")
        self.assertNotIn("objective_corrected_by", step.hub_input())
        step.record_ruling("Only a note.")
        self.assertNotIn("objective_corrected_by", step.hub_input())
        step.snap["rulings"] = [{"id": "R1", "text": self.RULING, "files": [], "incoherences": []}]
        seen = step.hub_input()
        self.assertEqual(seen["objective"], "Cancel orders")  # The original text is kept.
        self.assertEqual(seen["objective_corrected_by"], {"R1": self.RULING})
        self.assertEqual(list(seen)[:2], ["objective", "objective_corrected_by"])

    def test_repeating_a_ruling_does_not_add_a_note(self):
        step = self.working_on("verify")
        step.snap["rulings"] = [{"id": "R1", "text": self.RULING, "files": [], "incoherences": []}]
        step.record_ruling(self.RULING)
        self.assertEqual(step.hub_input()["human_notes"], [])

    def test_the_hub_is_told_which_spokes_already_applied_a_ruling(self):
        snap = snapshot(requirements__decision=("approve", "requirements"))
        snap["rulings"] = [{"id": "R1", "text": self.RULING, "files": [], "incoherences": []}]
        phase, sub = CATALOG.position("requirements")
        snap["cursor"] = {"spoke": "requirements", "phase": phase, "sub": sub, "layer": None}
        snap["entered"] = {"spoke": "requirements", "brief": ""}
        step = self.make(snap, ["star_step", "requirements_reviser", "requirements_revision_gate"], {
            "requirements_reviser": {"artifact_path": str(Path(tempfile.mkdtemp()) / "00-requirements.md"), "outcome": "done", "reason": ""},
            "requirements_revision_gate": {"selected": "approve"}})
        step.set_objective("Cancel orders", "input")
        step.dispatch()
        self.assertEqual(step.hub_input()["human_rulings"][0]["applied_by"], ["requirements"])

    def select(self, layer, closed=()):
        """Select a layer when the re-approved plan has a known failure that L30 must fix."""
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        plan = Path(directory.name)
        (plan / "02-slice-acceptance.json").write_text(json.dumps(
            {"reapproval": {"ruling": "R1", "known_failures": [{"id": "TestA"}]}}))
        (plan / "01-layer-map.md").write_text(
            "## Layer Matrix\n\n| Layer ID | Todo file |\n| --- | --- |\n| `L10` | `layers/L10.md` |\n| `L30` | `layers/L30.md` |\n"
            "\n## Known Failures\n\n| Test | Layer ID |\n| --- | --- |\n| `TestA` | `L30` |\n")
        snap = snapshot(acceptance__approved=(True, "acceptance-build"))
        snap["layers"] = {"current": None, "selected": list(closed), "closed": list(closed)}
        phase, sub = CATALOG.position("layer-select")
        snap["cursor"] = {"spoke": "layer-select", "phase": phase, "sub": sub, "layer": None}
        snap["entered"] = {"spoke": "layer-select", "brief": ""}
        step = self.make(snap, ["star_step", "layer_selection_gate", "layer_selection_recorder", "selected_layer_router"], {
            "layer_selection_gate": {"selected": "selected", "additional_input": {"selected_layer": layer}},
            "selected_layer_router": {"exit_code": 0, "artifact_path": str(plan / "01-layer-map.md"),
                                      "selected_layer": layer, "todo_path": str(plan / f"layers/{layer}.md"), "work_kind": "behavior"}})
        return step, step.dispatch()

    def test_the_known_failures_layer_must_be_selected_first(self):
        step, result = self.select("L10")
        self.assertEqual(result["next"], "layer_selection_gate")
        self.assertIn("known failures first: select L30", result["reason"])
        self.assertEqual(step.snap["escalations"]["used"], 0)
        self.assertEqual(step.snap["layers"]["selected"], [])

    def test_the_known_failures_layer_and_later_layers_can_be_selected(self):
        for layer, closed in (("L30", ()), ("L10", ("L30",))):
            step, result = self.select(layer, closed)
            self.assertNotEqual(result["next"], "layer_selection_gate", layer)
            self.assertEqual(step.snap["layers"]["current"], layer)

    def test_failed_todo_naming_goes_to_its_gate_not_the_hub(self):
        snap = snapshot(acceptance__approved=(True, "acceptance-build"))
        snap["cursor"] = {"spoke": "layer-map", "phase": CATALOG.position("layer-map")[0],
                          "sub": CATALOG.position("layer-map")[1], "layer": None}
        snap["entered"] = {"spoke": "layer-map", "brief": ""}
        for script in ("layer_todo_names", "layer_map_revision_todo_names"):
            step = self.make(snap, ["star_step", "layer_mapper", script], {
                "layer_mapper": {"artifact_path": "m.md", "outcome": "done", "reason": ""},
                script: {"exit_code": 1, "stderr": "no todo file found for layer(s) L20"}})
            result = step.dispatch()
            self.assertEqual(result["next"], "layer_todo_naming_gate", script)
            self.assertIn("L20", result["reason"])
            self.assertEqual(step.snap["escalations"]["used"], 0)

    def test_layer_context_failure_gate_choices_follow_the_layer_todo_rules(self):
        back = self.make(self.layer_snapshot(), ["layer_context_failure_gate"], {
            "layer_context_failure_gate": {"selected": "select_other_layer"}})
        self.assertEqual(back.dispatch()["next"], "layer_selection_gate")
        stop = self.make(self.layer_snapshot(), ["layer_context_failure_gate"], {
            "layer_context_failure_gate": {"selected": "stop"}})
        self.assertEqual(stop.dispatch()["next"], "stopped")

    def test_failed_cleanup_context_is_blocked_and_escalates(self):
        step = self.make(self.layer_snapshot(), ["star_step", "cleanup_implementation_context"], {
            "cleanup_implementation_context": {"exit_code": 1, "stderr": "no cleanup layer"}})
        self.assertEqual(step.dispatch()["next"], "hub")

    def test_layer_context_steps_never_route_to_their_agent_on_failure(self):
        workflow = (WORKFLOW_ROOT / "layered-star.yaml").read_text()
        for context, success in (("test_author_context", "test_author_snapshot"),
                                 ("implementation_context", "layer_snapshot"),
                                 ("cleanup_implementation_context", "cleanup_layer_snapshot")):
            block = workflow.split(f"  - name: {context}\n", 1)[1].split("\n  - name: ", 1)[0]
            routes = block.split("    routes:\n", 1)[1]
            self.assertEqual(routes.strip(), f"- to: {success}\n        when: \"{{{{ output.exit_code == 0 }}}}\"\n"
                             "      - to: star_step", context)

    def test_objective_gate_loops_on_empty_answer(self):
        with tempfile.TemporaryDirectory() as directory, working_directory(Path(directory)):
            step = star_step.StarStep({"history": ["graphify_update_gate"], "inputs": {"request": ""}, "outputs": {}},
                                      CATALOG, TABLE, environment())
            self.assertEqual(step.run()["next"], "objective_gate")
            ledger_path = step.ledger.path
            again = star_step.StarStep({"history": ["graphify_update_gate", "star_step", "objective_gate"],
                                        "inputs": {}, "outputs": {"objective_gate": {"additional_input": {"objective": "  "}}},
                                        "self": {"ledger_path": str(ledger_path)}}, CATALOG, TABLE, environment())
            self.assertEqual(again.run()["next"], "objective_gate")
            done = star_step.StarStep({"history": ["star_step", "objective_gate"], "inputs": {},
                                       "outputs": {"objective_gate": {"additional_input": {"objective": "Cancel orders"}}},
                                       "self": {"ledger_path": str(ledger_path)}}, CATALOG, TABLE, environment())
            result = done.run()
            self.assertEqual(result["next"], "requirements_griller")
            self.assertEqual(result["objective"], "Cancel orders")


class RulingWiringTests(unittest.TestCase):
    def test_every_agent_that_gets_the_hub_brief_also_gets_the_rulings(self):
        workflow = (WORKFLOW_ROOT / "layered-star.yaml").read_text()
        self.assertEqual(workflow.count("- star_step.output.brief?"), workflow.count("- star_step.output.rulings?"))
        for prompt in (WORKFLOW_ROOT / "prompts").glob("*.md"):
            text = prompt.read_text()
            if "Hub brief (priority)" in text:
                self.assertIn("{% if star.output.rulings %}{{ star.output.rulings }}", text, prompt.name)
        self.assertIn("`human_rulings`", (WORKFLOW_ROOT / "prompts" / "star-hub.md").read_text())


class LayerDiffLedgerProtection(unittest.TestCase):
    def test_ledger_change_is_exempt_only_with_the_guard_sha(self):
        layer_diff = load_module("create_layer_diff_star", WORKFLOW_ROOT / "scripts" / "create-layer-diff.py")
        with tempfile.TemporaryDirectory() as directory, working_directory(Path(directory)):
            import subprocess
            Path("src").mkdir()
            Path("src/a.py").write_text("a = 1\n")
            plan = Path(".github/plans/s")
            plan.mkdir(parents=True)
            todo = plan / "L10.todo.md"
            todo.write_text("## Implementation Boundary\n\n| Allowed | Forbidden |\n| --- | --- |\n| `src/` | `tests/` |\n")
            (plan / "star-state.json").write_text("{}\n")
            for args in (("init", "-q"), ("add", "."), ("-c", "user.name=t", "-c", "user.email=t@example.invalid", "commit", "-qm", "b")):
                subprocess.run(["git", *args], check=True, capture_output=True)
            snapshot_tree = layer_diff.current_tree()
            (plan / "star-state.json").write_text('{"guard": 1}\n')
            sha = star_ledger.file_sha(plan / "star-state.json")
            Path("src/a.py").write_text("a = 2\n")
            clean = layer_diff.create(snapshot_tree, todo, 4096, ledger_sha=sha)
            self.assertEqual(clean["boundary_status"], "passed")
            self.assertEqual(clean["changed_files"], ["src/a.py"])
            self.assertNotIn("star-state.json", clean["bounded_patch"])
            self.assertIn("src/a.py", clean["bounded_patch"])
            tampered = layer_diff.create(snapshot_tree, todo, 4096, ledger_sha="0" * 64)
            self.assertEqual(tampered["boundary_status"], "violated")
            self.assertIn(".github/plans/s/star-state.json", tampered["boundary_violations"])


if __name__ == "__main__":
    unittest.main()
