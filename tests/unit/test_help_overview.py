# Tests for the top-level help page (proot_distro.commands.help) — the
# DONATE section: where it sits, and that its link and Bitcoin address
# come out whole at every width the renderer supports.

import re
from pathlib import Path

import pytest

from proot_distro.commands import help as help_mod


ROOT = Path(__file__).resolve().parents[2]

# Written out here rather than read from the module, so that a changed
# or mistyped link or address fails the suite instead of passing it.
PATREON = "https://patreon.com/SylirreOSS"
BITCOIN = "bc1qxuwtc0sfjt43n3sufck6s0gaeand8eaeguajxs"

_ANSI = re.compile(r"\x1b\[[0-9;]*m")


def _render(monkeypatch, capsys, width):
    monkeypatch.setattr(help_mod, "term_width", lambda: width)
    help_mod.command_help()
    return [_ANSI.sub("", line).rstrip()
            for line in capsys.readouterr().err.splitlines()]


# 32 and 92 are the renderer's clamp bounds; 59/60 straddle the point
# where two-column blocks become stacked ones.
@pytest.mark.parametrize("width", [32, 59, 60, 92])
def test_donate_section_follows_troubleshooting(monkeypatch, capsys, width):
    lines = _render(monkeypatch, capsys, width)
    headings = [line for line in lines if line and line == line.upper()
                and not line.startswith(" ") and line[0].isalpha()]
    assert headings[-2:] == ["TROUBLESHOOTING", "DONATE"]

    donate = lines[lines.index("DONATE"):]
    # Each is one whitespace-separated token on some line of the
    # section: never split across lines, nothing glued to it.
    tokens = {tok for line in donate for tok in line.split()}
    assert PATREON in tokens
    assert BITCOIN in tokens
    assert any("Patreon" in line for line in donate)
    assert any("Bitcoin" in line for line in donate)


def test_donate_section_comes_before_the_footer(monkeypatch, capsys):
    lines = _render(monkeypatch, capsys, 92)
    rule = next(i for i, line in enumerate(lines)
                if line and set(line) == {"─"})
    assert lines.index("DONATE") < rule
    assert all(BITCOIN not in line and PATREON not in line
               for line in lines[rule:])


def test_readme_gives_the_same_donation_details():
    text = (ROOT / "README.md").read_text(encoding="utf-8")
    assert PATREON in text
    assert BITCOIN in text
