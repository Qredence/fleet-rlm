"""Serialized identity and state shared by RLM admission, workers, and promotion."""

import hashlib
import json
from typing import Annotated, Any, Literal, Self
from uuid import UUID

from pydantic import BaseModel, ConfigDict, StringConstraints, model_validator

Sha256 = Annotated[str, StringConstraints(pattern=r"^[a-f0-9]{64}$")]


def canonical_json_sha256(value: dict[str, Any], *, allow_nan: bool = False) -> str:
    payload = json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=allow_nan)
    return hashlib.sha256(payload.encode()).hexdigest()


class IncumbentIdentity(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    version: Literal[1]
    source: Literal["promotion", "configured", "default"]
    promotion_id: UUID | None = None
    artifact_sha256: Sha256 | None = None
    state_sha256: Sha256

    @model_validator(mode="after")
    def check_promotion(self) -> Self:
        promoted = self.source == "promotion"
        if promoted != (self.promotion_id is not None) or promoted != (
            self.artifact_sha256 is not None
        ):
            raise ValueError("Incumbent promotion metadata is inconsistent")
        return self


class RlmIncumbent(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    identity: IncumbentIdentity
    state: dict[str, Any]

    @model_validator(mode="after")
    def check_state(self) -> Self:
        if self.identity.state_sha256 != canonical_json_sha256(self.state):
            raise ValueError("Incumbent program state digest does not match admission")
        return self


def snapshot(
    state: dict[str, Any],
    *,
    source: Literal["promotion", "configured", "default"],
    promotion_id: UUID | None = None,
    artifact_sha256: str | None = None,
) -> RlmIncumbent:
    return RlmIncumbent(
        identity=IncumbentIdentity(
            version=1,
            source=source,
            promotion_id=promotion_id,
            artifact_sha256=artifact_sha256,
            state_sha256=canonical_json_sha256(state),
        ),
        state=state,
    )
