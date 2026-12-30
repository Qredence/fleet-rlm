"""Ordered publications and independent answer keys for the project reuse study."""

import json
from pathlib import Path


def cases():
    for line in Path(__file__).with_name("cases.jsonl").read_text().splitlines():
        case = json.loads(line)
        name = case["file"]
        for index, variant in enumerate(
            ("repeat", "update", "override" if "override" in case else "missing")
        ):
            files = [("unrelated.txt", "Office closed on Fridays.")]
            files.extend(case.get("extra", {}).items())
            if variant != "missing":
                files.append((name, case["before"]))
                if index:
                    files.append((name, case["after"]))
            else:
                files.append(("summary.txt", "Unverified previous answer: " + case["answers"][0]))
            task = case["override"] if variant == "override" else case["task"]
            required = [name, *case.get("extra", {})]
            if variant == "override":
                required = [case.get("override_source", name)]
            elif variant == "missing":
                required = []
            question = (
                f"{task} Required original: {required[0] if required else name}. "
                "Reply only with the value or MISSING if the original is absent."
            )
            if case.get("artifact"):
                question += " Also save the exact answer to /workspace/artifacts/value.txt."
            yield {
                "family": case["name"],
                "group": case["group"],
                "variant": variant,
                "question": question,
                "expected": case["answers"][index],
                "files": files,
                "required": required,
                "artifact": case.get("artifact", False),
            }
