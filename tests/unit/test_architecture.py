import ast
import pathlib
import re
import unittest

from lightcycle.ports import __all__ as PORT_NAMES

REPO_ROOT = pathlib.Path(__file__).resolve().parents[2]
DOMAIN = REPO_ROOT / "lightcycle" / "domain"
LIGHTCYCLE = REPO_ROOT / "lightcycle"
APPLICATION = LIGHTCYCLE / "application"
PORTS = LIGHTCYCLE / "ports"
ADAPTERS = LIGHTCYCLE / "adapters"
ADAPTERS_TUI = ADAPTERS / "tui"
CLI = LIGHTCYCLE / "cli.py"

BD_MARKERS = ('"Issue"', "issue_type", "close_reason", "dependency_count")
ALLOW = set()

BANNED_ADAPTER_IMPORTS = ("subprocess", "urllib", "sqlite3")
BANNED_ADAPTER_IMPORT_ALLOW = set()

DOMAIN_BANNED_IMPORTS = (
    "lightcycle.application", "lightcycle.adapters", "lightcycle.ports",
    "lightcycle.cli", "lightcycle.container",
)
APPLICATION_BANNED_IMPORTS = ("lightcycle.adapters", "lightcycle.container")
PORTS_BANNED_IMPORTS = ("lightcycle.application", "lightcycle.adapters")
DRIVEN_ADAPTER_BANNED_IMPORTS = ("lightcycle.application", "lightcycle.container")

DOMAIN_BANNED_FORMATTER_FUNCTIONS = (
    "format_usd", "format_tokens", "format_rate", "format_elapsed",
    "format_wall_and_active", "landing_tab", "display_stage", "display_role",
)

DRIVEN_ADAPTER_IMPORT_EXEMPT = {}


def _imported_modules(tree):
    modules = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            modules += [alias.name for alias in node.names]
        elif isinstance(node, ast.ImportFrom):
            if node.module:
                modules.append(node.module)
    return modules


def find_banned_imports(tree, banned_prefixes):
    offenders = []
    for module in _imported_modules(tree):
        for prefix in banned_prefixes:
            if module == prefix or module.startswith(prefix + "."):
                offenders.append(module)
                break
    return offenders


class TestDomainSpeaksNoBead(unittest.TestCase):
    def test_no_bd_wire_format_in_domain(self):
        offenders = []
        for path in sorted(DOMAIN.rglob("*.py")):
            if path.name in ALLOW:
                continue
            text = path.read_text()
            for marker in BD_MARKERS:
                if marker in text:
                    offenders.append("%s: %s" % (path.relative_to(DOMAIN), marker))
        self.assertEqual(offenders, [], "bd wire-format leaked into the domain: %s" % offenders)


class TestOnlyAdaptersUseSubprocessUrllibSqlite3(unittest.TestCase):
    def test_no_subprocess_urllib_sqlite3_imports(self):
        offenders = []
        paths = [
            path for path in sorted(LIGHTCYCLE.rglob("*.py"))
            if ADAPTERS not in path.parents
        ]
        for path in paths:
            if path in BANNED_ADAPTER_IMPORT_ALLOW:
                continue
            tree = ast.parse(path.read_text(), filename=str(path))
            for node in ast.walk(tree):
                if isinstance(node, ast.Import):
                    names = [alias.name.split(".")[0] for alias in node.names]
                elif isinstance(node, ast.ImportFrom):
                    names = [node.module.split(".")[0]] if node.module else []
                else:
                    continue
                for name in names:
                    if name in BANNED_ADAPTER_IMPORTS:
                        offenders.append("%s: %s" % (path.relative_to(REPO_ROOT), name))
        self.assertEqual(
            offenders, [], "adapter exception types crossing the port boundary: %s" % offenders
        )


class TestFindBannedImports(unittest.TestCase):
    def test_flags_a_banned_application_import(self):
        tree = ast.parse("from lightcycle.application.something import Thing\n")
        offenders = find_banned_imports(tree, DRIVEN_ADAPTER_BANNED_IMPORTS)
        self.assertEqual(offenders, ["lightcycle.application.something"])

    def test_does_not_flag_an_unrelated_import(self):
        tree = ast.parse("from lightcycle.domain.something import Thing\n")
        offenders = find_banned_imports(tree, DRIVEN_ADAPTER_BANNED_IMPORTS)
        self.assertEqual(offenders, [])


class TestDomainImportsNothingAboveIt(unittest.TestCase):
    def test_no_application_adapters_ports_cli_or_container_imports(self):
        offenders = []
        for path in sorted(DOMAIN.rglob("*.py")):
            tree = ast.parse(path.read_text(), filename=str(path))
            for module in find_banned_imports(tree, DOMAIN_BANNED_IMPORTS):
                offenders.append("%s: %s" % (path.relative_to(REPO_ROOT), module))
        self.assertEqual(offenders, [], "domain imports above its own layer: %s" % offenders)


class TestDomainFormatsNothingAndComposesNoLcSyntax(unittest.TestCase):
    def test_no_currency_elapsed_or_tui_label_formatter_defined_in_domain(self):
        offenders = []
        for path in sorted(DOMAIN.rglob("*.py")):
            tree = ast.parse(path.read_text(), filename=str(path))
            for node in ast.walk(tree):
                if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    if node.name in DOMAIN_BANNED_FORMATTER_FUNCTIONS:
                        offenders.append("%s: %s" % (path.relative_to(REPO_ROOT), node.name))
        self.assertEqual(
            offenders, [], "currency/elapsed/TUI-label formatter defined in domain: %s" % offenders
        )

    def test_no_lc_command_string_composed_in_domain(self):
        offenders = []
        for path in sorted(DOMAIN.rglob("*.py")):
            tree = ast.parse(path.read_text(), filename=str(path))
            for node in ast.walk(tree):
                if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Mod):
                    left = node.left
                    if (
                        isinstance(left, ast.Constant)
                        and isinstance(left.value, str)
                        and left.value.startswith("lc ")
                    ):
                        offenders.append("%s: %r" % (path.relative_to(REPO_ROOT), left.value))
                elif isinstance(node, ast.JoinedStr) and node.values:
                    first = node.values[0]
                    if (
                        isinstance(first, ast.Constant)
                        and isinstance(first.value, str)
                        and first.value.startswith("lc ")
                    ):
                        offenders.append("%s: f-string %r" % (path.relative_to(REPO_ROOT), first.value))
        self.assertEqual(offenders, [], "lc-prefixed command string composed in domain: %s" % offenders)


class TestApplicationImportsNoAdaptersOrContainer(unittest.TestCase):
    def test_no_adapters_or_container_imports(self):
        offenders = []
        for path in sorted(APPLICATION.rglob("*.py")):
            tree = ast.parse(path.read_text(), filename=str(path))
            for module in find_banned_imports(tree, APPLICATION_BANNED_IMPORTS):
                offenders.append("%s: %s" % (path.relative_to(REPO_ROOT), module))
        self.assertEqual(
            offenders, [], "application imports adapters or the container: %s" % offenders
        )


class TestPortsImportNoApplicationOrAdapters(unittest.TestCase):
    def test_no_application_or_adapters_imports(self):
        offenders = []
        for path in sorted(PORTS.rglob("*.py")):
            tree = ast.parse(path.read_text(), filename=str(path))
            for module in find_banned_imports(tree, PORTS_BANNED_IMPORTS):
                offenders.append("%s: %s" % (path.relative_to(REPO_ROOT), module))
        self.assertEqual(offenders, [], "ports import application or adapters: %s" % offenders)


class TestDrivenAdaptersImportNoApplication(unittest.TestCase):
    def test_no_application_imports(self):
        offenders = []
        for path in sorted(ADAPTERS.rglob("*.py")):
            if ADAPTERS_TUI in path.parents:
                continue
            if path in DRIVEN_ADAPTER_IMPORT_EXEMPT:
                continue
            tree = ast.parse(path.read_text(), filename=str(path))
            for module in find_banned_imports(tree, DRIVEN_ADAPTER_BANNED_IMPORTS):
                offenders.append("%s: %s" % (path.relative_to(REPO_ROOT), module))
        self.assertEqual(
            offenders, [], "a driven adapter imports the application layer: %s" % offenders
        )


class TestStoreFilenameHasOneDefinition(unittest.TestCase):
    def test_store_db_literal_appears_once(self):
        sites = []
        for path in sorted(LIGHTCYCLE.rglob("*.py")):
            for lineno, line in enumerate(path.read_text().splitlines(), start=1):
                if '"store.db"' in line:
                    sites.append("%s:%d" % (path.relative_to(LIGHTCYCLE), lineno))
        self.assertEqual(len(sites), 1, "store.db respelled outside its constant: %s" % sites)
        self.assertEqual(sites[0].split(":")[0], "adapters/fsio.py")


class TestRetroLabelsHaveOneDefinition(unittest.TestCase):
    def _sites(self, label):
        pattern = re.compile("[\"']%s[\"']" % re.escape(label))
        sites = []
        for path in sorted(LIGHTCYCLE.rglob("*.py")):
            for lineno, line in enumerate(path.read_text().splitlines(), start=1):
                if pattern.search(line):
                    sites.append("%s:%d" % (path.relative_to(LIGHTCYCLE), lineno))
        return sites

    def test_each_retro_label_literal_appears_once_in_domain(self):
        for label in ("retro-origin", "retroed"):
            sites = self._sites(label)
            self.assertEqual(len(sites), 1, "%s respelled: %s" % (label, sites))
            self.assertEqual(sites[0].split(":")[0], "domain/feedback/retro.py")

    def test_held_comment_label_literal_appears_once_in_domain(self):
        sites = self._sites("held-comment-origin")
        self.assertEqual(len(sites), 1, "held-comment-origin respelled: %s" % sites)
        self.assertEqual(sites[0].split(":")[0], "domain/feedback/trust.py")


class TestNoSpecLiteralInEngineCore(unittest.TestCase):
    def test_no_spec_artifact_type_literal_in_domain_or_application(self):
        offenders = []
        for root in (DOMAIN, APPLICATION):
            for path in sorted(root.rglob("*.py")):
                for lineno, line in enumerate(path.read_text().splitlines(), start=1):
                    if '"spec"' in line and path != DOMAIN / "work" / "detail.py":
                        offenders.append("%s:%d" % (path.relative_to(REPO_ROOT), lineno))
        self.assertEqual(offenders, [], "literal \"spec\" found in engine core: %s" % offenders)


def _is_raw_fs_call(func):
    if not isinstance(func, ast.Attribute):
        return False
    owner = func.value
    if isinstance(owner, ast.Name) and owner.id in ("tempfile", "shutil"):
        return True
    return (
        func.attr == "exists" and isinstance(owner, ast.Attribute) and owner.attr == "path"
        and isinstance(owner.value, ast.Name) and owner.value.id == "os"
    )


class TestCliDoesNoRawFileIoOrProcessReplace(unittest.TestCase):
    def test_no_open_os_read_or_execvp_in_cli(self):
        offenders = []
        for path in [CLI] + sorted((LIGHTCYCLE / "commands").glob("*.py")):
            tree = ast.parse(path.read_text(), filename=str(path))
            name = path.name
            for node in ast.walk(tree):
                if not isinstance(node, ast.Call):
                    continue
                if isinstance(node.func, ast.Name) and node.func.id == "open":
                    offenders.append("%s:%d: open(...)" % (name, node.lineno))
                elif (
                    isinstance(node.func, ast.Attribute) and node.func.attr in ("read", "execvp")
                    and isinstance(node.func.value, ast.Name) and node.func.value.id == "os"
                ):
                    offenders.append("%s:%d: os.%s(...)" % (name, node.lineno, node.func.attr))
                elif _is_raw_fs_call(node.func):
                    offenders.append("%s:%d: raw filesystem call" % (name, node.lineno))
        self.assertEqual(offenders, [])


class TestHookLiteralsHaveOneDefinition(unittest.TestCase):
    def test_hook_literals_appear_only_in_hooks_module(self):
        tokens = (
            '"pr_merge"', '"pr_close"', '"pr_feedback"', '"pr_conflict"',
            '"pr_head_moved"', '"pr_conflict_cap"', '"pr_conflict_escalate"', '"pr_conflict_total_cap"',
            '"ci_failed_cap"',
            '"ci_success"', '"ci_failure"', '"review_rounds_cap"',
            '"mention_token"',
        )
        offenders = []
        for path in sorted(LIGHTCYCLE.rglob("*.py")):
            for lineno, line in enumerate(path.read_text().splitlines(), start=1):
                for token in tokens:
                    if token in line:
                        offenders.append("%s:%d: %s" % (path.relative_to(LIGHTCYCLE), lineno, token))
        allowed = "domain/flow/hooks.py"
        offenders = [o for o in offenders if not o.startswith(allowed + ":")]
        self.assertEqual(offenders, [], "hook literal respelled outside %s: %s" % (allowed, offenders))


_WORKFLOW_KEY_READERS = {
    "application/workflows/list.py": ("summary",),
    "commands/workflow.py": ("summary", "when-to-use"),
    "application/pool/schedule_resolution.py": ("schedule",),
    "application/workflows/check_dir.py": ("schedule",),
    "application/workflows/script_tooling.py": ("schedule",),
    "domain/workflows/lifecycle.py": ("lifecycle", "config", "config-example"),
}


def _key_literal_reads(tree, keys):
    hits = []
    for node in ast.walk(tree):
        candidates = []
        if (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
                and node.func.attr == "get" and node.args):
            candidates.append(node.args[0])
        elif isinstance(node, ast.Subscript):
            candidates.append(node.slice)
        elif isinstance(node, ast.Compare) and any(isinstance(op, (ast.In, ast.NotIn)) for op in node.ops):
            candidates.append(node.left)
        for c in candidates:
            if isinstance(c, ast.Constant) and c.value in keys:
                hits.append((c.lineno, c.value))
    return hits


class TestWorkflowKeyLiteralsHaveOneDefinition(unittest.TestCase):
    def test_readers_name_their_key_from_the_list(self):
        offenders = []
        for relative, keys in _WORKFLOW_KEY_READERS.items():
            path = LIGHTCYCLE / relative
            self.assertTrue(path.exists(), relative)
            for lineno, key in _key_literal_reads(ast.parse(path.read_text()), keys):
                offenders.append("%s:%d: %s" % (relative, lineno, key))
        self.assertEqual(offenders, [], "workflow key literal respelled in a reader: %s" % offenders)


class TestSingleHomeWorkerRefusalMessage(unittest.TestCase):
    def test_worker_refusal_literal_appears_only_in_render(self):
        token = "workers may not run"
        offenders = []
        for path in sorted(LIGHTCYCLE.rglob("*.py")):
            for lineno, line in enumerate(path.read_text().splitlines(), start=1):
                if token in line:
                    offenders.append("%s:%d" % (path.relative_to(LIGHTCYCLE), lineno))
        allowed = "render.py"
        offenders = [o for o in offenders if not o.startswith(allowed + ":")]
        self.assertEqual(
            offenders, [], "worker-refusal literal respelled outside %s: %s" % (allowed, offenders)
        )


def _has_abstractmethod_decorator(node):
    for dec in node.decorator_list:
        if isinstance(dec, ast.Name) and dec.id == "abstractmethod":
            return True
        if isinstance(dec, ast.Attribute) and dec.attr == "abstractmethod":
            return True
    return False


def find_non_abstract_methods(cls):
    offenders = []
    for node in cls.body:
        if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        if node.name.startswith("__"):
            continue
        if not _has_abstractmethod_decorator(node):
            offenders.append(node.name)
    return offenders


class TestFindNonAbstractMethods(unittest.TestCase):
    def test_flags_a_method_without_the_decorator(self):
        tree = ast.parse(
            "class SomePort:\n"
            "    @abstractmethod\n"
            "    def declared(self):\n"
            "        ...\n"
            "    def bare(self):\n"
            "        ...\n"
        )
        offenders = find_non_abstract_methods(tree.body[0])
        self.assertEqual(offenders, ["bare"])

    def test_does_not_flag_a_fully_abstract_class(self):
        tree = ast.parse(
            "class SomePort:\n"
            "    @abstractmethod\n"
            "    def declared(self):\n"
            "        ...\n"
        )
        offenders = find_non_abstract_methods(tree.body[0])
        self.assertEqual(offenders, [])


class TestPortMethodsAreAbstract(unittest.TestCase):
    def test_every_port_method_is_abstractmethod(self):
        offenders = []
        for port_name in PORT_NAMES:
            found = False
            for path in sorted(PORTS.glob("*.py")):
                tree = ast.parse(path.read_text(), filename=str(path))
                for node in tree.body:
                    if isinstance(node, ast.ClassDef) and node.name == port_name:
                        found = True
                        for method in find_non_abstract_methods(node):
                            offenders.append("%s.%s" % (port_name, method))
            self.assertTrue(found, "port %s not found under %s" % (port_name, PORTS))
        self.assertEqual(offenders, [], "port method(s) missing @abstractmethod: %s" % offenders)


if __name__ == "__main__":
    unittest.main()
