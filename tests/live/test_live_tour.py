# Opt-in live test: the guided tour sample end to end, against Docker Hub
# and a real proot. Skipped unless RUN_LIVE_TESTS=1, and additionally
# skipped when proot is not installed.
#
#   RUN_LIVE_TESTS=1 python -m pytest tests/live/test_live_tour.py -q
#
# The offline suite runs the tour too (tests/integration/
# test_samples_e2e.py), with a local archive and a stand-in proot. Only
# here do its commands really run, so only here can the output of the
# guest be checked.

import importlib.util
import os
import shutil
import tempfile
from pathlib import Path

import pytest

pytestmark = pytest.mark.live

SAMPLE = Path(__file__).resolve().parents[2] / "samples" / "tour.py"


def _have_proot():
    return bool(os.environ.get("PD_PROOT_BIN")) or shutil.which("proot")


@pytest.mark.skipif(not _have_proot(), reason="proot not installed")
def test_live_tour(capfd):
    spec = importlib.util.spec_from_file_location("live_tour", SAMPLE)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)

    status = module.main(["--yes"])

    out = capfd.readouterr().out
    assert status == 0, out
    assert "(skipped here)" not in out
    # Guest commands really ran: input went through tr, run() replaced
    # the image's Cmd, the background loop wrote its log.
    assert "HELLO FROM THE HOST" in out
    assert "Cmd replaced" in out
    log_lines = int(out.split("Log lines so far: ", 1)[1].split()[0])
    assert log_lines >= 1
    assert "Reset tour to its image." in out
    assert "That was the tour." in out
    assert sorted(Path(tempfile.gettempdir()).glob("pd-tour-*")) == []
