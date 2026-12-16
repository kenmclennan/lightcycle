import hashlib
import json
from dataclasses import dataclass
from typing import Optional


ITEM_ATTACH = "item-attach"


@dataclass(frozen=True)
class ItemAttach:
    atype: str
    label: Optional[str]
    sha256: str

    @classmethod
    def of(cls, atype, label, value):
        return cls(atype, label, hashlib.sha256(value.encode("utf-8")).hexdigest())

    @classmethod
    def parse(cls, record):
        fields = json.loads(record)
        return cls(fields["type"], fields["label"], fields["sha256"])

    def record(self):
        return json.dumps({"type": self.atype, "label": self.label, "sha256": self.sha256})
