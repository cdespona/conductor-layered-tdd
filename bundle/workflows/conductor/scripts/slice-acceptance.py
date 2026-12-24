#!/usr/bin/env python3
"""Record bounded acceptance support, verification and human approval before layers."""
from __future__ import annotations

import argparse
import hashlib
import importlib.util
import json
import os
import re
import shlex
import shutil
import subprocess
import tempfile
from pathlib import Path, PurePosixPath


def load(name, filename):
    spec = importlib.util.spec_from_file_location(name, Path(__file__).with_name(filename))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


snapshot = load("acceptance_snapshot", "capture-layer-snapshot.py")
diff = load("acceptance_diff", "create-layer-diff.py")
verification = load("acceptance_verification", "run-verification.py")
ledger = load("acceptance_ledger", "star_ledger.py")


def digest(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def instruction_path(value):
    path = PurePosixPath(value)
    return (value.startswith(("workflows/", ".github/instructions/", ".github/skills/"))
            or path.name in {"AGENTS.md", "CLAUDE.md"}
            or value == ".github/copilot-instructions.md")


def paths(values, forbidden=False):
    # Forbidden files only ever narrow the scope, so naming instruction or
    # workflow files there is a safe, explicit reminder rather than a grant.
    if not isinstance(values, list) or not all(isinstance(v, str) and v for v in values):
        raise ValueError("file scope must be an array of exact repository-relative paths")
    root = Path.cwd().resolve()
    for value in values:
        path = PurePosixPath(value)
        if (path.is_absolute() or ".." in path.parts or value != path.as_posix()
                or any(c in value for c in "*?[]") or value.startswith(".git/")
                or (not forbidden and instruction_path(value))
                or not (root / value).resolve().is_relative_to(root)
                or (root / value).is_symlink() or (root / value).is_dir()):
            raise ValueError(f"invalid acceptance file scope: {value}")
    return sorted(set(values))


# People read the prose fields, so a list of statements is as good as one text.
# Commands are executed and must be one string.
PROSE_FIELDS = ("scenario", "boundary", "design_decisions", "determinism", "setup_safety")
COMMAND_FIELDS = ("readiness_command", "regression_command")


def field_problem(plan, key):
    if key not in plan or plan[key] is None:
        return f"missing acceptance design field: {key}"
    value = plan[key]
    if isinstance(value, str):
        return "" if value.strip() else f"empty acceptance design field: {key}"
    if key in COMMAND_FIELDS:
        return f"acceptance design field {key} must be a string, not {type(value).__name__}"
    if not isinstance(value, list):
        return f"acceptance design field {key} must be a string or an array of strings, not {type(value).__name__}"
    if not value:
        return f"empty acceptance design field: {key}"
    if not all(isinstance(item, str) and item.strip() for item in value):
        return f"acceptance design field {key} must contain only nonempty strings"
    return ""


def read_plan(path):
    plan = json.loads(path.read_text())
    if not isinstance(plan, dict):
        raise ValueError("acceptance plan must be a JSON object")
    if plan.get("mode") not in {"behavior", "preservation"}:
        raise ValueError("mode must be behavior or preservation")
    if plan.get("unresolved_questions") != []:
        raise ValueError("resolve all acceptance design questions before approval")
    problems = [problem for key in PROSE_FIELDS + COMMAND_FIELDS if (problem := field_problem(plan, key))]
    if problems:
        raise ValueError("; ".join(problems))
    for key in ("allowed_files", "protected_files", "forbidden_files"):
        plan[key] = paths(plan.get(key), forbidden=key == "forbidden_files")
    if set(plan["allowed_files"]) & set(plan["forbidden_files"]):
        raise ValueError("allowed and forbidden files overlap")
    if plan["mode"] == "behavior":
        expected_tests(plan)
        known_failures(plan)
    elif plan.get("reapproval"):
        raise ValueError("reapproval applies to behavior mode only")
    elif not isinstance(plan.get("not_applicable_reason"), str) or not plan["not_applicable_reason"].strip():
        raise ValueError("preservation requires an explicit no-new-behavior justification")
    if path.as_posix() in plan["allowed_files"]:
        raise ValueError("support author cannot edit the approved plan")
    return plan


FINAL_REPEATS = 2
DURATION = re.compile(r"\(\d+(?:\.\d+)?\s?m?s\)$")


def same_line(line):
    """A result line without the test's duration, which changes from run to run."""
    return DURATION.sub("(<duration>)", line.rstrip())


def printed_line(expected, log):
    return same_line(expected) in map(same_line, log.splitlines())


def expected_tests(plan):
    tests = plan.get("acceptance_tests")
    if not isinstance(tests, list) or not tests:
        raise ValueError("declare acceptance_tests and reapprove the behavior acceptance design")
    return validate_tests(plan, tests, "acceptance test")


def validate_tests(plan, tests, label):
    ids, commands = set(), set()
    for test in tests:
        if not isinstance(test, dict):
            raise ValueError(f"each {label} must be an object")
        for key in ("id", "scenario", "file", "command", "red_result_line",
                    "green_result_line", "expected_failure_marker"):
            value = test.get(key)
            if not isinstance(value, str) or not value.strip() or value != value.strip() or "\n" in value or "\r" in value:
                raise ValueError(f"{label} requires a nonempty single-line {key}")
        if test["file"] not in plan["protected_files"]:
            raise ValueError(f"expected {label} file must be protected: {test['file']}")
        if test["id"] in ids or test["command"] in commands:
            raise ValueError(f"{label} ids and focused commands must be unique")
        ids.add(test["id"])
        commands.add(test["command"])
        if test["command"] == plan["regression_command"]:
            raise ValueError("regression must explicitly exclude pending slice acceptance tests")
        if (same_line(test["red_result_line"]) == same_line(test["green_result_line"])
                or any(test["id"] not in test[key] for key in ("red_result_line", "green_result_line"))):
            raise ValueError(f"{label} result lines must identify the test and distinguish red from green")
        code = test.get("expected_red_exit")
        if type(code) is not int or not 1 <= code <= 125:
            raise ValueError("expected_red_exit must identify an ordinary test failure")
    return tests


# Re-approval: once layers changed the product, a corrected contract meets
# regression tests that only later product work can turn green, and acceptance
# tests that are already green. After a human ruling both are accepted when
# named and proven; everything else, and the final check, stays strict.
def known_failures(plan):
    reapproval = plan.get("reapproval")
    if not reapproval:
        return []
    if not isinstance(reapproval, dict):
        raise ValueError("reapproval must be an object")
    if not isinstance(reapproval.get("ruling"), str) or not reapproval["ruling"].strip():
        raise ValueError("reapproval requires the id of the human ruling behind it")
    failures = reapproval.get("known_failures")
    if not isinstance(failures, list):
        raise ValueError("reapproval known_failures must be an array")
    validate_tests(plan, failures, "known failure")
    if {f["id"] for f in failures} & {t["id"] for t in expected_tests(plan)}:
        raise ValueError("a pending acceptance test cannot also be a known regression failure")
    command = reapproval.get("regression_command")
    if failures and (not isinstance(command, str) or not command.strip() or command == plan["regression_command"]):
        raise ValueError("reapproval regression_command must be the regression without exactly the known failures")
    return failures


def earlier_approval(plan_path, plan):
    """Last human-approved contract of this plan, or None. Only the star ledger records it."""
    path = ledger.ledger_path(plan_path.parent)
    reapproval = plan.get("reapproval")
    if not path.is_file():
        if reapproval:
            raise ValueError("reapproval needs the run ledger that records the human ruling")
        return None
    try:
        snapshot_ = ledger.Ledger.load(path).snapshot
    except ledger.LedgerError as error:
        if reapproval:
            raise ValueError(str(error)) from error
        return None
    if reapproval and reapproval["ruling"] not in {r.get("id") for r in snapshot_.get("rulings", [])}:
        raise ValueError(f"{reapproval['ruling']} is not a human ruling of this run")
    record = snapshot_.get("facts", {}).get("acceptance.state_path") or {}
    try:
        state = json.loads(Path(record.get("value") or "").read_text())
    except (OSError, ValueError):
        state = {}
    if state.get("plan_path") != str(plan_path.resolve()):
        state = {}
    # A rejected attempt carries the approval that preceded it.
    found = state if state.get("status") == "approved" else state.get("earlier_approval")
    if not found:
        if reapproval:
            raise ValueError("reapproval has no earlier approval to build on; use the normal acceptance rules")
        return None
    ruling = next((r for r in snapshot_.get("rulings", []) if reapproval and r.get("id") == reapproval["ruling"]), {})
    return {"ruling_text": ruling.get("text", ""),
            "tests": found["tests"] if "tests" in found else expected_tests(found["plan"]) if found["plan"]["mode"] == "behavior" else [],
            "support": found["support"] if "support" in found else {
                name: found["protected_hashes"].get(name) for name in found["plan"]["allowed_files"]},
            "protected_hashes": found["protected_hashes"],
            "before_layers_tree": found.get("before_layers_tree") or found["verification_tree"]}


def save(path, state):
    path.write_text(json.dumps(state, indent=2) + "\n")


def prepare(plan_path):
    relative = plan_path.resolve().relative_to(Path.cwd().resolve())
    if (relative.parts[:2] != (".github", "plans") or len(relative.parts) != 4
            or relative.name != "02-slice-acceptance.json" or plan_path.is_symlink()):
        raise ValueError("acceptance plan must be .github/plans/<slice>/02-slice-acceptance.json")
    plan = read_plan(plan_path)
    state = {"plan_path": str(plan_path.resolve()), "plan": plan,
             "plan_hash": digest(plan_path), "snapshot_tree": snapshot.capture()["snapshot_tree"],
             "status": "support-authoring", "repository_root": str(Path.cwd().resolve())}
    earlier = earlier_approval(plan_path, plan)
    if earlier:
        state.update(earlier_approval=earlier, before_layers_tree=earlier["before_layers_tree"])
    with tempfile.NamedTemporaryFile(prefix="conductor-slice-acceptance-", suffix=".json", delete=False) as f:
        state_path = Path(f.name)
    save(state_path, state)
    return {"proceed": True, "state_path": str(state_path),
            "regression_command": plan["regression_command"], "build_required": bool(plan["allowed_files"]),
            "summary": "Human-approved support scope frozen."}


def fingerprints(plan):
    # Recheck paths after authoring: newly created symlinks are not approved files.
    return {name: digest(name) for name in paths(plan["protected_files"])}


def check(state):
    if digest(state["plan_path"]) != state["plan_hash"]:
        raise ValueError("acceptance design changed; human design approval is required again")
    if state.get("status") != "approved":
        raise ValueError("human validation of built acceptance support is required before layers")
    if fingerprints(state["plan"]) != state["protected_hashes"]:
        raise ValueError("approved acceptance test/support changed; return to human acceptance review")


def matches(result, test, color):
    log = Path(result["evidence_path"]).read_text()
    expected_exit = 0 if color == "green" else test["expected_red_exit"]
    return (result["exit_code"] == expected_exit and printed_line(test[color + "_result_line"], log)
            and (color == "green" or test["expected_failure_marker"] in log))


def mismatch(result, test, color):
    """Say which declared evidence is wrong and what the test printed, so the plan or the test can be corrected."""
    log = Path(result["evidence_path"]).read_text(errors="replace")
    expected_exit = 0 if color == "green" else test["expected_red_exit"]
    problems = []
    if result["exit_code"] != expected_exit:
        problems.append(f"exit code {result['exit_code']}, expected {expected_exit}")
    if not printed_line(test[color + "_result_line"], log):
        problems.append(f"{color}_result_line {test[color + '_result_line']!r} is not in its output")
    if color == "red" and test["expected_failure_marker"] not in log:
        problems.append(f"expected_failure_marker {test['expected_failure_marker']!r} is not in its output")
    printed = " | ".join(line.strip() for line in log.splitlines() if line.strip() and not line.startswith("====="))
    return f": {'; '.join(problems)}. It printed: {printed[:700]}"


def run_test(test, kind="slice-acceptance", command=None):
    result = verification.run(command or test["command"], kind, 2048)
    result.update(test_id=test["id"], scenario=test["scenario"], test_file=test["file"])
    return result


def repeat_failure(test, evidence):
    """Repeat a failed final test. The check stays blocked; this only tells a constant failure from an unstable one."""
    passed = 0
    for _ in range(FINAL_REPEATS):
        result = run_test(test)
        evidence.append(result)
        passed += matches(result, test, "green")
    if passed:
        return f" Repeated on the same code: passed {passed} of {FINAL_REPEATS}, so its result is unstable."
    return f" Repeated on the same code: failed {FINAL_REPEATS} of {FINAL_REPEATS}."


def unnamed_failures(result, failures):
    """Failures the runner reports beyond the known ones, when its output can be parsed."""
    names = result.get("failed_test_names") or []
    ids = {f["id"] for f in failures}
    unknown = [n for n in names if not any(i == n or i.startswith(n + "/") for i in ids)]
    if unknown or names:
        return unknown
    count = result.get("failed_count")
    return [f"{count - len(ids)} more"] if count is not None and count > len(ids) else []


def check_known_failures(plan, failures, full, evidence):
    """Return why the red regression is not fully explained by the known failures, or ''."""
    unknown = unnamed_failures(full, failures)
    if unknown:
        return f"regression has a failure outside the known failures: {', '.join(unknown)}"
    rest = verification.run(plan["reapproval"]["regression_command"], "slice-reapproval-regression", 2048)
    evidence.append(rest)
    if rest["exit_code"] != 0:
        return "reapproval regression_command failed: there is a failure outside the known failures"
    log = Path(full["evidence_path"]).read_text()
    for failure in failures:
        if failure["expected_failure_marker"] not in log:
            return f"known failure {failure['id']} did not appear in the full regression"
        for _ in range(2):
            result = run_test(failure, "slice-known-failure")
            evidence.append(result)
            if matches(result, failure, "green"):
                return f"known failure {failure['id']} already passes; remove it"
            if not matches(result, failure, "red"):
                return (f"known failure {failure['id']} did not fail for the declared reason"
                        + mismatch(result, failure, "red"))
    return ""


def earlier_red(plan, test, earlier, evidence):
    """Prove that an already-green acceptance test detects the missing behavior. Return the proof or ''."""
    previous = next((t for t in earlier["tests"] if t["id"] == test["id"]), None)
    if previous is None:
        return ""
    support = set(earlier["support"]) | set(plan["allowed_files"]) | {test["file"]}
    if previous["command"] == test["command"] and all(
            Path(name).is_file() and digest(name) == earlier["protected_hashes"].get(name) for name in support):
        return "earlier approval; support unchanged"
    # The support changed, so run it against the product as it was before the layers.
    directory = tempfile.mkdtemp(prefix="conductor-before-layers-")
    try:
        environment = dict(os.environ, GIT_INDEX_FILE=str(Path(directory) / "index"))
        tree = Path(directory) / "tree"
        for args in (["read-tree", earlier["before_layers_tree"]],
                     ["checkout-index", "-a", f"--prefix={tree}/"]):
            if subprocess.run(["git", *args], env=environment, capture_output=True).returncode != 0:
                return ""
        for name in support:
            target = tree / name
            target.unlink(missing_ok=True)
            if Path(name).is_file():
                target.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(name, target)
        result = run_test(test, "slice-before-layers", f"cd {shlex.quote(str(tree))} || exit 126\n{test['command']}")
        evidence.append(result)
        return "fails on the product as it was before the layers" if matches(result, test, "red") else ""
    finally:
        shutil.rmtree(directory, ignore_errors=True)


def run_checks(plan, final=False, earlier=None):
    evidence, notes = [], []
    # The final check never looks at the exceptions of a re-approval.
    reapproval = None if final or not earlier else plan.get("reapproval")
    failures = known_failures(plan) if reapproval else []
    for field in ("readiness_command", "regression_command"):
        result = verification.run(plan[field], "slice-" + field, 2048)
        evidence.append(result)
        if field == "regression_command" and failures:
            if result["exit_code"] == 0:
                return False, evidence, "regression_command already passes; remove the known failures"
            problem = check_known_failures(plan, failures, result, evidence)
            if problem:
                return False, evidence, problem
            notes.append("known regression failures: " + ", ".join(f["id"] for f in failures))
        elif result["exit_code"] != 0:
            hint = ("; if a human ruling makes it unavoidable until the layers run, declare reapproval in the plan"
                    if field == "regression_command" and earlier and not reapproval else "")
            return False, evidence, f"{field} failed: harness/regression failure is not expected red{hint}"
    if plan["mode"] == "behavior":
        color = "green" if final else "red"
        already_green = []
        for test in expected_tests(plan):
            for _ in range(1 if final else 2):
                result = run_test(test)
                evidence.append(result)
                if matches(result, test, color):
                    continue
                if reapproval and matches(result, test, "green"):
                    proof = earlier_red(plan, test, earlier, evidence)
                    if not proof:
                        return False, evidence, (
                            f"acceptance test {test['id']} already passes and was not shown to fail before the layers "
                            "with its declared red evidence")
                    result["red_proof"] = proof
                    already_green.append(f"{test['id']} ({proof})")
                    break
                phase = "green" if final else "behavioral red"
                blocked = f"acceptance test {test['id']} did not produce the approved {phase} evidence"
                if final:
                    blocked += f".{repeat_failure(test, evidence)} First failure"
                return False, evidence, blocked + mismatch(result, test, color)
        if already_green:
            notes.append("already green: " + ", ".join(already_green))
    if final:
        return True, evidence, "Final acceptance is green."
    summary = "Support checks ready for human semantic validation."
    if reapproval:
        summary = f"Re-approval under ruling {reapproval['ruling']}. " + "; ".join([*notes, summary])
    return True, evidence, summary


def review(plan, earlier, evidence, state_path):
    """What the human must judge in a re-approval: ruling, claimed cause and actual failure side by side."""
    reapproval = plan.get("reapproval")
    if not reapproval or not earlier:
        return ""
    lines = [f"**Re-approval under ruling {reapproval['ruling']}:** {' '.join(earlier['ruling_text'].split())}", ""]
    failures = known_failures(plan)
    if failures:
        lines += ["Does the ruling explain each failure? If one has another cause, do not approve.", ""]
    for number, failure in enumerate(failures, 1):
        log = next(e["evidence_path"] for e in evidence if e.get("test_id") == failure["id"])
        output = Path(log).read_text(errors="replace").splitlines()
        # Runners may print the compared values on the lines before the declared marker.
        at = max(i for i, line in enumerate(output) if failure["expected_failure_marker"] in line)
        actual = [line.replace("`", "'")[:300] for line in output[max(0, at - 5):at + 2]
                  if line.strip() and not line.startswith("=====")]
        lines += [f"{number}. **{failure['id']}** (`{failure['file']}`)",
                  f"    - Claimed cause: {failure['scenario']}",
                  f"    - Log: `{log}`",
                  "    - Actual failure:", "", "        ```text", *(f"        {line}" for line in actual), "        ```", ""]
    proofs = {e["test_id"]: e["red_proof"] for e in evidence if e.get("red_proof")}
    pending = [t["id"] for t in expected_tests(plan) if t["id"] not in proofs]
    lines += ["", "Acceptance tests:", ""]
    lines += [f"- Already passing, {name}: {proof}" for name, proof in proofs.items()]
    if pending:
        lines.append("- Still failing until the layers run: " + ", ".join(pending))
    return "\n".join([*lines, "", f"Full evidence: `{state_path}`"])


def execute(action, state_path):
    state = json.loads(state_path.read_text())
    if str(Path.cwd().resolve()) != state["repository_root"]:
        raise ValueError("acceptance state belongs to another repository")
    plan = state["plan"]
    if plan["mode"] == "behavior":
        expected_tests(plan)
    if action == "verify":
        if digest(state["plan_path"]) != state["plan_hash"]:
            raise ValueError("approved acceptance plan was modified during support authoring")
        after = diff.current_tree()
        changed = diff.git(["diff", "--name-only", "--no-renames", state["snapshot_tree"], after]).splitlines()
        # Exact files only; persistence support uses this explicit scope, not test-author exceptions.
        paths(plan["allowed_files"])
        violations = sorted(set(changed) - set(plan["allowed_files"]))
        violations += sorted(set(changed) & set(plan["forbidden_files"]))
        if violations:
            raise ValueError("support boundary violations: " + ", ".join(sorted(set(violations))))
        protected = fingerprints(plan)
        patch_bytes = diff.git(["diff", "--binary", "--no-renames", state["snapshot_tree"], after], binary=True)
        with tempfile.NamedTemporaryFile(prefix="conductor-slice-support-", suffix=".patch", delete=False) as patch_file:
            patch_file.write(patch_bytes)
            patch_path = patch_file.name
        earlier = state.get("earlier_approval")
        passed, evidence, summary = run_checks(plan, earlier=earlier)
        replan = not passed  # The plan does not match reality: a fact for the hub's decision.
        if (diff.current_tree() != after or digest(state["plan_path"]) != state["plan_hash"]
                or fingerprints(plan) != protected):
            passed, replan, summary = False, False, "verification commands changed repository sources or the approved contract"
        state.update(status="needs-human-validation" if passed else "blocked",
                     changed_files=changed, protected_hashes=protected, evidence=evidence, patch_path=patch_path, verification_tree=after)
        save(state_path, state)
        return {"proceed": passed, "replan": replan, "summary": summary, "changed_files": changed, "patch_path": patch_path, "evidence": evidence,
                "review": review(plan, earlier, evidence, state_path) if passed else ""}
    if action == "approve":
        if state["status"] != "needs-human-validation":
            raise ValueError("support verification must pass before human acceptance approval")
        if (digest(state["plan_path"]) != state["plan_hash"]
                or fingerprints(plan) != state["protected_hashes"]
                or diff.current_tree() != state["verification_tree"]):
            raise ValueError("acceptance changed after verification; reprepare and review actual changes")
        state["status"] = "approved"
        save(state_path, state)
    check(state)
    if action == "final":
        passed, evidence, summary = run_checks(plan, final=True)
        # Commands must not mutate the protected contract either.
        check(state)
        return {"proceed": passed, "summary": summary, "evidence": evidence}
    return {"proceed": True, "summary": "Approved acceptance contract is unchanged."}


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("action", choices=("prepare", "verify", "approve", "check", "final"))
    parser.add_argument("path", type=Path)
    args = parser.parse_args()
    try:
        result = prepare(args.path) if args.action == "prepare" else execute(args.action, args.path)
    except (ValueError, KeyError, OSError, TypeError, SystemExit) as error:
        # Prepare refuses the plan itself. Any other refusal, such as an edit outside
        # the approved scope, is not about the plan: a new plan would hide it.
        result = {"proceed": False, "replan": args.action == "prepare", "summary": str(error)}
    print(json.dumps(result))


if __name__ == "__main__":
    main()
