from dataclasses import dataclass
from typing import Optional

_KIND_DEFAULTS = {
    "pr": "url",
    "branch": "text",
}


def default_kind_for(atype: str, context_types=frozenset()) -> str:
    if atype in context_types:
        return "filepath"
    return _KIND_DEFAULTS.get(atype, "text")


def provided_path(artifacts, provided_types):
    return next(
        (a.value for a in artifacts if a.kind == "filepath" and a.type in provided_types), None
    )


def type_label(artifact) -> str:
    return "%s (%s)" % (artifact.type, artifact.label) if artifact.label else artifact.type


@dataclass(frozen=True)
class Artifact:
    type: str
    value: str
    label: Optional[str] = None
    internal: bool = False
    kind: Optional[str] = None

    @classmethod
    def from_dict(cls, d: dict) -> "Artifact":
        return cls(
            type=d.get("type"), value=d.get("value"), label=d.get("label"),
            internal=d.get("internal", False), kind=d.get("kind"),
        )

    def as_dict(self) -> dict:
        d = {"type": self.type, "value": self.value}
        if self.label is not None:
            d["label"] = self.label
        if self.internal:
            d["internal"] = self.internal
        if self.kind is not None:
            d["kind"] = self.kind
        return d
