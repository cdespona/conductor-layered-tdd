from __future__ import annotations

import contextlib
import io
import json
import re
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from test_workflow_optimizations import (
    WORKFLOW, SCRIPTS, load_module, working_directory,
)

acceptance = load_module("slice_acceptance", SCRIPTS / "slice-acceptance.py")


class SliceAcceptanceTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.root = Path(self.directory.name)
        self.cwd = working_directory(self.root)
        self.cwd.__enter__()
        self.addCleanup(self.cwd.__exit__, None, None, None)
        self.git("init", "-q")
        (self.root / ".gitignore").write_text("__pycache__/\n")
        (self.root / "product.py").write_text("print('pending')\n")
        self.git("add", ".")
        self.git("-c", "user.name=Test", "-c", "user.email=test@example.com", "commit", "-qm", "baseline")
        self.plan_path = Path(".github/plans/slice/02-slice-acceptance.json")
        self.plan_path.parent.mkdir(parents=True)
        self.plan = {
            "mode": "behavior", "scenario": "Given a pending order, when cancelled, then its status is cancelled",
            "boundary": "product CLI", "design_decisions": "CLI driver and pending order setup",
            "determinism": "fresh directory, no clock or network", "setup_safety": "initial state only",
            "unresolved_questions": [], "allowed_files": ["at.py", "order.json"],
            "protected_files": ["at.py", "order.json"], "forbidden_files": ["product.py"],
            "readiness_command": "python3 -c \"from pathlib import Path; import json; compile(Path('at.py').read_text(), 'at.py', 'exec'); assert json.loads(Path('order.json').read_text())['status'] == 'pending'\"",
            "regression_command": "python3 -c \"from pathlib import Path; compile(Path('product.py').read_text(), 'product.py', 'exec')\"",
            "acceptance_tests": [{
                "id": "test_cancel", "scenario": "Cancellation persists", "file": "at.py",
                "command": "python3 -m unittest -v at.Acceptance.test_cancel",
                "red_result_line": "at.Acceptance.test_cancel ... FAIL",
                "green_result_line": "at.Acceptance.test_cancel ... ok",
                "expected_red_exit": 1, "expected_failure_marker": "order status should be cancelled",
            }],
        }
        self.write_plan()

    def git(self, *args):
        return subprocess.run(["git", *args], capture_output=True, text=True, check=True).stdout

    def write_plan(self):
        self.plan_path.write_text(json.dumps(self.plan))

    def prepare(self):
        result = acceptance.prepare(self.plan_path)
        self.state_path = Path(result["state_path"])
        self.addCleanup(self.state_path.unlink, missing_ok=True)
        return result

    def build(self):
        Path("order.json").write_text('{"status":"pending"}\n')
        Path("at.py").write_text(
            "import json, subprocess, sys, unittest\n"
            "from pathlib import Path\n"
            "class Acceptance(unittest.TestCase):\n"
            "    def __str__(self): return self.id()\n"
            "    def test_cancel(self):\n"
            "        self.assertEqual(json.loads(Path('order.json').read_text())['status'], 'pending')\n"
            "        observed = subprocess.check_output([sys.executable, 'product.py'], text=True).strip()\n"
            "        self.assertEqual(observed, 'cancelled', 'order status should be cancelled')\n"
        )

    def approve(self):
        self.prepare()
        self.build()
        self.assertTrue(acceptance.execute("verify", self.state_path)["proceed"])
        self.assertTrue(acceptance.execute("approve", self.state_path)["proceed"])

    def test_complete_outer_cycle_keeps_product_for_layers(self):
        self.approve()
        self.assertEqual(Path("product.py").read_text(), "print('pending')\n")
        self.assertTrue(acceptance.execute("check", self.state_path)["proceed"])
        self.assertFalse(acceptance.execute("final", self.state_path)["proceed"])
        Path("product.py").write_text("print('cancelled')\n")
        self.assertTrue(acceptance.execute("final", self.state_path)["proceed"])

    def final_with_failures_on(self, *failing):
        """Run final with a product that gives a wrong answer on these runs of the test."""
        self.approve()
        with tempfile.TemporaryDirectory() as outside:
            runs = Path(outside) / "runs"
            Path("product.py").write_text(
                "from pathlib import Path\n"
                f"runs = Path({str(runs)!r})\n"
                "n = int(runs.read_text()) + 1 if runs.exists() else 1\n"
                "runs.write_text(str(n))\n"
                f"print('glitch' if n in {failing!r} else 'cancelled')\n")
            result = acceptance.execute("final", self.state_path)
            return result, int(runs.read_text())

    def test_a_final_failure_that_repeats_is_reported_as_constant(self):
        result, runs = self.final_with_failures_on(1, 2, 3)
        self.assertFalse(result["proceed"])
        self.assertEqual(runs, 3)
        self.assertIn("Repeated on the same code: failed 2 of 2", result["summary"])
        self.assertNotIn("unstable", result["summary"])

    def test_an_unstable_final_failure_stays_blocked_and_says_so(self):
        for failing, passed in (((1,), 2), ((1, 2), 1)):
            with self.subTest(failing=failing):
                result, runs = self.final_with_failures_on(*failing)
                self.assertFalse(result["proceed"])
                self.assertEqual(runs, 3)
                self.assertIn(f"passed {passed} of 2, so its result is unstable", result["summary"])
                self.assertIn("glitch", result["summary"])  # The original failure is still shown.
                Path("product.py").write_text("print('pending')\n")
                for name in ("at.py", "order.json"):
                    Path(name).unlink()

    def test_a_green_final_runs_each_test_once(self):
        result, runs = self.final_with_failures_on()
        self.assertTrue(result["proceed"])
        self.assertEqual(runs, 1)

    def test_human_validation_cannot_precede_support_verification(self):
        self.prepare()
        with self.assertRaisesRegex(ValueError, "verification must pass"):
            acceptance.execute("approve", self.state_path)
        with self.assertRaisesRegex(ValueError, "human validation"):
            acceptance.execute("check", self.state_path)

    def test_unknown_modeling_decisions_block_prepare(self):
        self.plan["unresolved_questions"] = ["Which persistence representation?"]
        self.write_plan()
        with self.assertRaisesRegex(ValueError, "resolve all"):
            self.prepare()

    def test_explicitly_approved_persistence_setup_is_allowed(self):
        self.plan["allowed_files"].append("model.py")
        self.plan["protected_files"].append("model.py")
        self.write_plan()
        self.prepare()
        self.build()
        Path("model.py").write_text("PENDING = 'pending'\n")
        self.assertTrue(acceptance.execute("verify", self.state_path)["proceed"])

    def test_unapproved_production_edit_is_blocked(self):
        self.prepare()
        self.build()
        Path("product.py").write_text("print('cancelled')\n")
        with self.assertRaisesRegex(ValueError, "boundary violations: product.py"):
            acceptance.execute("verify", self.state_path)

    def test_modified_plan_is_not_implicit_approval(self):
        self.prepare()
        self.build()
        self.plan["allowed_files"].append("product.py")
        self.write_plan()
        with self.assertRaisesRegex(ValueError, "plan was modified"):
            acceptance.execute("verify", self.state_path)

    def test_missing_driver_is_blocker_not_meaningful_red(self):
        self.prepare()
        self.build()
        Path("at.py").unlink()
        with self.assertRaises(OSError):
            acceptance.execute("verify", self.state_path)

    def test_compile_failure_blocks_even_with_expected_assertion_in_source(self):
        self.prepare()
        self.build()
        Path("at.py").write_text("syntax error # order status should be cancelled\n")
        result = acceptance.execute("verify", self.state_path)
        self.assertFalse(result["proceed"])
        self.assertIn("readiness_command failed", result["summary"])
        with self.assertRaises(ValueError):
            acceptance.execute("approve", self.state_path)

    def test_regression_failure_is_never_classified_as_outer_red(self):
        self.plan["regression_command"] = "python3 -c 'raise AssertionError(\"regression\")'"
        self.write_plan()
        self.prepare()
        self.build()
        result = acceptance.execute("verify", self.state_path)
        self.assertFalse(result["proceed"])
        self.assertIn("regression_command failed", result["summary"])
        self.assertEqual(len(result["evidence"]), 2)

    def test_wrong_acceptance_failure_is_blocked(self):
        self.prepare()
        self.build()
        Path("at.py").write_text("raise RuntimeError('driver unavailable')\n")
        self.assertFalse(acceptance.execute("verify", self.state_path)["proceed"])

    def test_both_red_runs_must_match_approved_failure(self):
        self.prepare()
        self.build()
        real_run = acceptance.verification.run
        calls = 0
        def run(*args):
            nonlocal calls
            calls += 1
            result = real_run(*args)
            if calls == 4:
                result["exit_code"] = 0
            return result
        with patch.object(acceptance.verification, "run", side_effect=run):
            self.assertFalse(acceptance.execute("verify", self.state_path)["proceed"])
        self.assertEqual(calls, 4)

    def test_missing_inventory_requires_design_reapproval(self):
        self.plan.pop("acceptance_tests")
        self.write_plan()
        with self.assertRaisesRegex(ValueError, "declare acceptance_tests"):
            self.prepare()

    def test_every_declared_test_must_be_executed(self):
        second = dict(self.plan["acceptance_tests"][0], id="test_read", scenario="Fresh status",
                      command="python3 -m unittest -v at.Acceptance.test_read",
                      red_result_line="at.Acceptance.test_read ... FAIL",
                      green_result_line="at.Acceptance.test_read ... ok")
        self.plan["acceptance_tests"].append(second)
        self.write_plan()
        self.prepare()
        self.build()
        result = acceptance.execute("verify", self.state_path)
        self.assertFalse(result["proceed"])
        self.assertIn("test_read", result["summary"])
        self.assertEqual([entry["test_id"] for entry in result["evidence"][2:]],
                         ["test_cancel", "test_cancel", "test_read"])

    def test_success_without_the_expected_test_result_cannot_close(self):
        self.approve()
        real_run = acceptance.verification.run

        def run(command, kind, limit):
            if kind == "slice-acceptance":
                command = "python3 -c 'pass'"
            return real_run(command, kind, limit)

        with patch.object(acceptance.verification, "run", side_effect=run):
            result = acceptance.execute("final", self.state_path)
        self.assertFalse(result["proceed"])
        self.assertIn("test_cancel", result["summary"])

    def test_unchanged_gherkin_does_not_allow_changed_dsl(self):
        self.approve()
        Path("at.py").write_text("print('fake pass')\n")
        with self.assertRaisesRegex(ValueError, "support changed"):
            acceptance.execute("check", self.state_path)
        with self.assertRaises(ValueError):
            acceptance.execute("final", self.state_path)

    def test_edit_between_verification_and_human_approval_is_blocked(self):
        self.prepare()
        self.build()
        self.assertTrue(acceptance.execute("verify", self.state_path)["proceed"])
        Path("order.json").write_text('{"status":"cancelled"}\n')
        with self.assertRaisesRegex(ValueError, "changed after verification"):
            acceptance.execute("approve", self.state_path)

    def test_source_edit_after_verification_invalidates_actual_change_review(self):
        self.prepare()
        self.build()
        self.assertTrue(acceptance.execute("verify", self.state_path)["proceed"])
        Path("product.py").write_text("print('cancelled')\n")
        with self.assertRaisesRegex(ValueError, "changed after verification"):
            acceptance.execute("approve", self.state_path)

    def test_verification_command_cannot_sneak_in_product_implementation(self):
        self.plan["regression_command"] = "python3 -c \"from pathlib import Path; Path('extra.py').write_text('injected')\""
        self.write_plan()
        self.prepare()
        self.build()
        result = acceptance.execute("verify", self.state_path)
        self.assertFalse(result["proceed"])
        self.assertIn("changed repository sources", result["summary"])

    def test_plan_change_after_approval_requires_human_review(self):
        self.approve()
        self.plan["scenario"] = "weakened scenario"
        self.write_plan()
        with self.assertRaisesRegex(ValueError, "human design approval"):
            acceptance.execute("check", self.state_path)

    def test_preservation_mode_requires_reason_and_green_checks(self):
        self.plan.update(mode="preservation", allowed_files=[], protected_files=[],
                         not_applicable_reason="Remove obsolete private helper; existing behavior stays unchanged",
                         readiness_command=self.plan["regression_command"])
        self.write_plan()
        self.prepare()
        self.assertTrue(acceptance.execute("verify", self.state_path)["proceed"])
        acceptance.execute("approve", self.state_path)
        self.assertTrue(acceptance.execute("final", self.state_path)["proceed"])

    def test_preservation_cannot_silently_skip_acceptance(self):
        self.plan["mode"] = "preservation"
        self.write_plan()
        with self.assertRaisesRegex(ValueError, "justification"):
            self.prepare()

    def test_scope_rejects_globs_parent_traversal_and_symlink_escapes(self):
        for value in ["../escape", "tests/*", "/tmp/test", "workflows/conductor/x.py", "AGENTS.md"]:
            with self.subTest(value=value), self.assertRaises(ValueError):
                acceptance.paths([value])
        Path("escape").symlink_to("/tmp")
        with self.assertRaises(ValueError):
            acceptance.paths(["escape/test.py"])

    def test_forbidden_files_may_name_instruction_and_workflow_files(self):
        self.plan["forbidden_files"] += ["AGENTS.md", "workflows/conductor/layered-tdd.yaml",
                                         ".github/copilot-instructions.md"]
        self.write_plan()
        self.assertTrue(self.prepare()["proceed"])
        for key in ("allowed_files", "protected_files"):
            plan = dict(self.plan, **{key: self.plan[key] + ["AGENTS.md"]})
            self.plan_path.write_text(json.dumps(plan))
            with self.subTest(key=key), self.assertRaisesRegex(ValueError, "invalid acceptance file scope: AGENTS.md"):
                acceptance.read_plan(self.plan_path)

    def test_prose_fields_may_be_a_list_of_statements(self):
        # A planner wrote design_decisions as a list and was told it was "missing" until the run stopped.
        for key in acceptance.PROSE_FIELDS:
            self.plan[key] = ["First decision.", "Second decision."]
        self.write_plan()
        self.assertTrue(self.prepare()["proceed"])

    def test_field_errors_say_what_is_wrong(self):
        for key, value, message in (
            ("design_decisions", None, "missing acceptance design field: design_decisions"),
            ("design_decisions", " ", "empty acceptance design field: design_decisions"),
            ("design_decisions", [], "empty acceptance design field: design_decisions"),
            ("design_decisions", {"a": "b"}, "design_decisions must be a string or an array of strings, not dict"),
            ("design_decisions", ["ok", ""], "design_decisions must contain only nonempty strings"),
            ("design_decisions", ["ok", 3], "design_decisions must contain only nonempty strings"),
            ("regression_command", ["go", "test"], "regression_command must be a string, not list"),
        ):
            with self.subTest(key=key, value=value):
                self.plan_path.write_text(json.dumps(dict(self.plan, **{key: value})))
                with self.assertRaisesRegex(ValueError, message):
                    acceptance.read_plan(self.plan_path)

    def test_every_bad_field_is_reported_at_once(self):
        plan = dict(self.plan, readiness_command=["x"])
        del plan["boundary"]
        self.plan_path.write_text(json.dumps(plan))
        with self.assertRaisesRegex(ValueError, "missing acceptance design field: boundary; .*readiness_command must be a string"):
            acceptance.read_plan(self.plan_path)

    def test_symlink_created_during_support_does_not_expand_scope(self):
        self.prepare()
        self.build()
        Path("order.json").unlink()
        Path("order.json").symlink_to("product.py")
        with self.assertRaisesRegex(ValueError, "invalid acceptance file scope"):
            acceptance.execute("verify", self.state_path)


class ReplanTests(unittest.TestCase):
    def test_only_a_refusal_about_the_plan_asks_for_a_new_plan(self):
        with tempfile.TemporaryDirectory() as directory:
            for action, error, expected in (("prepare", ValueError("missing field"), True),
                                            ("verify", ValueError("support boundary violations: product.py"), False),
                                            ("approve", ValueError("acceptance changed"), False)):
                output = io.StringIO()
                with (patch.object(acceptance, "prepare", side_effect=error), patch.object(acceptance, "execute", side_effect=error),
                      patch.object(sys, "argv", ["x", action, directory]), contextlib.redirect_stdout(output)):
                    acceptance.main()
                self.assertIs(json.loads(output.getvalue())["replan"], expected, action)


class ResultLineTests(unittest.TestCase):
    """2026-12-24 star run: correct code was refused because a test took 0.01s instead of 0.00s."""

    TEST = {"id": "TestA", "red_result_line": "--- FAIL: TestA (0.00s)", "green_result_line": "--- PASS: TestA (0.00s)",
            "expected_red_exit": 1, "expected_failure_marker": "want 409"}

    def matches(self, line, color="green", code=0):
        with tempfile.TemporaryDirectory() as directory:
            log = Path(directory) / "log"
            log.write_text(f"want 409\n{line}\n")
            return acceptance.matches({"exit_code": code, "evidence_path": str(log)}, self.TEST, color)

    def test_the_duration_of_a_test_is_not_part_of_the_evidence(self):
        for line in ("--- PASS: TestA (0.00s)", "--- PASS: TestA (0.01s)", "--- PASS: TestA (12.3s)"):
            self.assertTrue(self.matches(line), line)
        self.assertTrue(self.matches("--- FAIL: TestA (1.02s)", "red", 1))

    def test_everything_else_in_the_line_still_counts(self):
        for line in ("--- FAIL: TestA (0.00s)", "--- PASS: TestAB (0.00s)", "--- PASS: TestA", "    --- PASS: TestA (0.00s)", "PASS"):
            self.assertFalse(self.matches(line), line)

    def test_lines_that_differ_only_in_duration_do_not_distinguish_red_from_green(self):
        test = {**self.TEST, "scenario": "s", "file": "a_test.go", "command": "go test", "red_result_line": "TestA (0.01s)",
                "green_result_line": "TestA (0.00s)"}
        with self.assertRaisesRegex(ValueError, "distinguish red from green"):
            acceptance.validate_tests({"protected_files": ["a_test.go"], "regression_command": "x"}, [test], "acceptance test")


class SliceAcceptanceRoutingTests(unittest.TestCase):
    @staticmethod
    def blocks(workflow=WORKFLOW):
        content = workflow.read_text()
        return {part.splitlines()[0]: part for part in content.split("  - name: ")[1:]}

    def test_planner_revision_sees_the_failure_that_blocked_acceptance(self):
        planners = [self.blocks(flow)["slice_acceptance_planner"] for flow in (WORKFLOW, WORKFLOW.with_name("layered-star.yaml"))]
        prompt = (WORKFLOW.parent / "prompts" / "slice-acceptance-planner.md").read_text()
        for step in ("slice_acceptance_prepare", "slice_acceptance_verify", "slice_acceptance_approve", "slice_acceptance_final"):
            for planner in planners:
                self.assertIn(f"- {step}.output?", planner)
            self.assertIn(step, prompt.split("Latest acceptance failure")[0].rsplit("{% endfor %}", 1)[-1])
        self.assertIn("Latest acceptance failure: {{ step.output.summary }}", prompt)

    def test_all_standard_requirement_approvals_prepare_acceptance_first(self):
        blocks = self.blocks()
        for name in ("requirements_gate", "requirements_revision_gate", "slice_requirements_gate", "slice_requirements_revision_gate"):
            self.assertIn("route: slice_acceptance_planner", blocks[name])
            self.assertNotIn("route: layer_mapper", blocks[name])
        self.assertIn("route: slice_acceptance_prepare", blocks["slice_acceptance_design_gate"])
        self.assertIn("to: slice_acceptance_builder", blocks["slice_acceptance_prepare"])
        self.assertIn("to: slice_acceptance_verify", blocks["slice_acceptance_builder"])
        self.assertIn("to: slice_acceptance_validation_gate", blocks["slice_acceptance_verify"])
        self.assertIn("route: slice_acceptance_approve", blocks["slice_acceptance_validation_gate"])
        self.assertIn("to: layer_mapper", blocks["slice_acceptance_approve"])

    def test_no_other_route_enters_mapping_or_final_review_without_verification(self):
        incoming_map = []; incoming_final = []
        for name, block in self.blocks().items():
            targets = re.findall(r"(?:to|route): ([a-z_]+)", block)
            if "layer_mapper" in targets: incoming_map.append(name)
            if "final_reviewer" in targets: incoming_final.append(name)
        self.assertEqual(incoming_map, ["slice_acceptance_approve"])
        self.assertEqual(incoming_final, ["slice_acceptance_final"])
        self.assertIn("when: \"{{ output.proceed }}\"", self.blocks()["slice_acceptance_final"])

    def test_guards_cover_behavior_cleanup_and_review_paths(self):
        blocks = self.blocks()
        for source, target in (("implementation_context", "layer_snapshot"),
                               ("cleanup_implementation_context", "cleanup_layer_snapshot"),
                               ("layer_diff", "layer_reviewer"),
                               ("cleanup_layer_diff", "cleanup_reviewer")):
            self.assertIn("to: acceptance_guard_" + target, blocks[source])
            self.assertIn("- check", blocks["acceptance_guard_" + target])
        for name in ("red_suite_verifier", "verification_tests", "cleanup_baseline_tests", "cleanup_verification_tests"):
            self.assertIn("slice_acceptance_prepare.output.regression_command", blocks[name])
            self.assertNotIn("workflow.input.test_command", blocks[name])


if __name__ == "__main__":
    unittest.main()
