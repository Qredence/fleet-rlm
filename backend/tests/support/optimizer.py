"""Decision models that answer from a script."""

import json
from types import SimpleNamespace

from dspy.clients.base_lm import BaseLM

from fleet_rlm import skills


class FakeSkillLM(BaseLM):
    supports_decision_requests = True

    def __init__(self, registry, route):
        super().__init__(model="typesafe:jev-1.14.0", cache=True)
        self.names = {skills.route._field_name(skill): skill.name for skill in registry.skills}
        self.route = route

    def __call__(self, request, **kwargs):
        task = json.loads(request.messages[0].parts[0].value["inputs"]["task"])
        answers = {
            field: {"noul": self.route(task, self.names[field])}
            for field in request.config.extensions["questions"]
        }
        return SimpleNamespace(provider_data={"typesafe": {"answers": answers}})


class FakeMemoryLM(BaseLM):
    """Answer the memory gate with a scripted probability that a turn is worth saving."""

    supports_decision_requests = True

    def __init__(self, *, remember: float = 0.9, other: float = 0.1):
        super().__init__(model="typesafe:jev-latest", cache=True)
        self.remember, self.other = remember, other

    def __call__(self, request, **kwargs):
        task = request.messages[0].parts[0].value["inputs"]["task"]
        answers = {
            "worth_saving": {"noul": self.remember if "Remember" in task else self.other},
            "action": {
                "probabilities": {"insert": 0.85, "update": 0.10, "skip": 0.05},
                "confidence": 0.85,
            },
            "scope": {"probabilities": {"global": 0.80, "session": 0.20}, "confidence": 0.80},
        }
        return SimpleNamespace(provider_data={"typesafe": {"answers": answers}})
