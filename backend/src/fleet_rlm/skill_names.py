"""Shared skill names for chat pins and evaluation labels."""

from collections.abc import Collection, Iterator, Mapping

type SkillLabelNames = Mapping[str, tuple[str, str | None]]


def leading_skill_pins(task: str, known: Collection[str]) -> Iterator[str]:
    for token in task.split():
        name = token.removeprefix("@")
        if not token.startswith("@") or name not in known:
            break
        yield name
