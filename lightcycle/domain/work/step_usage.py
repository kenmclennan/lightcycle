from dataclasses import dataclass
from typing import Optional

from lightcycle.domain.money import Cost


@dataclass(frozen=True, slots=True)
class StepUsage:
    id: str
    item: str
    stage: Optional[str]
    role: Optional[str]
    active_seconds: Optional[float]
    usage_input_tokens: int
    usage_output_tokens: int
    usage_cache_read_tokens: int
    usage_cache_creation_tokens: int
    usage_cost_usd: Cost
    usage_cost_basis: Optional[str]
    usage_thinking_tokens: Optional[int]
    usage_api_calls: Optional[int]
    turn_count: int

    @classmethod
    def of(cls, step):
        return cls(
            id=step.id,
            item=step.item,
            stage=step.stage,
            role=step.role,
            active_seconds=step.active_seconds,
            usage_input_tokens=step.usage_input_tokens,
            usage_output_tokens=step.usage_output_tokens,
            usage_cache_read_tokens=step.usage_cache_read_tokens,
            usage_cache_creation_tokens=step.usage_cache_creation_tokens,
            usage_cost_usd=step.usage_cost_usd,
            usage_cost_basis=step.usage_cost_basis,
            usage_thinking_tokens=step.usage_thinking_tokens,
            usage_api_calls=step.usage_api_calls,
            turn_count=step.turn_count,
        )
