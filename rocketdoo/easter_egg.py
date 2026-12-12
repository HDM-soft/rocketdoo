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
import unicodedata

import click
from pyfiglet import Figlet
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

    def centre(self, y: int, lines, color: str | None = None) -> None:
        """Centre a block by its widest line; a bare string is a one-line block.

        By the widest line and not line by line: a figlet rendering is one
        drawing, and centring each of its rows on its own shears it.
        """
        if isinstance(lines, str):
            lines = (lines,)
        self.block(y, max(0, (self.width - max(map(len, lines))) // 2), lines, color)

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


def legible(text: str, out) -> str:
    """`text` as the console can carry it: without its accents rather than not at all.

    The drawings are guarded by `encodable()` before anything is written; the
    messages are not, because they go out through `rich` afterwards. On a
    stream that cannot take `ó` the accents are dropped, which reads, instead
    of raising `UnicodeEncodeError` and taking the command down over a vowel.
    """
    if encodable(text, out):
        return text
    return unicodedata.normalize("NFKD", text).encode("ascii", "ignore").decode("ascii")


def tell(heading: str, lines, hint: str) -> None:
    """Print the message that follows an animation, on the normal screen.

    Every hidden command ends the same way, so the shape lives in one place:
    a heading, the text, and the line that points at the next command. The
    text goes through `legible()` because `rich` writes it straight to a
    console whose encoding nobody has checked.
    """
    console = Console()
    console.print()
    console.print(f"  [dim]-- {heading} --[/dim]\n")
    for line in lines:
        console.print(f"  {legible(line, sys.stdout)}" if line else "", style="italic bright_white")
    console.print()
    console.print(legible(hint, sys.stdout), style="dim")
    console.print()


FONTS = ("standard", "small", "mini", "short")
_FIGLETS: dict[tuple[str, str], list[str]] = {}


def figlet(text: str, font: str) -> list[str]:
    """One figlet rendering, cached, trimmed of its blank top and bottom rows.

    A missing or unreadable font returns no lines, so `big()` moves on to the
    next one. The guard is wide on purpose: pyfiglet raises several of its own
    exception types and parses font files at call time, and no font of a
    hidden command is worth a traceback.
    """
    key = (text, font)
    if key not in _FIGLETS:
        try:
            lines = [line.rstrip() for line in Figlet(font=font, width=400).renderText(text).split("\n")]
        except Exception:
            lines = []
        while lines and not lines[0]:
            lines.pop(0)
        while lines and not lines[-1]:
            lines.pop()
        _FIGLETS[key] = lines
    return _FIGLETS[key]


def big(text: str, width: int, height: int | None = None, fonts=FONTS) -> list[str]:
    """The largest figlet rendering of `text` that fits the box, or the plain text.

    Falling back to the text itself is what keeps a narrow terminal readable:
    a banner that does not fit is never drawn clipped. The fonts are ordered
    from largest to smallest, so the first that fits is the best that fits.
    """
    for font in fonts:
        lines = figlet(text, font)
        if lines and max(map(len, lines)) <= width - 2 and (height is None or len(lines) <= height):
            return lines
    return [text]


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

    band = max(1, height - 8)
    for label in ("3", "2", "1", "LIFTOFF"):
        screen.clear()
        draw_stars()
        screen.block(height - 8, left, ROCKET, CYAN)
        lines = big(label, width, band)
        screen.centre((band - len(lines)) // 2, lines, GREEN if label == "LIFTOFF" else YELLOW)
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
    tell("zen de odoo", random.choice(ZEN).split("\n"), f"  {HINT}")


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

SNOOPY_HINT = "Medir antes de encender también vale para el server. Sobre todo cuando ya se cayó."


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
        screen.centre(height - 3, f"LM BURN    T+{elapsed:04.1f}", style)
        screen.centre(height - 2, "[" + "#" * filled + "-" * (BAR_WIDTH - filled) + "]", style)

    def flush() -> None:
        out.write(screen.render())
        out.flush()

    title = [big(line, width, (height - 1) // 2) for line in ("APOLLO 13", "1970")]
    for shown in range(2):
        screen.clear()
        plate = title[: shown + 1]
        row = max(0, (height - sum(len(part) for part in plate) - len(plate) + 1) // 2)
        for part in plate:
            screen.centre(row, part, CYAN if color else None)
            row += len(part) + 1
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

    banner = big("SHUTDOWN", width, top)
    for _ in range(6):
        frame(start + drift, BURN_SECONDS, False)
        screen.centre(0, banner, GREEN if color else None)
        screen.centre(height - 1, "ON COURSE FOR EARTH", GREEN if color else None)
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
    tell("apolo 13", MESSAGE + ("", "    rkd instance deploy --env prod --dry-run"), f"  {SNOOPY_HINT}")


@click.command(name="snoopy", hidden=True)
def snoopy_command():
    """Fourteen seconds."""
    snoopy()


DOWN = tuple(
    line.replace(BLANK, " ")
    for line in (
        "⢅⢍⠪⡑⢍⠪⡑⢍⠪⡑⢍⠪⡑⢍⠪⡑⢍⠪⡑⢍⠪⡑⢍⠪⡑⢍⠪⡑⡍⠅⠁⠁⠁⠁⠁⠁⠁⠁⠁⠁⠁⠁⠁⠡⠩⢸⡩⡝⡭⢝⢝⡝⡭⡫⡭⡝",
        "⡂⢆⢃⠪⡂⡣⡑⢅⢕⢘⠔⡑⢌⠪⡨⢨⠢⡑⢌⠢⡑⢌⢢⢑⢅⠣⠑⠁⠈⠀⠀⠐⠀⠂⠐⡀⠐⠀⠀⠁⠀⠁⠈⠠⠑⠱⡸⡘⡜⢜⢜⢜⢜⢜⢜⢜",
        "⢌⠢⡑⠕⢌⢂⠪⡐⢔⠡⠊⢌⠢⡑⡨⢂⢑⠌⡢⢃⢅⠕⢔⠁⠂⠀⠀⠀⠀⠠⠁⠅⠌⢌⠔⡠⠡⡈⠄⠀⠠⠀⠁⠀⠄⠂⠀⢑⠸⡘⡔⡕⡕⡕⡕⡕",
        "⢐⠅⡪⠨⡂⠅⠕⠈⡀⡐⠈⠠⠐⡐⡐⢅⠢⡑⢌⠢⢢⢑⠅⠀⠀⠀⠀⠀⠈⠌⢌⠪⡘⢔⠱⡘⢌⢢⠨⡠⠀⡀⡀⠀⡀⠄⠈⠀⠄⠌⡺⣜⢼⢜⡼⣜",
        "⢐⠡⢂⠅⢌⠌⡐⢐⠠⠀⠐⠈⡐⠄⢌⠢⡱⡨⢢⢃⠇⡎⡪⡀⠀⠂⠀⠀⠨⡊⡆⡕⠜⠀⢅⠂⢅⠆⡇⢎⢐⢐⢄⠕⡠⠀⠀⠂⠠⢁⡺⣮⢯⣷⣻⣞",
        "⡐⢅⢢⠡⡑⡐⠨⠐⠀⠈⠀⠀⠀⠑⡐⢅⠣⡊⡪⡂⢇⠕⢜⢸⠰⡀⡀⠂⢁⠈⠢⡂⡂⠡⢐⢈⡂⡇⡕⡕⡕⡕⡥⡑⢔⠁⠀⡈⣐⡴⣯⢯⣟⡾⣾⢽",
        "⡪⡪⡢⣇⠇⠀⠁⠀⠀⠀⠀⠀⠈⠀⠀⠀⡑⡱⠰⡘⢔⢑⢅⢣⠣⡣⡣⡢⡢⡠⢡⢃⢪⠨⡂⡇⡎⡎⡎⡎⡎⡧⡣⡪⢌⢄⣰⡼⣞⣯⣯⢿⣺⣯⣟⡿",
        "⡪⣎⢏⠮⠅⠐⠐⠠⠁⠂⠁⠐⠀⠠⠀⠀⠈⠈⠊⢜⢌⠪⡢⡑⡅⡣⡪⡪⡪⡪⡢⡱⠨⡊⢜⢜⢜⢜⢜⢜⢜⢜⡕⢕⠕⡙⡾⡽⡯⣗⡯⣟⣗⣷⣫⣟",
        "⡑⠀⠀⠀⠀⠀⡈⠄⡂⠢⢨⠠⠡⡂⡂⠄⠀⠂⢀⡢⣗⣝⢔⡕⡜⣌⢆⢇⢎⢎⠢⡈⡂⡪⠢⡣⡱⡑⡅⡇⡇⢇⢇⢇⢑⠌⡞⣽⢯⣷⣻⡽⡾⣞⣾⣺",
        "⢜⣄⠀⠀⠀⢀⠢⠡⡨⢊⠢⡑⡁⠂⢌⢆⢂⡠⣖⢯⣺⢜⡮⣮⣳⡳⣕⣧⣳⣕⠕⡐⡁⠢⢑⢌⢎⢪⠪⡨⡊⢎⠎⡐⠄⠅⡊⡪⢯⡺⣪⢯⢯⣳⣳⣽",
        "⡧⡳⣝⢗⡬⠀⡪⠐⠀⠀⠌⡢⡐⡐⡢⡣⡺⣪⢯⢯⢾⢽⣝⣞⢮⢯⢗⣗⣗⢷⡱⡨⠘⢌⠆⡢⢃⠕⡑⠌⢌⠂⠅⠄⠅⠡⢐⠈⢮⢞⡷⣯⢿⣺⣷⣻",
        "⢽⢝⣞⢽⡪⡂⡪⡨⡨⡐⢅⢪⢪⠐⢜⠜⣎⡯⣳⣝⣗⢯⣞⢮⡯⣯⣻⡺⣮⡻⣎⢆⠣⡑⠌⡂⠕⠨⠨⠨⠐⢈⠨⠠⠁⠅⢂⢁⠣⡑⡝⣽⣻⡽⣾⣽",
        "⣣⢳⢕⣝⢞⢆⠕⢌⠢⡊⠔⠡⠡⡑⠅⢕⢅⢫⡳⡵⡽⣕⢯⣳⡻⣺⣪⢯⣞⢽⢽⢆⠅⠂⠁⠂⡁⠌⢐⠀⡊⡀⢂⠡⠈⠌⠠⠐⡈⡐⠨⡐⢕⢻⣳⢯",
        "⢪⠣⡋⢎⠎⡇⡇⢅⠊⠄⠕⢁⠑⢌⢌⠢⡁⡂⠣⢯⡺⡪⡯⣺⡪⡗⡗⡗⣗⢽⡹⡹⡹⡰⠁⡄⠠⠐⡀⢂⢐⢀⠂⠌⠄⢁⠂⡡⠐⡠⢁⢂⠅⡂⡪⡫",
    )
)
DOWN_ART = "".join(DOWN)
DOWN_WIDTH = max(len(line) for line in DOWN)
DOWN_LINES = ('"The server is down."', '"...and the backup?"')
PUNCHLINE = "ON THE SERVER"
DOWN_MIN_WIDTH, DOWN_MIN_HEIGHT = 60, 22

DOWN_MESSAGE = (
    "Un backup que nunca restauraste no es un backup. Es una carpeta.",
    "",
    "Lo que prueba que existe no es que el cron haya salido con 0: es haberlo",
    "levantado en otro lado y haber entrado.",
    "",
    "    rkd instance import-db --env stage --from-env prod",
)

DOWN_HINT = "El primer bug fue una polilla de verdad. Quien la encontró fue, con todas las letras, amazing."


def crash(out, width: int, height: int, color: bool = True, delay: float = 1.0) -> None:
    """Draw the three beats onto `out`, which the caller has put in alternate screen.

    The first two lines stay plain text and only the answer is a figlet
    drawing: the setup is read, the punchline is seen.
    """
    screen = Screen(width, height, color)
    art = DOWN[: max(1, height - 7)]
    punch = big(PUNCHLINE, width, max(2, height - len(art) - 4))
    left = max(0, (width - DOWN_WIDTH) // 2)

    def beat(said: int, punchline: bool = False) -> None:
        screen.clear()
        screen.block(1, left, art, WHITE if color else None)
        for offset, line in enumerate(DOWN_LINES[:said]):
            style = (DIM if offset < said - 1 else CYAN) if color else None
            screen.centre(len(art) + 2 + offset, line, style)
        if punchline:
            screen.centre(height - len(punch) - 1, punch, YELLOW if color else None)

    def flush() -> None:
        out.write(screen.render())
        out.flush()

    for said in (0, 1, 2):
        beat(said)
        flush()
        time.sleep((0.9 if said == 0 else 1.3) * delay)

    for _ in range(2):
        beat(2, punchline=True)
        flush()
        time.sleep(0.12 * delay)
        beat(2)
        flush()
        time.sleep(0.08 * delay)
    beat(2, punchline=True)
    flush()
    time.sleep(2.4 * delay)


def server_down(delay: float = 1.0) -> None:
    """Animate when the terminal allows it, then print the message either way."""
    show(
        crash,
        sys.stdout,
        min_width=DOWN_MIN_WIDTH,
        min_height=DOWN_MIN_HEIGHT,
        delay=delay,
        needs=DOWN_ART,
    )
    tell("y el backup", DOWN_MESSAGE, f"  {DOWN_HINT}")


@click.command(name="server-down", hidden=True)
def server_down_command():
    """It is on the server."""
    server_down()


GRACE = tuple(
    line.replace(BLANK, " ")
    for line in (
        "⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⣀⣀⣀⣤⣤⣤⣤⣀⣀⣀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀",
        "⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⣀⣤⣶⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣶⣤⣀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀",
        "⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⢀⣴⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣦⡀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀",
        "⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⣴⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⡿⠟⠻⢿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣦⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀",
        "⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⣼⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⡏⢀⣴⣦⡀⢹⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣧⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀",
        "⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠿⠿⠿⠿⠿⠿⠿⠿⠿⠿⠿⣿⣧⠛⠿⠿⠛⣼⣿⠿⠿⠿⠿⠿⠿⠿⠿⠿⠿⠿⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀",
        "⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⣠⣴⡿⠛⠋⠉⠀⠀⠉⠙⠛⢿⣦⣄⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀",
        "⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⣀⣀⣀⣀⣀⣀⣠⣾⣿⣥⣤⣤⣤⣤⣤⣤⣤⣤⣤⣤⣬⣿⣷⣄⣀⣀⣀⣀⣀⣀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀",
        "⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⣀⣤⣴⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣦⣤⣀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀",
        "⠀⠀⠀⠀⠀⠀⠀⠀⠴⠿⠿⠿⠿⠿⠿⠿⠿⣿⣿⠿⠿⠿⠿⠿⠿⠿⠿⠿⠿⠿⠿⠿⠿⠿⠿⠿⠿⣿⣿⠿⠿⠿⠿⠿⠿⠿⠿⠦⠀⠀⠀⠀⠀⠀⠀⠀",
        "⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⢀⣿⠃⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠘⣿⡀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀",
        "⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⢸⣿⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⣿⡇⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀",
        "⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⢸⡷⠀⣀⡤⠤⠤⢄⡀⠀⠀⠀⠀⠀⠀⢀⡠⠤⠤⠤⣀⠀⢾⡇⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀",
        "⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⢸⣿⠊⠀⠀⠀⠀⠀⠈⢣⣀⣀⣀⣀⡔⠁⠀⠀⠀⠀⠀⠑⣿⡇⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀",
        "⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠘⣿⣆⡀⠀⠀⠀⠀⣀⠜⠀⠀⠀⠀⠳⣀⠀⠀⠀⠀⢀⣰⣿⠃⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀",
        "⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠹⣷⡈⠙⠒⠚⠉⠁⠀⠀⠀⠀⠀⠀⠈⠉⠓⠒⠋⢁⣾⠏⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀",
        "⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠹⣷⡀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⢀⣾⠏⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀",
        "⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠙⢿⣦⡀⠀⠀⠒⠒⠒⠒⠒⠒⠀⠀⢀⣴⡿⠋⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀",
        "⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠙⠿⣷⣤⣄⣀⣀⣀⣀⣠⣤⣾⠿⠋⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀",
        "⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⣹⣿⣿⣿⣿⣿⣿⣏⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀",
        "⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⢻⣿⣿⣿⣿⣿⣿⡟⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀",
        "⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⣀⣤⣤⣤⣤⠀⠘⢿⣿⣿⣿⣿⡿⠃⠀⣤⣴⣤⣤⣀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀",
        "⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⢀⣠⣴⣶⣿⣿⣿⣿⣿⣿⣧⠀⠀⠈⠉⠉⠁⠀⠀⣼⣿⣿⣿⣿⣿⣿⣷⣦⣄⡀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀",
        "⠀⠀⠀⠀⠀⠀⠀⠀⠀⢀⣠⣴⣾⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣷⡀⢠⣦⣴⡄⢀⣾⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣷⣦⣄⣀⠀⠀⠀⠀⠀⠀⠀⠀⠀",
        "⠀⠀⠀⠀⠀⠀⣠⣶⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣷⣸⣿⣿⣇⣾⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣶⣄⠀⠀⠀⠀⠀⠀",
        "⠀⠀⠀⠀⠀⣰⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣦⠀⠀⠀⠀⠀",
        "⠀⠀⠀⠀⣼⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣧⠀⠀⠀⠀",
        "⠀⠀⠀⣼⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣧⠀⠀⠀",
        "⠀⢀⣼⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣷⡀⠀",
        "⢀⣾⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣷⡀",
    )
)
GRACE_ART = "".join(GRACE)
GRACE_WIDTH = max(len(line) for line in GRACE)
GRACE_MIN_WIDTH, GRACE_MIN_HEIGHT = 60, 24

GRACE_QUOTES = (
    ('"A ship in port is safe,', "but that's not what ships are built for.\""),
    ('"The most dangerous phrase in the language is:', "'We've always done it this way.'\""),
    ("\"It's easier to ask forgiveness", 'than it is to get permission."'),
    ('"Humans are allergic to change."',),
    ("First actual case of bug being found.", "-- Mark II log, 9 September 1947"),
)

GRACE_MESSAGE = (
    "Grace Murray Hopper, 1906-1992. Doctora en matemáticas por Yale, programó",
    "el Harvard Mark I durante la guerra y escribió el A-0: el primer compilador.",
    "",
    "Antes de eso, programar era escribir código máquina. FLOW-MATIC, el lenguaje",
    "que vino después, fue el primero con sintaxis en inglés, y de ahí salió COBOL.",
    "",
    "El 9 de septiembre de 1947 encontraron una polilla trabada en un relé del",
    "Mark II. La pegaron en el cuaderno de bitácora y anotaron al lado:",
    '"First actual case of bug being found".',
    "",
    "Llegó a contraalmirante. Repartía cables de treinta centímetros y decía que",
    "eso era un nanosegundo: lo que la luz recorre mientras tu programa espera.",
)

GRACE_HINT = "El cohete sigue en la plataforma. Siempre siguió."


def portrait(out, width: int, height: int, color: bool = True, delay: float = 1.0) -> None:
    """Draw the portrait onto `out`, which the caller has put in alternate screen.

    Nothing is ever cleared: the banner stays, the drawing fills in row by row
    under it, and the quote lands at the end. The drawing is trimmed from the
    bottom when the terminal is short, because the rows that go are the
    shoulders, and a portrait that stops at the chest is still a portrait.
    """
    screen = Screen(width, height, color)
    banner = big("AMAZING GRACE", width, max(1, (height - 6) // 3))
    quote = random.choice(GRACE_QUOTES)
    top = len(banner) + 1
    art = GRACE[: max(1, height - top - len(quote) - 1)]
    left = max(0, (width - GRACE_WIDTH) // 2)

    def flush() -> None:
        out.write(screen.render())
        out.flush()

    screen.centre(0, banner, CYAN if color else None)
    flush()
    time.sleep(0.6 * delay)

    for shown in range(1, len(art) + 1):
        screen.block(top, left, art[:shown], WHITE if color else None)
        flush()
        time.sleep(0.04 * delay)

    for offset, line in enumerate(quote):
        screen.centre(height - len(quote) + offset, line, GREEN if color else None)
    flush()
    time.sleep(2.6 * delay)


def amazing_grace(delay: float = 1.0) -> None:
    """Animate when the terminal allows it, then print the message either way."""
    show(
        portrait,
        sys.stdout,
        min_width=GRACE_MIN_WIDTH,
        min_height=GRACE_MIN_HEIGHT,
        delay=delay,
        needs=GRACE_ART,
    )
    tell("amazing grace", GRACE_MESSAGE, f"  {GRACE_HINT}")


@click.command(name="amazing-grace", hidden=True)
def amazing_grace_command():
    """Fourteen inches of nanosecond."""
    amazing_grace()
