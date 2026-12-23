"""Zero-model checks for the star-vs-linear benchmark tooling (issue #11)."""

from __future__ import annotations

import importlib.util
import json
import re
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path


BENCHMARK_ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = BENCHMARK_ROOT / "scripts"
MATERIALIZE = SCRIPTS / "materialize"
EVALUATE = SCRIPTS / "evaluate.py"


def load_module(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"cannot load {path}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


budget = load_module("set_budget", SCRIPTS / "set-budget.py")
recovery = load_module("recovery_cost", SCRIPTS / "recovery-cost.py")
try:
    runner = load_module("run_fixed_playbook_star", SCRIPTS / "run-fixed-playbook.py")
except ModuleNotFoundError:  # pexpect is optional for the zero-model suite
    runner = None

CONTRACT_INTENT = "The API contract rules: repeated cancellation returns 409."


def state(flow: str = "linear", **overrides):
    values = dict(
        flow=flow,
        run_kind="full",
        run_layers=("L10-domain", "L20-service", "L30-http"),
    )
    values.update(overrides)
    return runner.PlaybookState(**values)


@unittest.skipIf(runner is None, "pexpect is unavailable")
class PlaybookDecisionTests(unittest.TestCase):
    def test_happy_path_answers_match_both_flows(self) -> None:
        for flow in ("linear", "star"):
            current = state(flow)
            self.assertEqual(runner.decide("graphify_update_gate", [], current).option, 3)
            self.assertEqual(runner.decide("slice_acceptance_design_gate", [], current).option, 1)
            self.assertEqual(runner.decide("slice_acceptance_validation_gate", [], current).option, 1)
            selection = runner.decide("layer_selection_gate", [], current)
            self.assertEqual((selection.field, selection.value), ("selected_layer", "L10-domain"))

    def test_layer_selection_follows_approved_layers_not_presentations(self) -> None:
        current = state("star", approved_layers=2)
        self.assertEqual(runner.decide("layer_selection_gate", [], current).value, "L30-http")
        self.assertEqual(runner.decide("layer_approval_gate", [], current).option, 2)

    def test_diagnostic_stop_option_differs_per_flow(self) -> None:
        linear = state("linear", run_kind="one-layer-diagnostic", run_layers=("L10-domain",))
        star = state("star", run_kind="one-layer-diagnostic", run_layers=("L10-domain",))
        self.assertEqual(runner.decide("layer_approval_gate", [], linear).option, 4)
        self.assertEqual(runner.decide("layer_approval_gate", [], star).option, 5)

    def test_star_only_layer_map_gate_and_linear_map_revision_selects(self) -> None:
        self.assertEqual(runner.decide("layer_map_gate", [], state("star")).option, 1)
        with self.assertRaises(runner.UnexpectedGateError):
            runner.decide("layer_map_gate", [], state("linear"))
        revision = runner.decide("layer_map_revision_gate", [], state("linear"))
        self.assertEqual(revision.field, "selected_layer")

    def test_linear_recovery_gates_carry_the_case_intent(self) -> None:
        current = state("linear", intent=CONTRACT_INTENT)
        for gate, option in (
            ("checkpoint_gate", 1),
            ("agent_test_checkpoint_gate", 1),
            ("slice_acceptance_blocked_gate", 1),
            ("slice_acceptance_final_gate", 2),
        ):
            answer = runner.decide(gate, [], current)
            self.assertEqual((answer.option, answer.field, answer.value), (option, "feedback", CONTRACT_INTENT))

    def test_unknown_gate_is_non_comparable(self) -> None:
        with self.assertRaises(runner.UnexpectedGateError):
            runner.decide("slice_selection_gate", [], state())

    def test_confirm_gate_writes_the_intent_before_accepting_a_target(self) -> None:
        options = [
            (1, "Accept: fast-change"),
            (2, "Alternative: layer-todo — fix the todo"),
            (3, "Stop the run"),
            (4, "✎ Write your own"),
        ]
        targeted = state("star", intent=CONTRACT_INTENT, intent_targets=("layer-todo",))
        first = runner.decide("confirm_gate", options, targeted)
        self.assertEqual((first.option, first.field, first.value), (4, "answer", CONTRACT_INTENT))
        self.assertEqual(runner.decide("confirm_gate", options, targeted).option, 2)
        accept = [(1, "Accept: acceptance-design"), (2, "Stop the run"), (3, "✎ Write your own")]
        targeted = state("star", intent=CONTRACT_INTENT, intent_targets=("acceptance-design",), intent_given=True)
        self.assertEqual(runner.decide("confirm_gate", accept, targeted).option, 1)

    def test_ask_human_retry_is_never_chosen_in_intent_mode(self) -> None:
        # Regression: the first full run looped on "Retry: requirements".
        options = [
            (1, "Review in the spoke gate: requirements_revision_gate"),
            (2, "Retry: requirements"),
            (3, "Stop the run"),
            (4, "✎ Write your own"),
        ]
        for given in (False, True):
            current = state("star", intent=CONTRACT_INTENT, intent_targets=("requirements",), intent_given=given)
            answer = runner.decide("confirm_gate", options, current)
            self.assertEqual((answer.option, answer.field), (4, "answer"))

    def test_escalation_cap_stops_the_run(self) -> None:
        options = [(1, "Continue (+5 escalations)"), (2, "Stop the run")]
        current = state("star", intent=CONTRACT_INTENT, intent_targets=("requirements",))
        self.assertEqual(runner.decide("confirm_gate", options, current).option, 2)

    def test_confirm_gate_without_intent_accepts_the_proposal(self) -> None:
        options = [(1, "Accept: acceptance-design"), (2, "Retry: acceptance-build"), (3, "Stop the run")]
        self.assertEqual(runner.decide("confirm_gate", options, state("star")).option, 1)

    def test_options_parse_from_rendered_gate_text(self) -> None:
        text = "Options:\r\n  [1] Accept: layer-todo\r\n  [2] Stop the run\r\n  [3] ✎ Write your own\r\n"
        self.assertEqual(
            runner.parse_options(text),
            [(1, "Accept: layer-todo"), (2, "Stop the run"), (3, "✎ Write your own")],
        )

    def test_gate_header_tolerates_ansi_styling(self) -> None:
        line = "┌─ Agent: \x1b[1mgraphify_update_gate\x1b[0m\x1b[2m [iter 1]\x1b[0m"
        match = re.search(runner.GATE_HEADER, runner.strip_ansi(line))
        self.assertIsNotNone(match)
        self.assertEqual(match.group("gate"), "graphify_update_gate")


class BudgetTests(unittest.TestCase):
    def test_sets_enforced_budget_and_replaces_existing_values(self) -> None:
        text = "workflow:\n  limits:\n    max_iterations: 500\n    budget_usd: 5.0\n    budget_mode: audit\n  input:\n    x: 1\n"
        updated = budget.set_budget(text, 5.0)
        self.assertIn("    max_iterations: 500\n    budget_usd: 5.0\n    budget_mode: enforce\n  input:", updated)
        self.assertEqual(updated.count("budget_mode"), 1)


class MaterializeTests(unittest.TestCase):
    def test_contract_case_adds_protected_test_intent_and_enforced_budget(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            project = Path(directory) / "project"
            materialized = subprocess.run(
                [str(MATERIALIZE), "--case", "contract-incoherence", "--flow", "star",
                 "--budget-usd", "5", "--destination", str(project)],
                check=False, capture_output=True, text=True,
            )
            self.assertEqual(materialized.returncode, 0, materialized.stderr)
            case = json.loads((project / ".benchmark" / "case.json").read_text(encoding="utf-8"))
            contract = project / "internal" / "httpapi" / "cancel_contract_test.go"
            star = (project / "workflows" / "conductor" / "layered-star.yaml").read_text(encoding="utf-8")
            linear = (project / "workflows" / "conductor" / "layered-tdd.yaml").read_text(encoding="utf-8")
            baseline = subprocess.run(["go", "test", "./..."], cwd=project, capture_output=True, text=True)

            self.assertEqual(case["flow"], "star")
            self.assertEqual(case["budget_usd"], 5)
            self.assertIn("409", case["intent"])
            self.assertIn("layer-todo", case["intent_targets"])
            self.assertTrue(contract.is_file())
            self.assertIn("budget_mode: enforce", star)
            self.assertIn("budget_mode: enforce", linear)
            self.assertEqual(baseline.returncode, 0, baseline.stdout + baseline.stderr)

    def test_unknown_flow_is_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            result = subprocess.run(
                [str(MATERIALIZE), "--flow", "mesh", "--destination", str(Path(directory) / "p")],
                check=False, capture_output=True, text=True,
            )
        self.assertEqual(result.returncode, 2)


class EvaluateScopeTests(unittest.TestCase):
    def test_diagnostic_ignores_pending_outer_acceptance_tests(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            project = Path(directory) / "project"
            subprocess.run(
                [str(MATERIALIZE), "--destination", str(project), "--diagnostic-layer", "L10-domain"],
                check=True, capture_output=True, text=True,
            )
            order = project / "internal" / "orders" / "order.go"
            order.write_text(
                order.read_text(encoding="utf-8").replace(
                    'StatusFulfilled Status = "fulfilled"',
                    'StatusFulfilled Status = "fulfilled"\n\tStatusCancelled Status = "cancelled"',
                ).replace(
                    'var ErrNotFound = errors.New("order not found")',
                    'var (\n\tErrNotFound = errors.New("order not found")\n'
                    '\tErrCannotCancel = errors.New("order cannot be cancelled")\n)',
                )
                + "\nfunc (o Order) Cancel() (Order, bool, error) {\n"
                "\tswitch o.Status {\n\tcase StatusCancelled:\n\t\treturn o, false, nil\n"
                "\tcase StatusPending:\n\t\to.Status = StatusCancelled\n\t\treturn o, true, nil\n\t}\n"
                "\treturn o, false, ErrCannotCancel\n}\n",
                encoding="utf-8",
            )
            # A pending outer acceptance test that only passes after L30.
            (project / "internal" / "httpapi" / "pending_acceptance_test.go").write_text(
                'package httpapi\n\nimport "testing"\n\n'
                'func TestPendingOuterAcceptance(t *testing.T) { t.Fatal("pending until L30") }\n',
                encoding="utf-8",
            )
            evaluated = subprocess.run(
                [sys.executable, str(EVALUATE), str(project)], check=False, capture_output=True, text=True,
            )
            result = json.loads((project / ".benchmark" / "evaluation.json").read_text(encoding="utf-8"))

        self.assertEqual(evaluated.returncode, 0, evaluated.stdout + evaluated.stderr)
        self.assertTrue(result["oracle_passed"])


class RecoveryCostTests(unittest.TestCase):
    @staticmethod
    def event(kind: str, timestamp: float, **data):
        return {"type": kind, "timestamp": timestamp, "data": data}

    def test_window_starts_at_the_detecting_agent_and_ends_at_next_approval(self) -> None:
        events = [
            self.event("agent_completed", 1, agent_name="layer_todo_generator", cost_usd=0.2),
            self.event("agent_completed", 2, agent_name="implementor", cost_usd=0.1),
            self.event("agent_completed", 3, agent_name="hub", cost_usd=0.001),
            self.event("gate_presented", 4, agent_name="confirm_gate"),
            self.event("gate_resolved", 5, agent_name="confirm_gate", selected_option="Accept: layer-todo"),
            self.event("agent_completed", 6, agent_name="layer_todo_reviser", cost_usd=0.05),
            self.event("agent_completed", 7, agent_name="implementor", cost_usd=0.1),
            self.event("gate_resolved", 8, agent_name="layer_approval_gate", selected_option="approve_more_layers"),
            self.event("agent_completed", 9, agent_name="layer_todo_generator", cost_usd=0.2),
        ]
        result = recovery.recovery_cost(events)
        self.assertTrue(result["recovered"])
        self.assertEqual(result["detected_by"], "implementor")
        self.assertEqual(result["recovery_agents"], ["hub", "layer_todo_reviser", "implementor"])
        self.assertAlmostEqual(result["recovery_cost_usd"], 0.151)

    def test_run_without_recovery_gate_reports_no_detection(self) -> None:
        events = [self.event("gate_presented", 1, agent_name="layer_todo_gate")]
        self.assertEqual(recovery.recovery_cost(events), {"detected": False})


if __name__ == "__main__":
    unittest.main()


class MultilinePromptTests(unittest.TestCase):
    def test_multiline_prompt_matches_through_ansi_styling(self):
        styled = ("\x1b[2mEnter your answer. Finish with \x1b[0m\x1b[2m'.'\x1b[0m"
                  "\x1b[2m on its own line \x1b[0m")
        self.assertRegex(runner.strip_ansi(styled), runner.MULTILINE_PROMPT)
        self.assertRegex("Finish with '.' on its own line", runner.MULTILINE_PROMPT)


@unittest.skipIf(runner is None, "pexpect is unavailable")
class TodoNamingGateTests(unittest.TestCase):
    def test_todo_naming_failure_revises_the_map_with_the_intent(self):
        options = [(1, "Revise the layer map and its todos."), (2, "Stop this slice.")]
        for flow in ("linear", "star"):
            answer = runner.decide("layer_todo_naming_gate", options, state(flow, intent="Fix the todo names."))
            self.assertEqual((answer.option, answer.field, answer.value), (1, "feedback", "Fix the todo names."))
        self.assertIn("layer_todo_naming_gate", runner.RECOVERY_GATES)
        self.assertIn("layer_todo_naming_gate", recovery.RECOVERY_GATES)


# Confirmation boxes from the 2026-11-16 contract-incoherence star run.
CONTRADICTING_BOX = """
│ Proposal: acceptance-design (confidence high). Reason: The incoherence is in │
│ the approved slice acceptance contract.                                      │
│ Brief for acceptance-design: Reconcile the slice acceptance contract with    │
│ the fixed request: a repeated cancellation succeeds with HTTP 200, while     │
│ ErrCannotCancel returns 409. Do not modify the approved API contract test.   │
│ Consequences: these facts become stale and must be re-verified:              │
"""
ALIGNED_BOX = """
│ Brief for requirements: Revise the requirement so the first cancellation     │
│ returns the cancelled order with 200, but repeated cancellation returns 409  │
│ Conflict to match internal/httpapi/cancel_contract_test.go.                  │
│ Consequences: these facts become stale and must be re-verified:              │
"""
REJECTS = (r"(?i)repeat\w*[^.;]{0,80}\b200\b",)


@unittest.skipIf(runner is None, "pexpect is unavailable")
class IntentRejectTests(unittest.TestCase):
    OPTIONS = [(1, "Accept: acceptance-design"), (2, "Review in the spoke gate: layer_approval_gate"),
               (3, "Retry: layer-review"), (4, "Stop the run"), (5, "✎ Write your own")]

    def test_brief_is_read_from_the_wrapped_box(self):
        self.assertTrue(runner.proposal_brief(CONTRADICTING_BOX).startswith("Reconcile the slice acceptance contract"))
        self.assertNotIn("Consequences", runner.proposal_brief(CONTRADICTING_BOX))

    def test_a_brief_that_contradicts_the_intent_is_never_accepted(self):
        played = state("star", intent=CONTRACT_INTENT, intent_targets=("acceptance-design",),
                       intent_rejects=REJECTS, intent_given=True)
        answer = runner.decide("confirm_gate", self.OPTIONS, played, CONTRADICTING_BOX)
        self.assertEqual((answer.option, answer.field, answer.value), (5, "answer", CONTRACT_INTENT))

    def test_an_aligned_brief_is_accepted(self):
        played = state("star", intent=CONTRACT_INTENT, intent_targets=("requirements",),
                       intent_rejects=REJECTS, intent_given=True)
        options = [(1, "Accept: requirements"), (2, "Stop the run"), (3, "✎ Write your own")]
        self.assertEqual(runner.decide("confirm_gate", options, played, ALIGNED_BOX).option, 1)

    def test_the_contract_case_declares_its_reject_pattern(self):
        case = json.loads((BENCHMARK_ROOT / "cases" / "contract-incoherence" / "case.json").read_text())
        self.assertTrue(any(re.search(p, runner.proposal_brief(CONTRADICTING_BOX)) for p in case["intent_rejects"]))
        self.assertFalse(any(re.search(p, runner.proposal_brief(ALIGNED_BOX)) for p in case["intent_rejects"]))


@unittest.skipIf(runner is None, "pexpect is unavailable")
class RunEndTests(unittest.TestCase):
    """The 2026-12-23 star run reopened L30 from the final review, then stopped."""

    def test_reapproving_after_the_last_layer_goes_to_the_final_review(self):
        self.assertEqual([runner.layer_approval_response("full", i, 3)[0] for i in range(5)], [1, 1, 2, 2, 2])

    def test_a_stopped_run_is_not_completed_even_with_every_layer_approved(self):
        self.assertEqual(runner.run_status("full", 0, 4, 3, "stopped"), "stopped")
        self.assertEqual(runner.run_status("full", 0, 3, 3, ""), "stopped")
        self.assertEqual(runner.run_status("full", 0, 3, 3, "done"), "completed")
        self.assertEqual(runner.run_status("full", 0, 2, 3, "done"), "stopped")
        self.assertEqual(runner.run_status("one-layer-diagnostic", 0, 1, 1, "stopped"), "completed")

    def test_terminal_step_is_read_from_the_events(self):
        with tempfile.TemporaryDirectory() as directory:
            log = Path(directory) / "events.jsonl"
            log.write_text("\n".join(json.dumps(e) for e in (
                {"type": "agent_started", "data": {"agent_name": "star_step"}},
                {"type": "agent_started", "data": {"agent_name": "stopped"}},
                {"type": "workflow_completed", "data": {"status": "success"}})))
            self.assertEqual(runner.terminal_step(log), "stopped")
        self.assertEqual(runner.terminal_step(None), "")
