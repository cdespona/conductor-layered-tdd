"""Re-approve a corrected acceptance contract after layers already changed the product.

The product answers a first and a repeated cancellation. Layers implement what
the first contract asked for; a human ruling then changes the repeated answer.
"""
from __future__ import annotations

import json
import subprocess
import tempfile
import unittest
import unittest.mock
from pathlib import Path

from test_workflow_optimizations import SCRIPTS, load_module, working_directory

acceptance = load_module("slice_acceptance_reapproval", SCRIPTS / "slice-acceptance.py")
star_ledger = load_module("star_ledger_reapproval", SCRIPTS / "star_ledger.py")

PLAN = Path(".github/plans/slice/02-slice-acceptance.json")
SUITE = """import subprocess, sys, unittest
class {name}(unittest.TestCase):
    def __str__(self): return self.id()
    def ask(self, what): return subprocess.check_output([sys.executable, 'product.py', what], text=True).strip()
"""


def case(name, what, expected):
    return (f"    def test_{name}(self):\n"
            f"        self.assertEqual(self.ask('{what}'), '{expected}', '{name} should answer {expected}')\n")


def suite(name, *cases):
    return SUITE.format(name=name) + "".join(cases)


def entry(module, name, expected):
    test = f"{module}.{module.upper()}.test_{name}"
    return {"id": f"test_{name}", "scenario": f"{name} answers {expected}", "file": f"{module}.py",
            "command": f"python3 -m unittest -v {test}",
            "red_result_line": f"{test} ... FAIL", "green_result_line": f"{test} ... ok",
            "expected_red_exit": 1, "expected_failure_marker": f"{name} should answer {expected}"}


def product(first="none", repeat="none"):
    Path("product.py").write_text(f"import sys\nprint({{'first': '{first}', 'repeat': '{repeat}'}}[sys.argv[1]])\n")


class ReapprovalTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        cwd = working_directory(Path(directory.name))
        cwd.__enter__()
        self.addCleanup(cwd.__exit__, None, None, None)
        subprocess.run(["git", "init", "-q"], check=True)
        Path(".gitignore").write_text("__pycache__/\n")
        product()
        subprocess.run(["git", "add", "."], check=True)
        subprocess.run(["git", "-c", "user.name=T", "-c", "user.email=t@example.com", "commit", "-qm", "base"], check=True)
        PLAN.parent.mkdir(parents=True)
        self.ledger = star_ledger.Ledger(star_ledger.ledger_path(PLAN.parent))
        self.plan = {
            "mode": "behavior", "scenario": "Cancel twice", "boundary": "product CLI",
            "design_decisions": "CLI", "determinism": "no state", "setup_safety": "no setup",
            "unresolved_questions": [], "allowed_files": ["at.py"], "protected_files": ["at.py"],
            "forbidden_files": ["product.py"],
            "readiness_command": "python3 -c 'import at'",
            "regression_command": "python3 -m unittest -v layer",
            "acceptance_tests": [entry("at", "first", "200"), entry("at", "repeat", "200")],
        }
        Path("layer.py").write_text(suite("LAYER", "    def test_smoke(self): self.assertTrue(self.ask('first'))\n"))
        self.write_support("200")
        self.approve_first()

    # -- helpers -----------------------------------------------------------
    def write_support(self, repeat):
        Path("at.py").write_text(suite("AT", case("first", "first", "200"), case("repeat", "repeat", repeat)))

    def prepare(self):
        PLAN.write_text(json.dumps(self.plan))
        self.state = Path(acceptance.prepare(PLAN)["state_path"])
        self.addCleanup(self.state.unlink, missing_ok=True)

    def record(self, approved=None):
        """The router stores the prepared state in the ledger before the next preparation."""
        self.ledger.snapshot["facts"]["acceptance.state_path"] = {"value": str(self.state), "stale": True}
        self.ledger.append("fact", name="acceptance.state_path", value=str(self.state))
        self.ledger.save()

    def approve_first(self):
        self.prepare()
        result = acceptance.execute("verify", self.state)
        self.assertTrue(result["proceed"], result["summary"])
        acceptance.execute("approve", self.state)
        self.record()

    def rule(self):
        self.ledger.snapshot["rulings"].append({"id": "R1", "text": "A repeat answers 409."})
        self.ledger.append("ruling_recorded", id="R1")
        self.ledger.save()

    def late_contract(self):
        """Layers did what the first contract asked; the contract that contradicts it arrives."""
        product("200", "200")
        Path("layer.py").write_text(suite("LAYER", "    def test_smoke(self): self.assertTrue(self.ask('first'))\n",
                                          case("contract", "repeat", "409")))
        self.rule()
        self.write_support("409")
        self.plan["acceptance_tests"][1] = entry("at", "repeat", "409")
        self.plan["protected_files"] = ["at.py", "layer.py"]
        self.plan["reapproval"] = {
            "ruling": "R1", "known_failures": [entry("layer", "contract", "409")],
            "regression_command": "python3 -m unittest -v layer.LAYER.test_smoke",
        }

    def verify(self):
        self.prepare()
        return acceptance.execute("verify", self.state)

    # -- the deadlock ------------------------------------------------------
    def test_corrected_contract_is_reapproved_before_the_product_changes(self):
        self.late_contract()
        result = self.verify()
        self.assertTrue(result["proceed"], result["summary"])
        self.assertIn("R1", result["summary"])
        self.assertIn("test_contract", result["summary"])
        self.assertIn("test_first", result["summary"])
        self.assertTrue(acceptance.execute("approve", self.state)["proceed"])
        self.assertTrue(acceptance.execute("check", self.state)["proceed"])

    def test_the_gate_review_shows_ruling_cause_and_actual_failure(self):
        self.late_contract()
        self.plan["reapproval"]["known_failures"][0]["scenario"] = "The contract test wants what R1 rules"
        review = self.verify()["review"]
        for text in ("R1", "A repeat answers 409.", "**test_contract** (`layer.py`)",
                     "Claimed cause: The contract test wants what R1 rules",
                     "'200' != '409'", "contract should answer 409",
                     "test_first: fails on the product as it was before the layers",
                     "Still failing until the layers run: test_repeat", str(self.state)):
            self.assertIn(text, review)

    def test_there_is_no_reapproval_review_without_a_reapproval(self):
        self.assertEqual(self.verify()["review"], "")
        self.late_contract()
        self.plan["reapproval"]["known_failures"][0]["expected_failure_marker"] = "something else"
        self.assertEqual(self.verify()["review"], "")

    def test_final_has_no_exceptions(self):
        self.late_contract()
        self.verify()
        acceptance.execute("approve", self.state)
        result = acceptance.execute("final", self.state)
        self.assertFalse(result["proceed"])
        self.assertIn("regression_command failed", result["summary"])
        product("200", "409")
        self.assertTrue(acceptance.execute("final", self.state)["proceed"])

    def test_a_rejected_attempt_does_not_lose_the_earlier_approval(self):
        self.late_contract()
        reapproval = self.plan.pop("reapproval")
        self.assertFalse(self.verify()["proceed"])
        self.record()
        self.plan["reapproval"] = reapproval
        self.assertTrue(self.verify()["proceed"])

    # -- what must keep blocking -------------------------------------------
    def test_without_a_declared_reapproval_the_strict_rule_stays(self):
        self.late_contract()
        del self.plan["reapproval"]
        result = self.verify()
        self.assertFalse(result["proceed"])
        self.assertIn("regression_command failed", result["summary"])
        self.assertIn("reapproval", result["summary"])

    def test_an_unnamed_regression_failure_still_blocks(self):
        self.late_contract()
        with Path("layer.py").open("a") as source:
            source.write(case("unrelated", "first", "999"))
        self.plan["reapproval"]["regression_command"] = "python3 -m unittest -v layer.LAYER.test_smoke layer.LAYER.test_unrelated"
        result = self.verify()
        self.assertFalse(result["proceed"])
        self.assertIn("a failure outside the known failures", result["summary"])

    def test_a_failure_hidden_by_the_reduced_command_is_counted(self):
        self.late_contract()
        real_run = acceptance.verification.run

        def run(command, kind, limit):
            result = real_run(command, kind, limit)
            if command == self.plan["regression_command"]:
                result.update(failed_count=2, failed_test_names=["test_contract", "TestHidden"])
            return result

        with unittest.mock.patch.object(acceptance.verification, "run", side_effect=run):
            result = self.verify()
        self.assertFalse(result["proceed"])
        self.assertIn("TestHidden", result["summary"])

    def test_a_known_failure_must_fail_for_the_declared_reason(self):
        self.late_contract()
        self.plan["reapproval"]["known_failures"][0]["expected_failure_marker"] = "something else"
        self.assertFalse(self.verify()["proceed"])

    def test_a_stale_failure_marker_is_reported_with_what_the_test_printed(self):
        # First real run: the changed test kept the marker of the first contract.
        self.late_contract()
        self.plan["acceptance_tests"][1]["expected_failure_marker"] = "repeat should answer 200"
        summary = self.verify()["summary"]
        self.assertIn("acceptance test test_repeat did not produce the approved behavioral red evidence", summary)
        self.assertIn("expected_failure_marker 'repeat should answer 200' is not in its output", summary)
        self.assertIn("repeat should answer 409", summary)
        self.assertNotIn("red_result_line", summary)

    def test_a_green_test_that_should_be_red_reports_exit_code_and_line(self):
        product("200", "200")
        summary = self.verify()["summary"]
        self.assertIn("exit code 0, expected 1", summary)
        self.assertIn("red_result_line", summary)

    def test_a_plan_without_files_needs_no_builder(self):
        self.late_contract()
        self.prepare()
        self.assertIs(acceptance.prepare(PLAN)["build_required"], True)
        self.plan["allowed_files"] = []
        PLAN.write_text(json.dumps(self.plan))
        prepared = acceptance.prepare(PLAN)
        self.addCleanup(Path(prepared["state_path"]).unlink, missing_ok=True)
        self.assertIs(prepared["build_required"], False)
        result = acceptance.execute("verify", Path(prepared["state_path"]))
        self.assertTrue(result["proceed"], result["summary"])

    def test_a_known_failure_that_passes_blocks(self):
        self.late_contract()
        product("200", "409")
        result = self.verify()
        self.assertFalse(result["proceed"])
        self.assertIn("already passes", result["summary"])

    def test_it_needs_a_recorded_ruling(self):
        self.late_contract()
        self.plan["reapproval"]["ruling"] = "R7"
        with self.assertRaisesRegex(ValueError, "R7 is not a human ruling"):
            self.prepare()

    def test_an_edited_ledger_is_not_a_ruling(self):
        self.late_contract()
        document = json.loads(self.ledger.path.read_text())
        document["snapshot"]["rulings"].append({"id": "R2", "text": "forged"})
        self.ledger.path.write_text(json.dumps(document))
        self.plan["reapproval"]["ruling"] = "R2"
        with self.assertRaisesRegex(ValueError, "modified outside the guard"):
            self.prepare()

    def test_it_needs_an_earlier_approval(self):
        self.late_contract()
        self.ledger.snapshot["facts"].clear()
        self.ledger.save()
        with self.assertRaisesRegex(ValueError, "no earlier approval"):
            self.prepare()

    def test_known_failures_must_be_protected(self):
        self.late_contract()
        self.plan["protected_files"] = ["at.py"]
        with self.assertRaisesRegex(ValueError, "must be protected: layer.py"):
            self.prepare()

    def test_a_new_green_acceptance_test_has_no_earlier_failure(self):
        self.late_contract()
        with Path("at.py").open("a") as source:
            source.write(case("added", "first", "200"))
        self.plan["acceptance_tests"].append(entry("at", "added", "200"))
        result = self.verify()
        self.assertFalse(result["proceed"])
        self.assertIn("test_added", result["summary"])

    def test_a_green_test_weakened_to_always_pass_is_caught(self):
        self.late_contract()
        source = Path("at.py").read_text()
        Path("at.py").write_text(source.replace("self.ask('first')", "'200'"))
        result = self.verify()
        self.assertFalse(result["proceed"])
        self.assertIn("test_first", result["summary"])
        self.assertIn("before the layers", result["summary"])

    def test_unchanged_support_reuses_the_earlier_failure(self):
        # Only the regression contract changes, so at.py still holds its earlier evidence.
        product("200", "none")
        self.rule()
        self.plan["reapproval"] = {"ruling": "R1", "known_failures": [], "regression_command": ""}
        result = self.verify()
        self.assertTrue(result["proceed"], result["summary"])
        proofs = [e["red_proof"] for e in result["evidence"] if e.get("red_proof")]
        self.assertEqual(proofs, ["earlier approval; support unchanged"])


if __name__ == "__main__":
    unittest.main()
