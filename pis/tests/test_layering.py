"""Architecture guard: the three-layer import DAG, enforced with AST parsing.

    Layer 1 — Interface:            main.py, schemas.py          (routes/validation only)
    Layer 2 — Intelligence:         ingestion/, intelligence/, webhooks/
    Layer 3 — Persistence & Infra:  store/, config.py            (all SQL lives here)

Allowed edges point strictly downwards: 1 -> 2, 1 -> 3, 2 -> 3 (same-layer and
downward edges are fine). Upward imports and import cycles fail the build, as
does any SQL statement outside ``store/``.
"""

import ast
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]

LAYER_1 = {"main", "schemas"}
LAYER_2 = {"ingestion", "intelligence", "webhooks"}
LAYER_3 = {"store", "config", "logging_config"}
APP_MODULES = LAYER_1 | LAYER_2 | LAYER_3
LAYER_OF = {**dict.fromkeys(LAYER_1, 1), **dict.fromkeys(LAYER_2, 2),
            **dict.fromkeys(LAYER_3, 3)}

# A SQL statement: SELECT ... FROM / INSERT INTO / UPDATE ... SET / DELETE FROM.
SQL_PATTERN = re.compile(
    r"\b(SELECT\s+.+\s+FROM|INSERT\s+INTO|UPDATE\s+\w+\s+SET|DELETE\s+FROM"
    r"|CREATE\s+(?:OR\s+REPLACE\s+)?(?:TABLE|INDEX)|ALTER\s+TABLE)\b",
    re.IGNORECASE | re.DOTALL,
)


def _service_files() -> list[Path]:
    files = [p for p in ROOT.glob("*.py")]
    for package in sorted(LAYER_2 | LAYER_3):
        files.extend((ROOT / package).rglob("*.py"))
    return sorted(p for p in files if "__pycache__" not in p.parts)


def _module_name(path: Path) -> str:
    parts = list(path.relative_to(ROOT).parts)
    if parts[-1] == "__init__.py":
        parts = parts[:-1]
    else:
        parts[-1] = parts[-1][:-3]
    return ".".join(parts)


def _layer(module: str) -> int:
    top = module.split(".")[0]
    assert top in APP_MODULES, f"unknown app module {module!r}"
    return LAYER_OF[top]


def _app_imports(path: Path) -> set[str]:
    """Top-level app modules imported by ``path`` (AST, not text grep)."""
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    found: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            names = [alias.name for alias in node.names]
        elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
            names = [node.module]
        else:
            continue
        for name in names:
            top = name.split(".")[0]
            if top in APP_MODULES:
                found.add(top)
    return found


def _string_literals(path: Path) -> list[str]:
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    return [node.value for node in ast.walk(tree)
            if isinstance(node, ast.Constant) and isinstance(node.value, str)]


def _all_modules() -> set[str]:
    return {_module_name(p) for p in _service_files()}


def _containing_package(path: Path) -> str:
    module = _module_name(path)
    return module if path.name == "__init__.py" else module.rsplit(".", 1)[0]


def _resolve_imports(path: Path, modules: set[str]) -> set[str]:
    """Exact app modules imported by ``path``.

    Resolves ``from store import events`` to ``store.events`` (not the whole
    ``store`` package) and ``from .service import ingest_events`` relative to
    the importing file's package, so cycle detection sees real edges.
    """
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    pkg = _containing_package(path)
    pkg_parts = pkg.split(".") if pkg else []
    targets: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name.split(".")[0] in APP_MODULES and alias.name in modules:
                    targets.add(alias.name)
        elif isinstance(node, ast.ImportFrom):
            if node.level == 0:
                base = node.module or ""
            else:
                keep = len(pkg_parts) - (node.level - 1)
                base = ".".join(pkg_parts[:max(keep, 0)])
            if base.split(".")[0] not in APP_MODULES:
                continue
            for alias in node.names:
                candidate = f"{base}.{alias.name}" if alias.name != "*" else base
                targets.add(candidate if candidate in modules else base)
    return {t for t in targets if t in modules}


def test_layer_assignment_is_complete():
    """Every service module belongs to exactly one layer, and the consolidated
    structure exists (snapshots/summaries live under intelligence/)."""
    modules = {_module_name(p) for p in _service_files()}
    assert "intelligence.snapshots.service" in modules
    assert "intelligence.summaries.service" in modules
    assert "intelligence.variance" in modules
    assert not any(m.split(".")[0] in {"analytics", "snapshots", "summaries", "routes"}
                   for m in modules), "old pre-refactor modules still present"
    for module in modules:
        _layer(module)  # raises on an unassigned module


def test_imports_point_downwards_only():
    violations = []
    for path in _service_files():
        module = _module_name(path)
        source_layer = _layer(module)
        for imported in sorted(_app_imports(path)):
            if _layer(imported) < source_layer:
                violations.append(f"{module} (L{source_layer}) -> {imported} (L{_layer(imported)})")
    assert not violations, "upward imports violate the layer DAG:\n" + "\n".join(violations)


def test_import_graph_is_acyclic():
    modules = _all_modules()
    graph: dict[str, set[str]] = {m: set() for m in modules}
    for path in _service_files():
        module = _module_name(path)
        for target in _resolve_imports(path, modules):
            if target != module:
                graph[module].add(target)

    WHITE, GREY, BLACK = 0, 1, 2
    color = dict.fromkeys(graph, WHITE)
    cycles: list[str] = []

    def visit(node: str, stack: list[str]) -> None:
        color[node] = GREY
        for neighbor in sorted(graph[node]):
            if color[neighbor] == GREY:
                cycles.append(" -> ".join(stack[stack.index(neighbor):] + [neighbor]))
            elif color[neighbor] == WHITE:
                visit(neighbor, stack + [neighbor])
        color[node] = BLACK

    for node in sorted(graph):
        if color[node] == WHITE:
            visit(node, [node])
    assert not cycles, "import cycle(s):\n" + "\n".join(cycles)


def test_no_sql_outside_store():
    offenders = []
    for path in _service_files():
        module = _module_name(path)
        if module.split(".")[0] == "store":
            continue
        for literal in _string_literals(path):
            if SQL_PATTERN.search(literal):
                offenders.append(f"{module}: {literal[:80]!r}")
    assert not offenders, "SQL outside store/ (move it into a store repository):\n" + "\n".join(offenders)
