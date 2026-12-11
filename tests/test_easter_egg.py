"""Tests for the `rkd launch` and `rkd snoopy` easter eggs.

The commands are a joke; the terminal handling is not. They write raw ANSI and
take the screen over, so what these tests pin down is that they always hand
the terminal back — cursor included, and also when interrupted — and that they
stay out of sight until somebody types their name.

`rkd snoopy` draws in braille, which a Windows console on cp1252 cannot encode
at all: there the failure is not an ugly frame but `UnicodeEncodeError`, so the
guard that skips the animation on such a terminal is pinned down here too.
"""

import io
import os
import re
import shutil
import sys

import pytest
from click.testing import CliRunner

from rocketdoo import easter_egg
from rocketdoo.cli import main
from rocketdoo.easter_egg import (
    ALT_OFF,
    ALT_ON,
    BAR_WIDTH,
    BURN_SECONDS,
    CYAN,
    ESC,
    HINT,
    HOME,
    MIN_HEIGHT,
    MIN_WIDTH,
    SHOW,
    SNOOPY,
    SNOOPY_MIN_HEIGHT,
    SNOOPY_MIN_WIDTH,
    ZEN,
    Screen,
    animate,
    burn,
    launch,
    snoopy,
)

COMMAND_ENTRY = re.compile(r"^\s+launch\b", re.MULTILINE)
SNOOPY_ENTRY = re.compile(r"^\s+snoopy\b", re.MULTILINE)
ANSI = re.compile(r"\033\[[0-9;?]*[A-Za-z]")
DRAWING = tuple(row.strip() for row in SNOOPY)


def frames_of(draw, width, height):
    """Every frame `draw` writes, stripped of escapes, as plain rows."""
    out = io.StringIO()
    draw(out, width, height, color=False, delay=0)
    return [ANSI.sub("", frame).split("\n") for frame in out.getvalue().split(HOME) if frame]


def rendered_frames(width, height):
    return frames_of(animate, width, height)


def duck_terminal(monkeypatch, size=(80, 24)):
    """Swap stdout for a stream with no `encoding` attribute at all."""
    out = DuckStream()
    monkeypatch.setattr(sys, "stdout", out)
    monkeypatch.setattr(shutil, "get_terminal_size", lambda *a, **k: os.terminal_size(size))
    return out


def rows_missing_from(width, height):
    """Drawing rows that some burn frame fails to show, at this terminal size."""
    lost = set()
    for rows in frames_of(burn, width, height)[2:]:
        text = "\n".join(rows)
        lost.update(line for line in DRAWING if line not in text)
    return lost


class FakeTTY(io.StringIO):
    """A stream that claims to be a terminal, so the animation path runs.

    `io.StringIO` reports no encoding and takes any `str` regardless, so it
    cannot stand in for a console that refuses characters. It declares the
    encoding a real terminal reports; `RealTerminal` covers the refusing one.
    """

    encoding = "utf-8"

    def isatty(self):
        return True


class RealTerminal(io.TextIOWrapper):
    """A stream that actually encodes, so an impossible character really raises."""

    def isatty(self):
        return True


class DuckStream:
    """A stdout that quacks but declares no `encoding` at all, not even None."""

    def __init__(self):
        self.written = []

    def isatty(self):
        return True

    def write(self, text):
        self.written.append(text)
        return len(text)

    def flush(self):
        pass


def fake_terminal(monkeypatch, size=(80, 24), encoding=FakeTTY.encoding):
    """Swap stdout for a terminal-looking stream, from inside the test body.

    Not a fixture: pytest reassigns sys.stdout when it resumes capture for the
    call phase, which silently undoes any patch made during fixture setup.
    """
    out = FakeTTY()
    out.encoding = encoding
    monkeypatch.setattr(sys, "stdout", out)
    monkeypatch.setattr(shutil, "get_terminal_size", lambda *a, **k: os.terminal_size(size))
    return out


class TestStaysHidden:
    def test_not_listed_among_the_commands(self):
        result = CliRunner().invoke(main, ["--help"])
        assert not COMMAND_ENTRY.search(result.output)

    def test_help_carries_the_hint(self):
        result = CliRunner().invoke(main, ["--help"])
        assert "Pre-flight" in result.output

    def test_hint_names_the_verb(self):
        """A hint that names no action leaves the command unguessable."""
        result = CliRunner().invoke(main, ["--help"])
        epilog = result.output.rsplit("Commands:", 1)[-1]
        assert "launch" in epilog.lower()

    def test_unknown_command_listing_does_not_leak_it(self):
        result = CliRunner().invoke(main, ["help", "no-such-command"])
        assert "Available commands:" in result.output
        assert not COMMAND_ENTRY.search(result.output)

    def test_runs_when_typed(self):
        result = CliRunner().invoke(main, ["launch"])
        assert result.exit_code == 0
        assert "zen de odoo" in result.output


class TestWithoutATerminal:
    def test_emits_no_escape_sequences(self, capsys):
        launch(delay=0)
        assert ESC not in capsys.readouterr().out

    def test_still_prints_the_message(self, capsys):
        launch(delay=0)
        assert "zen de odoo" in capsys.readouterr().out


class TestHandsTheTerminalBack:
    def test_enters_and_leaves_the_alternate_screen(self, monkeypatch):
        out = fake_terminal(monkeypatch)
        launch(delay=0)
        text = out.getvalue()
        assert text.index(ALT_ON) < text.index(ALT_OFF)
        assert text.rindex(SHOW) > text.rindex(HOME)

    def test_restores_everything_when_interrupted(self, monkeypatch):
        def interrupt(*args, **kwargs):
            raise KeyboardInterrupt

        out = fake_terminal(monkeypatch)
        monkeypatch.setattr(easter_egg, "animate", interrupt)
        launch(delay=0)
        text = out.getvalue()
        assert ALT_OFF in text
        assert SHOW in text

    def test_restores_everything_on_any_exception(self, monkeypatch):
        def fail(*args, **kwargs):
            raise RuntimeError("frame render failed")

        out = fake_terminal(monkeypatch)
        monkeypatch.setattr(easter_egg, "animate", fail)
        with pytest.raises(RuntimeError):
            launch(delay=0)
        text = out.getvalue()
        assert ALT_OFF in text
        assert SHOW in text

    def test_no_color_is_honoured(self, monkeypatch):
        monkeypatch.setenv("NO_COLOR", "1")
        out = fake_terminal(monkeypatch)
        launch(delay=0)
        assert CYAN not in out.getvalue()

    def test_skips_the_animation_on_a_tiny_terminal(self, monkeypatch):
        out = fake_terminal(monkeypatch, size=(20, 5))
        launch(delay=0)
        assert ALT_ON not in out.getvalue()


class TestScreen:
    def test_render_has_one_row_per_line(self):
        assert Screen(10, 4).render().count("\n") == 3

    def test_writes_outside_the_grid_are_dropped(self):
        screen = Screen(10, 4)
        screen.put(99, 0, "x")
        screen.put(0, 99, "x")
        screen.put(-1, 0, "x")
        assert "x" not in screen.render()

    def test_color_off_emits_no_color(self):
        screen = Screen(10, 2, color=False)
        screen.put(0, 0, "R", CYAN)
        assert CYAN not in screen.render()

    def test_every_frame_fits_the_smallest_allowed_terminal(self):
        frames = rendered_frames(MIN_WIDTH, MIN_HEIGHT)
        assert frames
        for rows in frames:
            assert len(rows) == MIN_HEIGHT
            assert max(len(row) for row in rows) <= MIN_WIDTH

    def test_the_checklist_is_not_clipped(self):
        """Screen.put clips at the edge, so a too-narrow row loses text silently."""
        frames = rendered_frames(MIN_WIDTH, MIN_HEIGHT)
        checklist = next(rows for rows in frames if any("pre-flight" in row for row in rows))
        assert [row for row in checklist if row.rstrip().endswith(" ok")]

    def test_the_countdown_never_covers_the_rocket(self):
        frames = rendered_frames(MIN_WIDTH, MIN_HEIGHT)
        liftoff = next(rows for rows in frames if any("LIFTOFF" in row for row in rows))
        assert any("/\\" in row for row in liftoff)


class TestZen:
    def test_every_line_has_content(self):
        assert ZEN
        assert all(line.strip() for entry in ZEN for line in entry.split("\n"))


class TestTheHint:
    def test_launch_points_at_the_second_command(self, capsys):
        launch(delay=0)
        assert HINT in capsys.readouterr().out

    def test_the_hint_names_it(self):
        """A hint that names no command leaves it unguessable."""
        assert "snoopy" in HINT.lower()

    def test_the_hint_carries_the_number(self):
        assert "catorce" in HINT.lower()


class TestSnoopyStaysHidden:
    def test_not_listed_among_the_commands(self):
        result = CliRunner().invoke(main, ["--help"])
        assert not SNOOPY_ENTRY.search(result.output)

    def test_unknown_command_listing_does_not_leak_it(self):
        result = CliRunner().invoke(main, ["help", "no-such-command"])
        assert "Available commands:" in result.output
        assert not SNOOPY_ENTRY.search(result.output)

    def test_runs_when_typed(self):
        result = CliRunner().invoke(main, ["snoopy"])
        assert result.exit_code == 0
        assert "apolo 13" in result.output.lower()


class TestSnoopyWithoutATerminal:
    def test_emits_no_escape_sequences(self, capsys):
        snoopy(delay=0)
        assert ESC not in capsys.readouterr().out

    def test_still_prints_the_message(self, capsys):
        snoopy(delay=0)
        out = capsys.readouterr().out
        assert "14 segundos" in out
        assert "Silver Snoopy" in out


class TestSnoopyHandsTheTerminalBack:
    def test_enters_and_leaves_the_alternate_screen(self, monkeypatch):
        out = fake_terminal(monkeypatch)
        snoopy(delay=0)
        text = out.getvalue()
        assert text.index(ALT_ON) < text.index(ALT_OFF)
        assert text.rindex(SHOW) > text.rindex(HOME)

    def test_restores_everything_when_interrupted(self, monkeypatch):
        def interrupt(*args, **kwargs):
            raise KeyboardInterrupt

        out = fake_terminal(monkeypatch)
        monkeypatch.setattr(easter_egg, "burn", interrupt)
        snoopy(delay=0)
        text = out.getvalue()
        assert ALT_OFF in text
        assert SHOW in text

    def test_restores_everything_on_any_exception(self, monkeypatch):
        def fail(*args, **kwargs):
            raise RuntimeError("frame render failed")

        out = fake_terminal(monkeypatch)
        monkeypatch.setattr(easter_egg, "burn", fail)
        with pytest.raises(RuntimeError):
            snoopy(delay=0)
        text = out.getvalue()
        assert ALT_OFF in text
        assert SHOW in text

    def test_no_color_is_honoured(self, monkeypatch):
        monkeypatch.setenv("NO_COLOR", "1")
        out = fake_terminal(monkeypatch)
        snoopy(delay=0)
        assert CYAN not in out.getvalue()

    def test_skips_the_animation_on_a_tiny_terminal(self, monkeypatch):
        out = fake_terminal(monkeypatch, size=(SNOOPY_MIN_WIDTH - 1, SNOOPY_MIN_HEIGHT))
        snoopy(delay=0)
        assert ALT_ON not in out.getvalue()

    def test_skips_the_animation_on_a_short_terminal(self, monkeypatch):
        out = fake_terminal(monkeypatch, size=(SNOOPY_MIN_WIDTH, SNOOPY_MIN_HEIGHT - 1))
        snoopy(delay=0)
        assert ALT_ON not in out.getvalue()


class TestLaunchAsksNothingOfTheEncoding:
    """`launch` draws pure ASCII, so no stream may be refused on its account."""

    def test_animates_over_a_stream_that_reports_no_encoding(self, monkeypatch):
        out = fake_terminal(monkeypatch, encoding=None)
        launch(delay=0)
        assert ALT_ON in out.getvalue()

    def test_animates_over_an_unknown_codec(self, monkeypatch):
        out = fake_terminal(monkeypatch, encoding="no-such-codec")
        launch(delay=0)
        assert ALT_ON in out.getvalue()

    def test_survives_a_stream_with_no_encoding_attribute_at_all(self, monkeypatch):
        """A duck-typed stdout has no `encoding`; `launch` never asked for one."""
        out = duck_terminal(monkeypatch)
        launch(delay=0)
        assert any(ALT_ON in text for text in out.written)


class TestAnEncodingThatCannotCarryIt:
    """Braille is not ASCII: on cp1252 the drawing raises instead of looking bad."""

    @pytest.mark.parametrize("encoding", ["cp1252", "cp850", "ascii", "latin-1", None, "no-such-codec"])
    def test_does_not_animate(self, monkeypatch, encoding):
        out = fake_terminal(monkeypatch, encoding=encoding)
        snoopy(delay=0)
        assert ALT_ON not in out.getvalue()

    def test_the_message_survives_a_console_that_cannot_draw_it(self, monkeypatch):
        """cp1252 refuses the braille and takes the Spanish: the story still prints.

        Written against a stream that really encodes. A `StringIO` takes any
        `str` whatever its `encoding` says, so it would pass this with the
        guard removed.
        """
        raw = io.BytesIO()
        out = RealTerminal(raw, encoding="cp1252", newline="")
        monkeypatch.setattr(sys, "stdout", out)
        monkeypatch.setattr(shutil, "get_terminal_size", lambda *a, **k: os.terminal_size((80, 24)))
        snoopy(delay=0)
        out.flush()
        text = raw.getvalue().decode("cp1252")
        assert ALT_ON not in text
        assert "Silver Snoopy" in text
        assert "oxígeno" in text

    def test_a_stream_with_no_encoding_attribute_is_refused_not_crashed(self, monkeypatch):
        """Unknowable is not the same as fine: skip the drawing, do not raise."""
        out = duck_terminal(monkeypatch)
        snoopy(delay=0)
        assert not any(ALT_ON in text for text in out.written)
        assert any("Silver Snoopy" in text for text in out.written)

    @pytest.mark.parametrize("encoding", ["utf-8", "UTF-8", "utf8"])
    def test_utf8_animates(self, monkeypatch, encoding):
        out = fake_terminal(monkeypatch, encoding=encoding)
        snoopy(delay=0)
        assert ALT_ON in out.getvalue()


class TestTheBurn:
    def test_it_lasts_fourteen_seconds(self):
        """The number is the whole point of the easter egg."""
        assert BURN_SECONDS == 14.0

    @pytest.mark.parametrize("size", [(SNOOPY_MIN_WIDTH, SNOOPY_MIN_HEIGHT), (80, 24), (200, 40)])
    def test_nothing_ever_covers_the_drawing(self, size):
        """Screen.put overwrites and clips, so a stray caption erases rows in silence."""
        assert all(DRAWING)
        assert not rows_missing_from(*size)

    def test_the_declared_minimum_is_the_real_one(self):
        """One row less and the clock starts eating the bottom of the drawing."""
        assert rows_missing_from(SNOOPY_MIN_WIDTH, SNOOPY_MIN_HEIGHT - 1)

    def test_the_clock_runs_to_the_end(self):
        frames = frames_of(burn, SNOOPY_MIN_WIDTH, SNOOPY_MIN_HEIGHT)
        text = "\n".join("\n".join(rows) for rows in frames)
        assert "T+00.0" in text
        assert f"T+{BURN_SECONDS:04.1f}" in text

    def test_the_last_frame_still_shows_the_clock_and_the_caption(self):
        rows = frames_of(burn, SNOOPY_MIN_WIDTH, SNOOPY_MIN_HEIGHT)[-1]
        text = "\n".join(rows)
        assert f"T+{BURN_SECONDS:04.1f}" in text
        assert "[" + "#" * BAR_WIDTH + "]" in text
        assert "ON COURSE FOR EARTH" in text

    def test_the_engine_stops_at_cutoff(self):
        frames = frames_of(burn, SNOOPY_MIN_WIDTH, SNOOPY_MIN_HEIGHT)
        shutdown = [rows for rows in frames if any("SHUTDOWN" in row for row in rows)]
        assert shutdown
        for rows in shutdown:
            assert not any("<" in row for row in rows)
