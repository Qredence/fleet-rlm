"""Skill files and scripted routing decisions."""

import dspy


def write_skill(root, name, description="Analyze CSV data"):
    path = root / name / "SKILL.md"
    path.parent.mkdir()
    path.write_text(
        f"---\nname: {name}\ndescription: {description}\n"
        "allowed_tools: [inspect_csv, retrieve]\nmcp_servers: [catalog]\n---\n"
        "Inspect the CSV header.\n\n---\nBody after the horizontal rule.\n",
        encoding="utf-8",
    )
    return path


def skill_decisions(predictor, scores):
    decisions = {}
    for field, info in predictor.signature.output_fields.items():
        name = (
            info.annotation.criteria()["true"]
            .removeprefix("The current request needs this workflow: ")
            .partition(":")[0]
        )
        probability = scores.get(name, 0.05)
        decisions[field] = info.annotation(
            value=probability >= predictor.fields[field]["threshold"],
            probability=probability,
            confidence=0.9,
        )
    return dspy.Prediction(**decisions)
