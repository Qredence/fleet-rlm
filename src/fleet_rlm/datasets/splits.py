"""Divide a dataset into the cases that teach, the ones that choose and the ones that score."""

from collections.abc import Callable, Sequence
from random import Random
from typing import Any

from fleet_rlm.optimize.specs import ProgramName

_GATE = {"train": 0.7, "holdout": 0.3}
_SHARES: dict[ProgramName, dict[str, float]] = {
    "agent": {"train": 0.6, "val": 0.2, "holdout": 0.2},
    "skills": _GATE,
    "memory": _GATE,
}


def split_cases[T](
    program: ProgramName, cases: Sequence[T], *, kind: Callable[[T], Any] = lambda _: None
) -> list[list[T]]:
    """Follow each case's own `split`, or share the cases out. A lineage stays in one part.

    Cases of each `kind` are spread over the parts. A gate has no val part, so its val cases score.
    """
    shares = _SHARES[program]
    parts: dict[str, list[T]] = {name: [] for name in shares}
    declared = [getattr(case, "split", None) for case in cases]
    lineages = [getattr(case, "lineage", None) for case in cases]
    if any(declared):
        if not all(declared):
            raise ValueError("Either all rows or no rows may specify 'split'")
        homes: dict[str, str] = {}
        for case, split, lineage in zip(cases, declared, lineages, strict=True):
            part = split if split in parts else "holdout"
            if lineage and homes.setdefault(lineage, part) != part:
                raise ValueError(f"The lineage {lineage!r} appears in more than one split")
            parts[part].append(case)
    else:
        groups: dict[object, list[T]] = {}
        for index, (case, lineage) in enumerate(zip(cases, lineages, strict=True)):
            groups.setdefault(lineage or index, []).append(case)
        order = list(groups.values())
        Random(0).shuffle(order)  # noqa: S311  # Deterministic non-cryptographic dataset split
        order.sort(key=lambda group: repr(kind(group[0])))
        for group in order:
            parts[min(parts, key=lambda name: len(parts[name]) / shares[name])].extend(group)
    if empty := [name for name, part in parts.items() if not part]:
        raise ValueError(f"The dataset needs more rows. Nothing is left for {', '.join(empty)}")
    return list(parts.values())
