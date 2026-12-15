NO_REF_ENTRY = "guidance"


class GuidanceSnapshot:
    def __init__(self, ref, files, contents, load_files, no_ref_reason=None):
        self._ref = ref
        self._files = list(files)
        self._contents = dict(contents)
        self._load_files = load_files
        self._no_ref_reason = no_ref_reason

    @property
    def ref(self):
        return self._ref

    @property
    def files(self):
        return list(self._files)

    def read(self, path):
        return self._contents.get(path)

    def load(self):
        if self._ref is None:
            return [], [(NO_REF_ENTRY, self._no_ref_reason)]
        return self._load_files(self._files, self.read)

    def concept_pages(self):
        return {
            name[: -len(".md")]
            for name in (f.rsplit("/", 1)[-1] for f in self._files)
            if name.endswith(".md") and name != "index.md"
        }
