"""A sample copied out of the checkout must not import from the folder above.

Every sample used to put the folder above its own first on sys.path, so
that running it from a source checkout imported that checkout. Copied into
another project, as samples/README.md suggests, the same line put the
project's root ahead of the standard library: a sample in proj/tools/ ran
proj/json.py the moment the API imported json. The samples now add the
folder only when it holds the package.
"""

import importlib.util
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest


CHECKOUT = Path(__file__).resolve().parents[2]
SAMPLES = sorted((CHECKOUT / "samples").glob("*.py"))

# Stands in for the standard library's json if its folder is searched first.
PLANTED = (
    "import os\n"
    "open(os.environ['PLANTED_MARKER'], 'w').close()\n"
    "raise SystemExit('the planted json.py ran')\n"
)


def _copy_into_project(tmp_path, sample):
    """Copy *sample* to proj/tools/ with a planted proj/json.py."""
    project = tmp_path / "proj"
    (project / "tools").mkdir(parents=True)
    (project / "json.py").write_text(PLANTED)
    copy = project / "tools" / sample.name
    shutil.copy(sample, copy)
    return project, copy


def _run(script, tmp_path, *path_entries):
    """Run *script* with *path_entries* standing in for an installed package.

    Arguments that make each sample stop right after its imports: --help,
    or none for the two that take none (the TUI then refuses a stdin that
    is not a terminal).
    """
    argv = (
        [] if script.name in ("list_containers.py", "container_manager_tui.py")
        else ["--help"]
    )
    env = dict(
        os.environ,
        PYTHONPATH=os.pathsep.join(str(entry) for entry in path_entries),
        PLANTED_MARKER=str(tmp_path / "planted-ran"),
    )
    return subprocess.run(
        [sys.executable, "-s", str(script), *argv],
        cwd=str(tmp_path), env=env, stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=120,
    )


@pytest.mark.parametrize("sample", SAMPLES, ids=lambda path: path.stem)
def test_copied_sample_does_not_import_from_the_folder_above(
        tmp_path, sample):
    _project, copy = _copy_into_project(tmp_path, sample)

    result = _run(copy, tmp_path, CHECKOUT)

    assert not (tmp_path / "planted-ran").exists(), result.stderr.decode()
    assert result.returncode in (0, 2), result.stderr.decode()
    assert b"Traceback" not in result.stderr


def test_the_planted_module_runs_when_its_folder_is_searched_first(tmp_path):
    # The control: the planted json.py does stand in for the standard one
    # whenever its folder comes first, so the test above can fail.
    project, copy = _copy_into_project(tmp_path, CHECKOUT / "samples" /
                                       "list_containers.py")

    _run(copy, tmp_path, project, CHECKOUT)

    assert (tmp_path / "planted-ran").exists()


def _load(path, name):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_a_copied_sample_leaves_the_import_path_alone(tmp_path, monkeypatch):
    _project, copy = _copy_into_project(
        tmp_path, CHECKOUT / "samples" / "list_containers.py"
    )
    monkeypatch.setattr(sys, "path", list(sys.path))
    before = list(sys.path)

    _load(copy, "copied_list_containers")

    assert sys.path == before


def test_a_sample_in_the_checkout_imports_that_checkout(monkeypatch):
    monkeypatch.setattr(sys, "path", list(sys.path))

    _load(CHECKOUT / "samples" / "list_containers.py",
          "checkout_list_containers")

    assert sys.path[0] == os.path.realpath(CHECKOUT)
