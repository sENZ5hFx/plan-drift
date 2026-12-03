#!/usr/bin/env python3
"""Draft small experiments from product friction. See plans/operator-workbench.plan.md."""

import argparse
import json

# Each lens changes a distinct part of a workflow, not just the wording.
LENSES = (
    ("skip", "Skip the repeat", "Preserve the last confirmed choice; offer a one-tap reuse action with undo.",
     "Prototype a recent-choice shortcut without saving new personal data.",
     "Measure repeat completion time and accidental reuse."),
    ("recover", "Pick up where you left off", "Make interrupted work resumable at its last safe checkpoint.",
     "Mock one interrupted session and a clear resume screen.",
     "Measure completion after interruption and duplicate actions."),
    ("surface", "Put the next move where the work is", "Show one reversible next action beside the information that justifies it.",
     "Compare one inline action against the current navigation path.",
     "Measure completion time and mistaken submissions."),
    ("combine", "Do the repeat work once", "Group compatible actions under a preview with an individual opt-out.",
     "Prototype a batch preview for three repetitive items.",
     "Measure actions per task and reversals per batch."),
)
TOKENS = {"skip": ("again", "repeat", "re-enter", "manual"),
          "recover": ("interrupt", "lost", "retry", "resume", "wait"),
          "surface": ("find", "search", "unclear", "where", "hidden"),
          "combine": ("batch", "many", "multiple", "each", "queue")}


def bounded(value, field, limit=500):
    if not isinstance(value, str) or not value.strip() or len(value.strip()) > limit:
        raise ValueError(f"{field} must have 1 to {limit} characters")
    return value.strip()


def draft(goal, friction, workflow):
    goal, friction, workflow = (bounded(x, n) for x, n in
                                ((goal, "goal"), (friction, "friction"), (workflow, "workflow")))
    signal = f"{friction} {workflow}".lower()
    ranked = sorted(LENSES, key=lambda lens: -sum(t in signal for t in TOKENS[lens[0]]))
    return {
        "schema_version": 1, "status": "idea_draft", "goal": goal, "friction": friction,
        "current_workflow": workflow, "novelty_verified": False,
        "ideas": [{"lens": key, "title": title, "proposal": proposal,
                   "why_now": f"Address this reported friction: {friction}",
                   "smallest_test": test, "measure": measure,
                   "stop_if": "The prototype does not improve the primary measure versus the current workflow, or increases errors."}
                  for key, title, proposal, test, measure in ranked[:3]],
    }


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--goal", required=True)
    p.add_argument("--friction", required=True)
    p.add_argument("--workflow", required=True)
    a = p.parse_args()
    try:
        print(json.dumps(draft(a.goal, a.friction, a.workflow), indent=2))
    except ValueError as e:
        p.error(str(e))


if __name__ == "__main__":
    main()
