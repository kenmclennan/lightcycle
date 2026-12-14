from lightcycle.domain.work.detail import IN_PREFIX, OUT_PREFIX, SPEC_ROW


class _Carried:
    def __init__(self):
        self._by_artifact = {}
        self._by_name = {}
        self._by_value = {}

    def note_field(self, name, value, listing):
        self._by_name[(name, value)] = listing

    def note(self, row, listing):
        value = row.get("value")
        if value is None:
            return None
        name = row.get("name", row.get("type"))
        identity = (name, row.get("label"), value)
        earlier = self._by_artifact.get(identity)
        if earlier is None:
            self._by_artifact[identity] = listing
            self._by_name.setdefault((name, value), listing)
            self._by_value.setdefault(value, listing)
        return earlier

    def once(self, rows, listing):
        out = []
        for row in rows:
            kept_in = self.note(row, listing)
            out.append(dict(row) if kept_in is None else _referring(row, kept_in))
        return out

    def detail(self, row):
        key = row["key"]
        value = row.get("value")
        kept_in = None
        if key == SPEC_ROW:
            kept_in = self._by_value.get(value)
        else:
            for prefix in (IN_PREFIX, OUT_PREFIX):
                if key.startswith(prefix):
                    kept_in = self._by_name.get((key[len(prefix):], value))
        return dict(row) if kept_in is None else _referring(row, kept_in)


def _referring(row, listing):
    out = {k: v for k, v in row.items() if k != "value"}
    out["value_in"] = listing
    return out


def single_copy(surface: dict) -> dict:
    carried = _Carried()
    out = dict(surface)
    inputs = surface.get("inputs")
    if inputs is not None:
        inputs = dict(inputs)
        out["inputs"] = inputs
        description = surface.get("description")
        context = inputs.get("context")
        if description is not None and context is not None and context.get("description") == description:
            carried.note_field("description", description, "description")
            inputs["context"] = dict(context, description={"value_in": "description"})
        current = inputs.get("item") or []
        for row in current:
            carried.note(row, "inputs.item")
        inputs["item"] = [
            dict(row, history=[
                {k: v for k, v in older.items() if k != "value"} for older in row["history"]
            ])
            if "history" in row else dict(row)
            for row in current
        ]
    for key in ("artifacts", "item_artifacts"):
        if key in surface:
            out[key] = carried.once(surface[key], key)
    if inputs is not None and inputs.get("previous") is not None:
        previous = dict(inputs["previous"])
        previous["outputs"] = carried.once(previous["outputs"], "inputs.previous.outputs")
        inputs["previous"] = previous
    if "outputs" in surface:
        out["outputs"] = dict(
            surface["outputs"],
            artifacts=carried.once(surface["outputs"]["artifacts"], "outputs.artifacts"),
        )
    if "records" in surface:
        out["records"] = carried.once(surface["records"], "records")
    if "detail" in surface:
        out["detail"] = [carried.detail(row) for row in surface["detail"]]
    return out
