"""Two hidden commands, each hinted at where the previous one ends.

`rkd launch` is hinted at in the epilog of `rkd --help`; `rkd snoopy`, in the
last line `rkd launch` prints. Finding the second one is the reward for having
found the first.

The animation draws onto the terminal's alternate screen buffer, the same one
`vim` and `less` use, so the scrollback is left untouched and the terminal is
restored exactly as it was found. The closing message is printed afterwards,
on the normal screen, so it survives for the reader once the rocket is gone.

`rkd snoopy` draws the Apollo 13 burn. Every fact in its message is on the
English Wikipedia pages for the Omega Speedmaster and the Silver Snoopy award:
the service module lost an oxygen tank, the burn that brought the crew back
ran on a lunar module engine and had to last fourteen seconds, Jack Swigert
timed it with his wristwatch, and the Apollo 13 astronauts gave Omega the
Silver Snoopy for it. The burn therefore runs for fourteen real seconds.

Which lunar module engine it was is left unsaid, here and on screen: the cited
page names the descent propulsion system, the mission report it cites is read
as the reaction control system for the final correction, and the joke does not
need the distinction settled.

Frames are plain ANSI rather than `rich`: a cell-addressed grid needs control
over every character position, which markup does not give. The message that
follows is ordinary output and goes through `rich`, like the rest of the CLI.
"""

import math
import os
import random
import shutil
import sys
import time

import click
from rich.console import Console

ZEN = (
    "Studio no genera código.\nGenera arqueología.",
    "Git no ve lo que Studio escribe.\nEl upgrade sí.",
    "Lo que Studio resuelve en cinco minutos,\nla migración lo cobra en cinco horas.",
    "Todo campo x_studio_ es una decisión\nque alguien tomó un martes y nadie anotó.",
    "Un campo sin módulo es un campo sin dueño.",
    '"Lo hice con Studio" es la versión presente\nde "no sé por qué se rompió".',
)

ROCKET = ("    /\\", "   |  |", "   |RK|", "   |D |", "  /|  |\\", " /_|__|_\\")
FLAMES = ((r"  \||/", r"   \/"), (r"   ||", r"   ''"), (r"  \||/", r"   ||"))
CHECKS = ("pre-flight", "ignition", "tower clear")
STARS = ".'`*"

BLANK = "\u2800"
SNOOPY = tuple(
    line.replace(BLANK, " ")
    for line in (
        "⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⣀⠄⠀⠠⡀⠀⠀⠀⠀⠀⠀⠀⠀⠀",
        "⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⢀⠎⠀⠀⠀⢀⡴⠋⠉⢢⠀⠀⠀⠀⠀⠀",
        "⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⢠⠃⠠⠊⠰⣲⣾⡀⠀⢀⡜⠉⠉⠒⢤⠀⠀",
        "⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⢈⠀⢇⠀⡠⠀⠰⠉⠉⠉⠀⠀⠀⠀⠀⢡⠀",
        "⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠘⢄⠀⠀⠀⢠⠁⠀⠀⠀⠀⠀⠀⠀⠀⣼⢑",
        "⣤⣤⣤⣤⣤⣤⣤⡀⠀⠀⠀⠀⠀⠑⠀⡀⢀⢀⢤⠤⠤⠤⠤⠤⠐⠈⠉⠁",
        "⣴⣿⡿⢿⣿⣿⣿⣿⣿⣶⣶⣦⣤⣶⣶⡾⠿⡿⠁⡀⠤⡀⠀⠀⠀⠀⠀⠀",
        "⠀⠡⠶⠟⠋⠛⠛⠛⠛⠛⠛⠉⠉⠀⣼⠀⠀⠚⠚⠃⠐⢣⠀⠀⠀⠀⠀⠀",
        "⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⢀⣾⠇⠠⢊⣑⡦⣂⡀⠇⠀⠀⠀⠀⠀⠀",
        "⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠊⠁⠀⠃⠀⠤⡟⡃⠀⠀⠀⠀⠀⠀⠀⠀",
        "⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠒⣾⠀⠈⠑⠃⠀⠀⣧⠁⠀⠀⠀⠀⠀⠀⠀⠀",
        "⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠉⠁⠒⠒⠒⠒⠚⠛⠀⠀⠀⠀⠀⠀⠀⠀⠀",
    )
)
SNOOPY_ART = "".join(SNOOPY)
SNOOPY_WIDTH = len(SNOOPY[0])
TAIL_ROW = 6
PLUME = ("<<==", "<-==", "<<=-", " <==")
BURN_SECONDS = 14.0
BAR_WIDTH = 16

HINT = "Catorce segundos salvaron una misión. Snoopy sabe cuáles."

ESC = "\033"
ALT_ON, ALT_OFF = f"{ESC}[?1049h", f"{ESC}[?1049l"
HIDE, SHOW = f"{ESC}[?25l", f"{ESC}[?25h"
HOME, RESET = f"{ESC}[H", f"{ESC}[0m"
CYAN, YELLOW, DIM, GREEN = f"{ESC}[96m", f"{ESC}[93m", f"{ESC}[90m", f"{ESC}[92m"
WHITE = f"{ESC}[97m"

MIN_WIDTH, MIN_HEIGHT, MAX_HEIGHT = 25, 13, 40
SNOOPY_MIN_WIDTH, SNOOPY_MIN_HEIGHT = 40, 17
DUMB_TERMS = ("dumb", "unknown")


def starfield(width: int, height: int) -> list[list]:
    """Scattered points of light, as mutable rows so a caller can scroll them."""
    return [
        [random.randrange(height), random.randrange(width), random.choice(STARS)] for _ in range(max(12, width * height // 70))
    ]


class Screen:
    """A character grid with a parallel colour grid, rendered as one frame.

    Colour is kept beside the characters instead of inside them so that
    padding and overwriting stay plain string work: an escape sequence in the
    grid would break every width calculation that follows it.
    """

    def __init__(self, width: int, height: int, color: bool = True):
        self.width = width
        self.height = height
        self.color = color
        self.clear()

    def clear(self) -> None:
        self.chars = [[" "] * self.width for _ in range(self.height)]
        self.colors = [[None] * self.width for _ in range(self.height)]

    def put(self, y: int, x: int, text: str, color: str | None = None) -> None:
        if not 0 <= y < self.height:
            return
        for offset, char in enumerate(text):
            if 0 <= x + offset < self.width:
                self.chars[y][x + offset] = char
                self.colors[y][x + offset] = color

    def block(self, y: int, x: int, lines, color: str | None = None) -> None:
        for offset, line in enumerate(lines):
            self.put(y + offset, x, line, color)

    def render(self) -> str:
        rows = []
        for y in range(self.height):
            row, current = [], None
            for x in range(self.width):
                color = self.colors[y][x] if self.color else None
                if color != current:
                    row.append(RESET if color is None else color)
                    current = color
                row.append(self.chars[y][x])
            rows.append("".join(row) + RESET)
        return HOME + "\n".join(rows)


def encodable(text: str, out) -> bool:
    """Whether `out` can carry `text` at all, never mind rendering it well.

    A Windows console on cp1252 does not draw the braille badly: writing it
    raises `UnicodeEncodeError` and takes the command down. An empty `text`
    short-circuits, so a caller that draws pure ASCII is never refused over a
    stream that reports no encoding or an unknown one.
    """
    if not text:
        return True
    try:
        text.encode(getattr(out, "encoding", None) or "ascii")
    except (UnicodeEncodeError, LookupError):
        return False
    return True


def show(draw, out, *, min_width: int, min_height: int, delay: float, needs: str = "") -> None:
    """Run `draw` on the alternate screen, and hand the terminal back whatever happens.

    Skipped without a terminal (a pipe, CI), on one too small to hold the
    frame, on one that cannot interpret escapes, and on one whose encoding
    cannot carry `needs`. The caller prints its message either way.
    """
    width, height = shutil.get_terminal_size((80, 24))
    if not (
        out.isatty()
        and width >= min_width
        and height >= min_height
        and os.environ.get("TERM") not in DUMB_TERMS
        and encodable(needs, out)
    ):
        return
    try:
        out.write(ALT_ON + HIDE)
        draw(out, width, min(height, MAX_HEIGHT), not os.environ.get("NO_COLOR"), delay)
    except KeyboardInterrupt:
        pass
    finally:
        out.write(SHOW + ALT_OFF)
        out.flush()


def animate(out, width: int, height: int, color: bool = True, delay: float = 1.0) -> None:
    """Draw the launch onto `out`, which the caller has put in alternate screen."""
    screen = Screen(width, height, color)
    left = width // 2 - 4
    stars = starfield(width, height)

    def draw_stars() -> None:
        for y, x, char in stars:
            screen.put(y, x, char, DIM)

    def flush() -> None:
        out.write(screen.render())
        out.flush()

    for done in range(len(CHECKS)):
        screen.clear()
        draw_stars()
        for row, check in enumerate(CHECKS[: done + 1]):
            screen.put(height // 2 - 1 + row, max(0, left - 9), f"{check:.<22} ok", GREEN if row == done else DIM)
        flush()
        time.sleep(0.24 * delay)

    for label in ("3", "2", "1", "LIFTOFF"):
        screen.clear()
        draw_stars()
        screen.block(height - 8, left, ROCKET, CYAN)
        screen.put(height // 2 - 2, max(0, (width - len(label)) // 2), label, GREEN if label == "LIFTOFF" else YELLOW)
        flush()
        time.sleep(0.32 * delay)

    y, frame = height - 8, 0
    while y > -len(ROCKET) - 2:
        screen.clear()
        for star in stars:
            star[0] = (star[0] + 1) % height
        draw_stars()
        screen.block(y, left, ROCKET, CYAN)
        screen.block(y + len(ROCKET), left, FLAMES[frame % len(FLAMES)], YELLOW)
        flush()
        time.sleep(0.05 * delay)
        y -= 1 if frame < 4 else (2 if frame < 8 else 3)
        frame += 1

    screen.clear()
    draw_stars()
    flush()
    time.sleep(0.3 * delay)


def launch(delay: float = 1.0) -> None:
    """Animate when the terminal allows it, then print the message either way.

    Without a terminal (a pipe, CI), one too small to hold the frame, or one
    that cannot interpret escapes, the animation is skipped but the message is
    not: `rkd launch | cat` still reads, it just does not move.
    """
    show(animate, sys.stdout, min_width=MIN_WIDTH, min_height=MIN_HEIGHT, delay=delay)

    console = Console()
    console.print()
    console.print("  [dim]-- zen de odoo --[/dim]\n")
    for line in random.choice(ZEN).split("\n"):
        console.print(f"  {line}", style="italic bright_white")
    console.print()
    console.print(f"  {HINT}", style="dim")
    console.print()


@click.command(name="launch", hidden=True)
def launch_command():
    """Ignition sequence."""
    launch()


MESSAGE = (
    "Apolo 13, 1970. Un tanque de oxígeno reventó y la nave quedó averiada.",
    "El encendido que los traía de vuelta se hizo con un motor del módulo",
    "lunar, y tenía que durar 14 segundos.",
    "",
    "Jack Swigert lo cronometró con el reloj que llevaba puesto.",
    "",
    "La NASA le dio a Omega el Silver Snoopy por eso: el premio que los",
    "astronautas entregan en persona, una sola vez en la vida.",
    "",
    "Nadie se salvó por tener un plan. Se salvaron por medir antes de encender.",
)


def burn(out, width: int, height: int, color: bool = True, delay: float = 1.0) -> None:
    """Draw the burn onto `out`, which the caller has put in alternate screen.

    The clock is the point, so the burn runs for `BURN_SECONDS` of real time.
    """
    screen = Screen(width, height, color)
    stars = starfield(width, height)
    dim = DIM if color else None
    top = max(2, (height - 2 - len(SNOOPY)) // 2 + 1)

    def limb() -> None:
        """The edge of the Moon they are leaving, mostly off the left of the frame."""
        for y in range(height):
            offset = (y - (height - 1) / 2) / (height / 2)
            x = round(6 * math.sqrt(1 - offset * offset))
            screen.put(y, x, ")", dim)
            if x > 2 and y % 3 == 0:
                screen.put(y, x - 2, ".", dim)

    def centred(row: int, text: str, style: str | None) -> None:
        screen.put(row, max(0, (width - len(text)) // 2), text, style)

    def frame(x: int, elapsed: float, burning: bool) -> None:
        screen.clear()
        for star_y, star_x, char in stars:
            screen.put(star_y, star_x, char, dim)
        limb()
        screen.block(top, x, SNOOPY, WHITE if color else None)
        if burning:
            plume = PLUME[int(elapsed * 12) % len(PLUME)]
            screen.put(top + TAIL_ROW, x - len(plume), plume, YELLOW if color else None)
        style = (YELLOW if burning else GREEN) if color else None
        filled = int(BAR_WIDTH * elapsed / BURN_SECONDS)
        centred(height - 3, f"LM BURN    T+{elapsed:04.1f}", style)
        centred(height - 2, "[" + "#" * filled + "-" * (BAR_WIDTH - filled) + "]", style)

    def flush() -> None:
        out.write(screen.render())
        out.flush()

    for shown in range(2):
        screen.clear()
        for row, line in enumerate(("APOLLO 13", "1970")[: shown + 1]):
            centred(height // 2 - 1 + row, line, CYAN if color else None)
        flush()
        time.sleep(0.5 * delay)

    start = max(12, width // 2 - SNOOPY_WIDTH // 2 - 6)
    drift = max(0, width - start - SNOOPY_WIDTH - 1)
    steps = int(BURN_SECONDS / 0.1)
    for step in range(steps + 1):
        frame(start + drift * step // steps, step * BURN_SECONDS / steps, True)
        flush()
        if step < steps:
            time.sleep(0.1 * delay)

    for _ in range(6):
        frame(start + drift, BURN_SECONDS, False)
        centred(0, "SHUTDOWN", GREEN if color else None)
        centred(1, "ON COURSE FOR EARTH", GREEN if color else None)
        flush()
        time.sleep(0.25 * delay)


def snoopy(delay: float = 1.0) -> None:
    """Animate when the terminal allows it, then print the message either way.

    The burn is fourteen seconds long on purpose. Ctrl-C ends it early and
    still prints the message.
    """
    show(
        burn,
        sys.stdout,
        min_width=SNOOPY_MIN_WIDTH,
        min_height=SNOOPY_MIN_HEIGHT,
        delay=delay,
        needs=SNOOPY_ART,
    )

    console = Console()
    console.print()
    console.print("  [dim]-- apolo 13 --[/dim]\n")
    for line in MESSAGE:
        console.print(f"  {line}" if line else "", style="italic bright_white")
    console.print()
    console.print("      rkd instance deploy --env prod --dry-run", style="dim")
    console.print()


@click.command(name="snoopy", hidden=True)
def snoopy_command():
    """Fourteen seconds."""
    snoopy()
