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
    DOWN,
    DOWN_HINT,
    DOWN_MIN_HEIGHT,
    DOWN_MIN_WIDTH,
    ESC,
    GRACE,
    GRACE_HINT,
    GRACE_MIN_HEIGHT,
    GRACE_MIN_WIDTH,
    GRACE_QUOTES,
    HINT,
    HOME,
    MIN_HEIGHT,
    MIN_WIDTH,
    ROCKET,
    SHOW,
    SNOOPY,
    SNOOPY_HINT,
    SNOOPY_MIN_HEIGHT,
    SNOOPY_MIN_WIDTH,
    ZEN,
    Screen,
    amazing_grace,
    animate,
    big,
    burn,
    crash,
    launch,
    legible,
    portrait,
    server_down,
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


def missing_rows(draw, art, width, height, skip=0):
    """Art rows that some frame of `draw` fails to show, at this terminal size."""
    lost = set()
    for rows in frames_of(draw, width, height)[skip:]:
        text = "\n".join(rows)
        lost.update(line for line in art if line.strip() and line not in text)
    return lost


def rows_missing_from(width, height):
    """Drawing rows that some burn frame fails to show, at this terminal size."""
    return missing_rows(burn, DRAWING, width, height, skip=2)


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

    @pytest.mark.parametrize("size", [(MIN_WIDTH, MIN_HEIGHT), (80, 24), (200, 40)])
    def test_the_countdown_never_covers_the_rocket(self, size):
        """The banner is drawn above the rocket, not over it, at any width.

        It no longer reads `LIFTOFF`: the word is a figlet drawing, so the
        frame is found by the first row of that drawing. Which is also what
        proves the banner reached the screen rather than being skipped.
        """
        width, height = size
        frames = rendered_frames(width, height)
        banner = big("LIFTOFF", width, max(1, height - 8))
        liftoff = next(rows for rows in frames if any(banner[0].strip() in row for row in rows))
        assert all(any(line.strip() in row for row in liftoff) for line in banner)
        assert all(any(line.strip() in row for row in liftoff) for line in ROCKET)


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
        """Cutoff frames carry the banner and no plume; the banner is a drawing now."""
        frames = frames_of(burn, SNOOPY_MIN_WIDTH, SNOOPY_MIN_HEIGHT)
        top = max(2, (SNOOPY_MIN_HEIGHT - 2 - len(DRAWING)) // 2 + 1)
        banner = big("SHUTDOWN", SNOOPY_MIN_WIDTH, top)
        shutdown = [rows for rows in frames if any(banner[0].strip() in row for row in rows)]
        assert shutdown
        for rows in shutdown:
            assert all(any(line.strip() in row for row in rows) for line in banner)
            assert not any("<" in row for row in rows)


DOWN_DRAWING = tuple(row.strip() for row in DOWN)
GRACE_DRAWING = tuple(row.strip() for row in GRACE)
EGGS = (
    (launch, MIN_WIDTH, MIN_HEIGHT, "zen de odoo"),
    (snoopy, SNOOPY_MIN_WIDTH, SNOOPY_MIN_HEIGHT, "apolo 13"),
    (server_down, DOWN_MIN_WIDTH, DOWN_MIN_HEIGHT, "y el backup"),
    (amazing_grace, GRACE_MIN_WIDTH, GRACE_MIN_HEIGHT, "amazing grace"),
)


class TestEveryEggStaysHidden:
    """A hidden command is the whole premise: listed once, it is not an easter egg."""

    @pytest.mark.parametrize("name", ["launch", "snoopy", "server-down", "amazing-grace"])
    def test_not_listed_among_the_commands(self, name):
        output = CliRunner().invoke(main, ["--help"]).output
        assert not re.search(rf"^\s+{re.escape(name)}\b", output, re.MULTILINE)

    @pytest.mark.parametrize("name", ["launch", "snoopy", "server-down", "amazing-grace"])
    def test_answers_when_somebody_types_its_name(self, name):
        assert CliRunner().invoke(main, [name, "--help"]).exit_code == 0


class TestEveryEggHandsTheTerminalBack:
    """Raw ANSI with no `finally` leaves a terminal with no cursor and no scrollback."""

    @pytest.mark.parametrize("run,width,height,heading", EGGS)
    def test_closes_the_alternate_screen_and_shows_the_cursor(self, monkeypatch, run, width, height, heading):
        out = fake_terminal(monkeypatch, size=(width, height))
        run(delay=0)
        text = out.getvalue()
        assert text.index(ALT_ON) < text.index(ALT_OFF)
        assert text.rstrip().endswith(ALT_OFF) or SHOW in text

    @pytest.mark.parametrize("run,width,height,heading", EGGS)
    def test_an_interrupt_still_hands_it_back(self, monkeypatch, run, width, height, heading):
        out = fake_terminal(monkeypatch, size=(width, height))
        monkeypatch.setattr(easter_egg.time, "sleep", lambda *_: (_ for _ in ()).throw(KeyboardInterrupt))
        run(delay=1)
        assert SHOW + ALT_OFF in out.getvalue()


class TestEveryEggSpeaksWithoutATerminal:
    """`rkd server-down | cat` still reads; it just does not move."""

    @pytest.mark.parametrize("run,width,height,heading", EGGS)
    def test_the_message_survives_a_pipe(self, monkeypatch, capsys, run, width, height, heading):
        monkeypatch.setattr(shutil, "get_terminal_size", lambda *a, **k: os.terminal_size((width, height)))
        run(delay=0)
        out = capsys.readouterr().out
        assert ESC not in out
        assert heading in out

    @pytest.mark.parametrize("run,width,height,heading", EGGS)
    def test_a_terminal_one_row_too_short_does_not_animate(self, monkeypatch, run, width, height, heading):
        out = fake_terminal(monkeypatch, size=(width, height - 1))
        run(delay=0)
        assert ALT_ON not in out.getvalue()


class TestTheBrailleEggsRefuseAConsoleThatCannotEncodeThem:
    """cp1252 cannot carry braille: the drawing is skipped, the story is not."""

    @pytest.mark.parametrize("run,width,height,heading", EGGS[1:])
    @pytest.mark.parametrize("encoding", ["cp1252", "cp850", "ascii", "latin-1"])
    def test_does_not_animate(self, monkeypatch, run, width, height, heading, encoding):
        out = fake_terminal(monkeypatch, size=(width, height), encoding=encoding)
        run(delay=0)
        assert ALT_ON not in out.getvalue()


class TestAnAsciiConsoleGetsTheMessageAnyway:
    """The hole left open by #367: the drawings were guarded, the messages were not.

    `PYTHONIOENCODING=ascii rkd launch` raised `UnicodeEncodeError` on the `ó`
    of `misión`, after the animation had already run. Written against a stream
    that really encodes: a `StringIO` takes any `str` whatever its `encoding`
    says, so it would pass this with `legible()` removed.
    """

    @pytest.mark.parametrize("run,width,height,heading", EGGS)
    def test_does_not_raise_and_still_prints(self, monkeypatch, run, width, height, heading):
        raw = io.BytesIO()
        out = RealTerminal(raw, encoding="ascii", newline="")
        monkeypatch.setattr(sys, "stdout", out)
        monkeypatch.setattr(shutil, "get_terminal_size", lambda *a, **k: os.terminal_size((width, height)))
        run(delay=0)
        out.flush()
        assert heading in ANSI.sub("", raw.getvalue().decode("ascii"))

    def test_accents_are_dropped_not_replaced(self):
        """`misi?n` is noise; `mision` is a word."""
        raw = io.BytesIO()
        out = RealTerminal(raw, encoding="ascii", newline="")
        assert legible("una misión de catorce segundos", out) == "una mision de catorce segundos"

    def test_a_console_that_can_carry_it_keeps_the_accents(self):
        raw = io.BytesIO()
        out = RealTerminal(raw, encoding="utf-8", newline="")
        assert legible("una misión", out) == "una misión"


class TestBig:
    """The banner either fits or is not a banner: it is never drawn clipped."""

    @pytest.mark.parametrize("text", ["3", "LIFTOFF", "APOLLO 13", "SHUTDOWN", "ON THE SERVER", "AMAZING GRACE"])
    @pytest.mark.parametrize("width", [20, 25, 40, 60, 80, 200])
    def test_never_wider_than_the_box(self, text, width):
        assert max(len(line) for line in big(text, width)) <= max(width - 2, len(text))

    @pytest.mark.parametrize("height", [1, 2, 3, 5, 40])
    def test_never_taller_than_the_box(self, height):
        lines = big("LIFTOFF", 200, height)
        assert len(lines) <= height or lines == ["LIFTOFF"]

    def test_a_box_too_small_falls_back_to_the_plain_text(self):
        assert big("AMAZING GRACE", 10) == ["AMAZING GRACE"]

    def test_a_wide_box_gets_a_real_drawing(self):
        assert len(big("AMAZING GRACE", 200)) > 1

    def test_an_unknown_font_is_skipped_not_raised(self):
        assert big("x", 200, fonts=("no-such-font", "standard"))


class TestServerDown:
    @pytest.mark.parametrize("size", [(DOWN_MIN_WIDTH, DOWN_MIN_HEIGHT), (80, 24), (200, 40)])
    def test_nothing_ever_covers_the_drawing(self, size):
        """Screen.put overwrites and clips, so a stray caption erases rows in silence."""
        assert all(DOWN_DRAWING)
        assert not missing_rows(crash, DOWN_DRAWING, *size)

    @pytest.mark.parametrize("size", [(DOWN_MIN_WIDTH, DOWN_MIN_HEIGHT), (80, 24), (200, 40)])
    def test_every_frame_fits_the_terminal(self, size):
        width, height = size
        for rows in frames_of(crash, width, height):
            assert len(rows) == height
            assert max(len(row) for row in rows) <= width

    def test_the_setup_comes_before_the_punchline(self):
        frames = frames_of(crash, 80, 24)
        said = [i for i, rows in enumerate(frames) if any("and the backup?" in row for row in rows)]
        punch = [i for i, rows in enumerate(frames) if any(big("ON THE SERVER", 80)[0].strip() in row for row in rows)]
        assert said and punch
        assert min(said) < min(punch)

    def test_the_last_frame_keeps_both_lines_and_the_punchline(self):
        rows = frames_of(crash, 80, 24)[-1]
        text = "\n".join(rows)
        assert "The server is down." in text
        assert "and the backup?" in text
        assert all(line.strip() in text for line in big("ON THE SERVER", 80))


class TestAmazingGrace:
    @pytest.mark.parametrize("size", [(GRACE_MIN_WIDTH, GRACE_MIN_HEIGHT), (80, 30), (200, 40)])
    def test_the_last_frame_carries_banner_portrait_and_quote(self, monkeypatch, size):
        """The three live on one screen, so any of them can erase another."""
        monkeypatch.setattr(easter_egg.random, "choice", lambda seq: seq[0])
        width, height = size
        rows = frames_of(portrait, width, height)
        text = "\n".join(rows[-1])
        assert all(line.strip() in text for line in big("AMAZING GRACE", width))
        assert all(line in text for line in GRACE_QUOTES[0])
        shown = [row for row in GRACE_DRAWING if row and row in text]
        assert shown

    def test_the_visible_portrait_is_the_top_of_it_unbroken(self):
        """Short terminals drop the shoulders; they never punch a hole in the middle."""
        text = "\n".join(frames_of(portrait, GRACE_MIN_WIDTH, GRACE_MIN_HEIGHT)[-1])
        drawn = [row in text for row in GRACE_DRAWING if row]
        assert drawn[0]
        assert drawn == sorted(drawn, reverse=True)

    def test_a_tall_terminal_shows_the_whole_portrait(self):
        text = "\n".join(frames_of(portrait, 80, 40)[-1])
        assert all(row in text for row in GRACE_DRAWING if row)

    @pytest.mark.parametrize("size", [(GRACE_MIN_WIDTH, GRACE_MIN_HEIGHT), (80, 30), (200, 40)])
    def test_every_frame_fits_the_terminal(self, size):
        width, height = size
        for rows in frames_of(portrait, width, height):
            assert len(rows) == height
            assert max(len(row) for row in rows) <= width

    def test_the_portrait_is_revealed_row_by_row(self):
        frames = frames_of(portrait, 80, 40)
        drawn = [sum(1 for row in GRACE_DRAWING if row and row in "\n".join(rows)) for rows in frames]
        assert drawn == sorted(drawn)
        assert drawn[0] < drawn[-1]

    @pytest.mark.parametrize("quote", GRACE_QUOTES)
    def test_every_quote_fits_the_narrowest_terminal(self, quote):
        """A quote wider than the frame is silently clipped by Screen.put."""
        assert max(len(line) for line in quote) <= GRACE_MIN_WIDTH - 2

    def test_the_quotes_rotate(self, monkeypatch):
        """Each run shows one of them; which one is the only thing left to chance."""
        picked = []
        monkeypatch.setattr(easter_egg.random, "choice", lambda seq: picked.append(seq) or seq[0])
        frames_of(portrait, 80, 40)
        assert GRACE_QUOTES in picked


class TestTheChain:
    """Each command is found at the end of the previous one; nothing names itself."""

    @pytest.mark.parametrize(
        "hint,word",
        [
            (HINT, "snoopy"),
            (SNOOPY_HINT, "server"),
            (DOWN_HINT, "amazing"),
            (GRACE_HINT, "cohete"),
        ],
    )
    def test_the_hint_points_at_the_next_one(self, hint, word):
        assert word in hint.lower()

    @pytest.mark.parametrize(
        "hint,name",
        [(HINT, "snoopy"), (SNOOPY_HINT, "server-down"), (DOWN_HINT, "amazing-grace"), (GRACE_HINT, "launch")],
    )
    def test_the_hint_never_spells_the_command_out(self, hint, name):
        assert f"rkd {name}" not in hint.lower()
