"""Every public ProotDistro method is shown by a sample, as the README says.

samples/README.md has an "API coverage" table: each public method and
property of ProotDistro, and the samples that use it. These tests read
which methods each sample really uses and fail when one has no sample,
or when the table says something else -- so a new API method cannot ship
without a sample, and the table cannot go stale.

A use is an attribute of an expression that holds a ProotDistro: one
assigned a value that constructs one (``pd = ProotDistro()``,
``self.api = api or ProotDistro(...)``), or a parameter or attribute
annotated with the class. Other attributes of the same names --
``timer.start()``, ``screen.move()`` -- are not uses.
"""

import ast
import re
from pathlib import Path

from proot_distro.api import ProotDistro


ROOT = Path(__file__).resolve().parents[2]
SAMPLES = sorted((ROOT / "samples").glob("*.py"))
README = ROOT / "samples" / "README.md"
PUBLIC = sorted(name for name in vars(ProotDistro) if not name.startswith("_"))


def _builds_facade(node):
    return any(
        isinstance(inner, ast.Call) and isinstance(inner.func, ast.Name)
        and inner.func.id == "ProotDistro"
        for inner in ast.walk(node)
    )


def _names_facade(annotation):
    return annotation is not None and "ProotDistro" in ast.unparse(annotation)


def _receivers(tree):
    """The expressions, as source text, that hold a ProotDistro."""
    found = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Assign) and _builds_facade(node.value):
            found.update(ast.unparse(target) for target in node.targets)
        elif isinstance(node, ast.AnnAssign) and (
                _names_facade(node.annotation)
                or (node.value is not None and _builds_facade(node.value))):
            found.add(ast.unparse(node.target))
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            arguments = node.args
            for argument in (arguments.posonlyargs + arguments.args
                             + arguments.kwonlyargs):
                if _names_facade(argument.annotation):
                    found.add(argument.arg)
    return found


def used_methods():
    """{public method: {sample file name}} from the samples' code."""
    uses = {name: set() for name in PUBLIC}
    for path in SAMPLES:
        tree = ast.parse(path.read_text())
        receivers = _receivers(tree)
        for node in ast.walk(tree):
            if (isinstance(node, ast.Attribute) and node.attr in uses
                    and ast.unparse(node.value) in receivers):
                uses[node.attr].add(path.name)
    return uses


def readme_table():
    """{method: {sample file name}} from the README's coverage table."""
    text = README.read_text()
    section = text.split("\n## API coverage\n", 1)
    assert len(section) == 2, "samples/README.md has no API coverage section"
    table = {}
    for line in section[1].split("\n## ", 1)[0].splitlines():
        cells = [cell.strip() for cell in line.strip().strip("|").split("|")]
        if len(cells) != 2 or not cells[0].startswith("`"):
            continue
        method = cells[0].strip("`")
        assert method not in table, f"{method} is listed twice"
        table[method] = set(re.findall(r"`([^`]+)`", cells[1]))
    return table


def test_the_analysis_finds_uses_and_ignores_lookalikes():
    uses = used_methods()
    # build_image.py starts a threading.Timer; it never starts a session.
    assert "build_image.py" not in uses["start"]
    assert "build_image.py" in uses["build"]
    # The TUI moves the curses cursor and has a run() of its own.
    assert "container_manager_tui.py" not in uses["move"]
    assert "container_manager_tui.py" not in uses["run"]
    assert "container_manager_tui.py" in uses["install"]


def test_every_public_method_is_shown_by_a_sample():
    missing = sorted(name for name, users in used_methods().items()
                     if not users)
    assert not missing, f"no sample uses: {', '.join(missing)}"


def test_the_readme_coverage_table_matches_the_samples():
    actual = used_methods()
    table = readme_table()
    assert sorted(table) == PUBLIC
    for method in PUBLIC:
        assert table[method] == actual[method], (
            f"README row for {method}: says {sorted(table[method])}, "
            f"the samples use it in {sorted(actual[method])}"
        )


def test_the_readme_describes_every_sample():
    text = README.read_text()
    for path in SAMPLES:
        assert f"`{path.name}`" in text, f"{path.name} is not in the README"
