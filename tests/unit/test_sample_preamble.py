"""Every sample opens with the same preamble and cleans text the same way.

Each sample is one self-contained file, so that it can be copied into
another project alone. The price is that the code they share -- the
import-path rule, the API version check and _clean(), the filter for
third-party text -- exists once per sample. These tests keep the copies
identical, so a fix made in one sample cannot silently miss the others.
"""

import ast
import difflib
import importlib.util
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

import proot_distro.api


SAMPLES = sorted((Path(__file__).parents[2] / "samples").glob("*.py"))
START = "# --- Sample preamble: the same in every sample, a test keeps it so. ---"
END = "# --- End of the sample preamble. ---"
# The curses manager has its own filter, _printable(): curses needs
# whitespace turned into spaces rather than question marks.
WITHOUT_CLEAN = {"container_manager_tui"}


def _preamble(path):
    lines = path.read_text().splitlines()
    assert lines.count(START) == 1, f"{path.name}: preamble start marker"
    assert lines.count(END) == 1, f"{path.name}: preamble end marker"
    begin, end = lines.index(START), lines.index(END)
    assert begin < end, path.name
    return "\n".join(lines[begin:end + 1])


def _clean_function(path):
    """The AST of _clean() without its docstring, which each sample words
    for the text it prints."""
    tree = ast.parse(path.read_text())
    for node in tree.body:
        if isinstance(node, ast.FunctionDef) and node.name == "_clean":
            body = node.body
            if (body and isinstance(body[0], ast.Expr)
                    and isinstance(body[0].value, ast.Constant)
                    and isinstance(body[0].value.value, str)):
                body = body[1:]
            node.body = body
            return ast.dump(node)
    return None


def test_the_samples_are_found():
    assert len(SAMPLES) >= 8


def test_every_sample_has_the_same_preamble():
    reference = _preamble(SAMPLES[0])
    for path in SAMPLES[1:]:
        preamble = _preamble(path)
        assert preamble == reference, "\n".join(difflib.unified_diff(
            reference.splitlines(), preamble.splitlines(),
            SAMPLES[0].name, path.name, lineterm="",
        ))


def test_every_sample_cleans_text_the_same_way():
    functions = {path.stem: _clean_function(path) for path in SAMPLES}
    for name in WITHOUT_CLEAN:
        assert functions.pop(name) is None, name
    assert None not in functions.values(), sorted(
        name for name, function in functions.items() if function is None
    )
    assert len(set(functions.values())) == 1, sorted(functions)


def _load(path):
    spec = importlib.util.spec_from_file_location(
        f"preamble_{path.stem}", path,
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.mark.parametrize("path", SAMPLES, ids=lambda path: path.stem)
def test_samples_refuse_another_major_api_version(monkeypatch, path):
    monkeypatch.setattr(proot_distro.api, "API_VERSION", "2.0")

    with pytest.raises(SystemExit) as exc:
        _load(path)

    assert "API 1.x" in str(exc.value.code)
    assert "API 2.0" in str(exc.value.code)


def test_samples_accept_a_later_minor_api_version(monkeypatch):
    monkeypatch.setattr(proot_distro.api, "API_VERSION", "1.7")

    for path in SAMPLES:
        _load(path)


@pytest.mark.parametrize("path", SAMPLES, ids=lambda path: path.stem)
def test_samples_say_what_is_missing_without_the_package(tmp_path, path):
    # Copied away from the checkout, with no site-packages at all (-S),
    # the package cannot be imported from anywhere.
    copy = tmp_path / path.name
    shutil.copy(path, copy)

    result = subprocess.run(
        [sys.executable, "-I", "-S", str(copy)],
        cwd=str(tmp_path), stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=60,
    )

    assert result.returncode == 1
    assert b"needs a proot-distro package" in result.stderr
    assert b"Traceback" not in result.stderr
