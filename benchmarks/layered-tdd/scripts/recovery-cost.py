#!/usr/bin/env python3
"""Measure the recovery cost of one benchmark run from its Conductor events.

Detection is the completion of the agent whose result led to the first
recovery gate (a checkpoint, a blocked acceptance gate or the star
confirmation gate). The hub call that sits between detection and the star
confirmation is therefore part of the recovery. Recovery ends at the next
approved layer. Cost and calls are summed over model agents in that window.
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path
from typing import Any

RECOVERY_GATES = {
    "checkpoint_gate",
    "agent_test_checkpoint_gate",
    "slice_acceptance_blocked_gate",
    "slice_acceptance_final_gate",
    "test_author_preparation_gate",
    "test_author_result_gate",
    "layer_context_failure_gate",
    "layer_todo_naming_gate",
    "confirm_gate",
}
APPROVALS = {"approve_more_layers", "approve_final_review"}
NOT_DETECTORS = {"hub"}


def load_events(path: Path) -> list[dict[str, Any]]:
    events = []
    for line in path.read_text(encoding="utf-8").splitlines():
        if line.strip():
            event = json.loads(line)
            if isinstance(event, dict):
                events.append(event)
    return events


def model_completions(events: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [
        event for event in events
        if event.get("type") == "agent_completed"
        and isinstance(event.get("data", {}).get("cost_usd"), (int, float))
    ]


def recovery_cost(events: list[dict[str, Any]]) -> dict[str, Any]:
    first_gate = next(
        (
            event for event in events
            if event.get("type") == "gate_presented"
            and event.get("data", {}).get("agent_name") in RECOVERY_GATES
        ),
        None,
    )
    if first_gate is None:
        return {"detected": False}
    gate_time = float(first_gate["timestamp"])
    completions = model_completions(events)
    detector = next(
        (
            event for event in reversed(completions)
            if float(event["timestamp"]) <= gate_time
            and event["data"].get("agent_name") not in NOT_DETECTORS
        ),
        None,
    )
    start = float(detector["timestamp"]) if detector else gate_time
    end_event = next(
        (
            event for event in events
            if event.get("type") == "gate_resolved"
            and float(event["timestamp"]) > gate_time
            and event.get("data", {}).get("agent_name") == "layer_approval_gate"
            and event.get("data", {}).get("selected_option") in APPROVALS
        ),
        None,
    )
    end = float(end_event["timestamp"]) if end_event else None
    window = [
        event for event in completions
        if float(event["timestamp"]) > start and (end is None or float(event["timestamp"]) <= end)
    ]
    return {
        "detected": True,
        "first_recovery_gate": first_gate["data"]["agent_name"],
        "detected_by": detector["data"].get("agent_name") if detector else None,
        "recovered": end is not None,
        "recovery_cost_usd": round(sum(float(e["data"]["cost_usd"]) for e in window), 4),
        "recovery_model_calls": len(window),
        "recovery_seconds": round(end - start, 1) if end is not None else None,
        "recovery_agents": [e["data"].get("agent_name") for e in window],
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("events", type=Path)
    args = parser.parse_args()
    print(json.dumps(recovery_cost(load_events(args.events)), indent=2))


if __name__ == "__main__":
    main()
