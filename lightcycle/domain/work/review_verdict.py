import json
from dataclasses import dataclass
from typing import Optional, Tuple

REVIEW_VERDICT = "review-verdict"


@dataclass(frozen=True)
class ReviewVerdict:
    pass_outcomes: Tuple[str, ...]
    phase: Optional[str]

    def to_json(self):
        return json.dumps({"pass": list(self.pass_outcomes), "phase": self.phase})

    @classmethod
    def from_json(cls, text):
        data = json.loads(text)
        return cls(tuple(data["pass"]), data["phase"])
