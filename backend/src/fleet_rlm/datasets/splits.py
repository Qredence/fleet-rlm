"""Partition examples without splitting a lineage."""

from __future__ import annotations

import math
import random
from collections import defaultdict
from collections.abc import Callable, Sequence
from typing import Any

import dspy


def example_lineage(example: object) -> str | None:
    raw = getattr(example, "lineage", None)
    return raw.strip() if isinstance(raw, str) and raw.strip() else None


def _example_split(example: dspy.Example) -> str | None:
    raw = getattr(example, "split", None)
    return raw.strip() if isinstance(raw, str) and raw.strip() else None


def _validate_disjoint_lineages(*partitions: Sequence[dspy.Example]) -> None:
    seen: dict[str, int] = {}
    for split_idx, part in enumerate(partitions):
        for example in part:
            lineage = example_lineage(example)
            if lineage is None:
                continue
            prev = seen.get(lineage)
            if prev is not None and prev != split_idx:
                raise ValueError(f"Lineage {lineage!r} leaks across multiple dataset splits")
            seen[lineage] = split_idx


def _group_by_lineage(examples: Sequence[dspy.Example]) -> list[list[dspy.Example]]:
    grouped: dict[str, list[dspy.Example]] = defaultdict(list)
    for index, example in enumerate(examples):
        lineage = example_lineage(example)
        key = f"lineage:{lineage}" if lineage is not None else f"row:{index}"
        grouped[key].append(example)
    return list(grouped.values())


def _explicit_partitions(
    examples: Sequence[dspy.Example], *, merge_validation: bool = False
) -> dict[str, list[dspy.Example]] | None:
    splits = [_example_split(example) for example in examples]
    if not any(splits):
        return None
    if None in splits:
        raise ValueError("Either all examples or no examples may specify 'split'")
    partitions: dict[str, list[dspy.Example]] = defaultdict(list)
    for example, split in zip(examples, splits, strict=True):
        assert split is not None
        partitions["holdout" if merge_validation and split == "val" else split].append(example)
    return partitions


def _train_target(total: int, ratio: float) -> int:
    return max(1, min(total - 1, round(total * ratio)))


def _partition_groups(
    groups: list[list[dspy.Example]], target: int
) -> tuple[list[dspy.Example], list[dspy.Example]]:
    train: list[dspy.Example] = []
    holdout: list[dspy.Example] = []
    for index, group in enumerate(groups, 1):
        into_train = not train or (index < len(groups) and len(train) + len(group) <= target)
        (train if into_train else holdout).extend(group)
    return train, holdout


def _stratified_groups(
    groups: list[list[dspy.Example]],
    *,
    rng: random.Random,
    train_ratio: float,
    total: int,
    stratify_key: Callable[[dspy.Example], Any],
) -> tuple[list[dspy.Example], list[dspy.Example]]:
    strata: dict[Any, list[list[dspy.Example]]] = defaultdict(list)
    for group in groups:
        strata[stratify_key(group[0])].append(group)

    train: list[dspy.Example] = []
    holdout: list[dspy.Example] = []
    leftovers: list[list[dspy.Example]] = []
    for stratum in sorted(strata, key=repr):
        stratum_groups = strata[stratum]
        rng.shuffle(stratum_groups)
        if len(stratum_groups) == 1:
            leftovers.extend(stratum_groups)
            continue
        target = _train_target(sum(map(len, stratum_groups)), train_ratio)
        stratum_train, stratum_holdout = _partition_groups(stratum_groups, target)
        train.extend(stratum_train)
        holdout.extend(stratum_holdout)

    # Singleton strata fill the global target, even if an entire group overshoots it.
    rng.shuffle(leftovers)
    target = _train_target(total, train_ratio)
    for index, group in enumerate(leftovers, 1):
        into_train = not train or (len(train) < target and (holdout or index < len(leftovers)))
        (train if into_train else holdout).extend(group)
    return train, holdout


def split_examples(
    examples: Sequence[dspy.Example],
    *,
    train_ratio: float = 0.7,
    seed: int = 0,
    stratify_key: Callable[[dspy.Example], Any] | None = None,
) -> tuple[list[dspy.Example], list[dspy.Example]]:
    """Deterministically split examples into non-empty, lineage-disjoint train and holdout sets.

    Honors explicit `split` attributes ("train" vs "holdout"/"val") when present on all examples,
    preserves `lineage` grouping when present, and supports optional stratification.
    """
    if not 0.0 < train_ratio < 1.0:
        raise ValueError("train_ratio must be strictly between 0 and 1")
    if len(examples) < 2:
        raise ValueError("At least 2 examples are required to split train and holdout sets")

    if (explicit := _explicit_partitions(examples, merge_validation=True)) is not None:
        train, holdout = explicit["train"], explicit["holdout"]
        if not train or not holdout:
            raise ValueError(
                "Explicit splits must contain at least one 'train' and one 'holdout' example"
            )
        _validate_disjoint_lineages(train, holdout)
        return train, holdout

    has_lineage = any(example_lineage(ex) is not None for ex in examples)
    if not has_lineage and stratify_key is None:
        items = list(examples)
        random.Random(seed).shuffle(items)
        split_at = _train_target(len(items), train_ratio)
        return items[:split_at], items[split_at:]

    groups = _group_by_lineage(examples)
    if len(groups) < 2:
        raise ValueError(
            "At least 2 distinct lineages are required to split train and holdout sets"
        )

    rng = random.Random(seed)
    total = len(examples)
    if stratify_key is None:
        rng.shuffle(groups)
        train, holdout = _partition_groups(groups, _train_target(total, train_ratio))
    else:
        train, holdout = _stratified_groups(
            groups, rng=rng, train_ratio=train_ratio, total=total, stratify_key=stratify_key
        )

    if not train or not holdout:
        raise ValueError("Unable to construct non-empty train and holdout splits")
    _validate_disjoint_lineages(train, holdout)
    return train, holdout


def split_train_val_holdout(
    examples: Sequence[dspy.Example],
    *,
    train_ratio: float = 0.6,
    val_ratio: float = 0.2,
    seed: int = 0,
) -> tuple[list[dspy.Example], list[dspy.Example], list[dspy.Example]]:
    """Deterministically split examples into non-empty, lineage-disjoint train/val/holdout sets.

    Honors explicit `split` attributes ("train"|"val"|"holdout") when present on all examples,
    and keeps rows with the same `lineage` in a single split.
    """
    if not math.isfinite(train_ratio) or not math.isfinite(val_ratio):
        raise ValueError("train_ratio and val_ratio must be finite numbers")
    if train_ratio <= 0.0 or val_ratio <= 0.0 or train_ratio + val_ratio >= 1.0:
        raise ValueError(
            "train_ratio and val_ratio must be positive and sum to strictly less than 1"
        )
    total = len(examples)
    if total < 3:
        raise ValueError(
            "At least 3 examples are required to split train, validation, and holdout sets"
        )

    if (explicit := _explicit_partitions(examples)) is not None:
        train, val, holdout = explicit["train"], explicit["val"], explicit["holdout"]
        if not train or not val or not holdout:
            raise ValueError(
                "Explicit 3-way splits must include non-empty 'train', 'val', and 'holdout' sets"
            )
        _validate_disjoint_lineages(train, val, holdout)
        return train, val, holdout

    train_target = max(1, min(total - 2, round(total * train_ratio)))
    val_target = max(1, min(total - train_target - 1, round(total * val_ratio)))
    if not any(example_lineage(ex) is not None for ex in examples):
        items = list(examples)
        random.Random(seed).shuffle(items)
        val_end = train_target + val_target
        return items[:train_target], items[train_target:val_end], items[val_end:]

    groups = _group_by_lineage(examples)
    if len(groups) < 3:
        raise ValueError(
            "At least 3 distinct lineages are required to split train, validation, and holdout sets"
        )
    random.Random(seed).shuffle(groups)
    holdout_target = total - train_target - val_target

    # Guarantee one group per split first, then assign remaining groups to the split
    # farthest below its target fraction.
    buckets: list[list[dspy.Example]] = [list(groups[0]), list(groups[1]), list(groups[2])]
    targets = (train_target, val_target, holdout_target)
    for group in groups[3:]:
        best_bucket = min(
            range(3),
            key=lambda idx: (len(buckets[idx]) / targets[idx], len(buckets[idx]), idx),
        )
        buckets[best_bucket].extend(group)

    train, val, holdout = buckets
    _validate_disjoint_lineages(train, val, holdout)
    return train, val, holdout
