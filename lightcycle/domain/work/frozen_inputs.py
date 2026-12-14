class FrozenInputs:
    def __init__(self, body):
        self._body = body

    def without(self, name, label, sources):
        identity = (name, label)
        body = dict(self._body)
        items = (self._item_without(e, identity, sources) for e in body.get("item") or ())
        body["item"] = [e for e in items if e is not None]
        previous = body.get("previous")
        if previous:
            body["previous"] = dict(previous, outputs=[
                e for e in previous.get("outputs") or ()
                if not self._struck(e, identity, sources)
            ])
        return body

    def _struck(self, entry, identity, sources):
        return (entry["name"], entry["label"]) == identity and entry["step"] in sources

    def _item_without(self, entry, identity, sources):
        if (entry["name"], entry["label"]) != identity:
            return entry
        versions = [entry] + list(entry.get("history") or ())
        survivors = [v for v in versions if not self._struck(v, identity, sources)]
        if not survivors:
            return None
        older = [{k: v for k, v in s.items() if k != "history"} for s in survivors[1:]]
        return dict(survivors[0], history=older)
