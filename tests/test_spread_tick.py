"""Platform portability for the scheduled sampler.

The scheduled tick could not run anywhere but this Windows box: its launcher hardcoded
`D:/github/Forex-Trading-Bot` and `.venv/Scripts/python.exe`. These tests pin the properties
that make it movable — path resolution from the file's own location, and interpreter
discovery per platform.
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest


REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO))

from scripts.spread_tick import (  # noqa: E402
    VENV_INTERPRETERS,
    describe_platform,
    find_venv_python,
    repo_root,
)
from scripts.sample_spread_quiet import DEFAULT_SECONDS, parse_seconds  # noqa: E402


def _string_literals_excluding_docstring(path: Path) -> list[str]:
    """Every string literal in a module EXCEPT its docstring.

    Checking raw text would flag the module's own explanation of what it replaced — the
    docstring legitimately names `D:/github/Forex-Trading-Bot` to say why it is gone. What
    matters is whether a path is *used*, so the docstring is excluded and the rest inspected.
    """
    import ast

    tree = ast.parse(path.read_text(encoding="utf-8"))
    docstring = ast.get_docstring(tree, clean=False)
    found = [
        node.value for node in ast.walk(tree)
        if isinstance(node, ast.Constant) and isinstance(node.value, str)
        and node.value != docstring
    ]
    return found


class TestRepoRoot:
    def test_resolves_from_the_file_not_a_fixed_path(self):
        """The whole point: no drive letter anywhere in the resolution."""
        root = repo_root()
        assert (root / "scripts" / "spread_tick.py").exists()
        assert (root / "pyproject.toml").exists()

    def test_accepts_an_explicit_location(self, tmp_path):
        fake = tmp_path / "a" / "b" / "c.py"
        fake.parent.mkdir(parents=True)
        fake.write_text("")
        assert repo_root(fake) == tmp_path / "a"

    def test_no_drive_letter_is_USED(self):
        # Not "is never mentioned" — the docstring names the old path on purpose. This
        # checks that no code path constructs a drive-lettered path.
        literals = _string_literals_excluding_docstring(REPO / "scripts" / "spread_tick.py")
        offenders = [s for s in literals
                     if "D:/github" in s or "D:\\github" in s or "Scripts/python" in s]
        assert not offenders, f"hardcoded platform path still used: {offenders}"


class TestInterpreterDiscovery:
    def test_finds_the_windows_layout(self, tmp_path):
        exe = tmp_path / ".venv" / "Scripts" / "python.exe"
        exe.parent.mkdir(parents=True)
        exe.write_text("")
        assert find_venv_python(tmp_path) == exe

    def test_finds_the_posix_layout(self, tmp_path):
        exe = tmp_path / ".venv" / "bin" / "python"
        exe.parent.mkdir(parents=True)
        exe.write_text("")
        assert find_venv_python(tmp_path) == exe

    def test_finds_the_posix_python3_variant(self, tmp_path):
        exe = tmp_path / ".venv" / "bin" / "python3"
        exe.parent.mkdir(parents=True)
        exe.write_text("")
        assert find_venv_python(tmp_path) == exe

    def test_prefers_the_windows_layout_when_both_exist(self, tmp_path):
        # Mutually exclusive in practice, but the order must be deterministic rather than
        # filesystem-dependent.
        win = tmp_path / ".venv" / "Scripts" / "python.exe"
        win.parent.mkdir(parents=True)
        win.write_text("")
        posix = tmp_path / ".venv" / "bin" / "python"
        posix.parent.mkdir(parents=True)
        posix.write_text("")
        assert find_venv_python(tmp_path) == win

    def test_returns_none_rather_than_raising_when_absent(self, tmp_path):
        # A missing venv is a configuration fact, not an error — the caller decides whether
        # to fall back or stop, and it must be able to tell the difference.
        assert find_venv_python(tmp_path) is None

    @pytest.mark.skipif(
        not (REPO / ".venv").exists(),
        reason="local-only check: a clean CI checkout has no .venv (it is gitignored)",
    )
    def test_the_real_repo_has_a_discoverable_interpreter(self):
        # Asserts this working copy carries a usable interpreter. CI checks out a clean tree
        # with no .venv, so the condition under test simply is not present there; interpreter
        # discovery itself is covered by the platform tests above.
        found = find_venv_python(REPO)
        assert found is not None, "this repo should have a .venv"
        assert found.exists()

    def test_both_platform_layouts_are_declared(self):
        rendered = {str(p) for p in VENV_INTERPRETERS}
        assert any("Scripts" in r for r in rendered), "Windows layout missing"
        assert any("bin" in r for r in rendered), "POSIX layout missing"

    def test_describe_platform_names_windows_and_posix(self):
        text = describe_platform()
        assert "Windows" in text or "POSIX" in text


class TestSecondsKnob:
    """A first version ignored its own argv, so `--seconds 120` silently got 480.

    A knob that does nothing is worse than no knob, because it reads as working.
    """

    def test_parses_an_explicit_value(self):
        assert parse_seconds(["--seconds", "120"]) == 120.0

    def test_parses_a_float(self):
        assert parse_seconds(["--seconds", "12.5"]) == 12.5

    def test_falls_back_to_the_default(self):
        assert parse_seconds([]) == DEFAULT_SECONDS

    def test_ignores_unknown_arguments(self):
        # The cron shim may pass extras; that must not be fatal.
        assert parse_seconds(["--seconds", "60", "--whatever"]) == 60.0

    def test_the_default_is_not_zero(self):
        assert DEFAULT_SECONDS > 0


class TestNoStaleHardcoding:
    def test_the_quiet_sampler_does_not_hardcode_a_platform(self):
        literals = _string_literals_excluding_docstring(REPO / "scripts" / "sample_spread_quiet.py")
        offenders = [s for s in literals if "Scripts/python" in s or "Scripts\\python" in s
                     or "D:/github" in s or "D:\\github" in s]
        assert not offenders, f"hardcoded platform path still used: {offenders}"

    def test_the_launcher_passes_seconds_through(self):
        # The passthrough is the fix for the ignored-argv bug; if it regresses the knob is
        # dead again and nothing would say so.
        source = (REPO / "scripts" / "spread_tick.py").read_text(encoding="utf-8")
        assert '"--seconds", str(args.seconds)' in source
