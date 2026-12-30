"""Invariants for the GUI static files under `rocketdoo/gui/static/`.

The GUI is a Vue 3 SPA split into `index.html` (shell), `app.css`, `i18n.js`
(the `L` dictionaries) and `app.js`, with no build step. Colors live as CSS custom properties declared in three theme
blocks: the light-mode default `:root`, `@media (prefers-color-scheme: dark)`
and `:root[data-theme="dark"]`. RGB triplets used for translucent overlays
(`rgba(var(--br-rgb), .3)`) are declared the same way, as a component token
consumed by `rgba()`. These tests pin down the structure so a future edit
can't reintroduce a literal hex color, a hand-written `rgba()`/`rgb()`/
`hsl()`/`hsla()`, a CSS named color, or drift the three blocks apart.

The only literals allowed to remain outside the theme blocks are the
log-level colors inside the Docker log terminal (`.log-term`, `.log-err`,
`.log-warn`): that surface is exempt from theming because it renders real
terminal output at high contrast in both themes. `test_terminal_hex_exceptions_are_only_the_log_level_colors`
checks that exclusively, by counting occurrences, not just finding one.

Contrast is checked two ways. `CONTRAST_PAIRS` covers text/icons rendered
directly on a surface. `TINTED_CONTRAST_PAIRS` covers badges/pills, which
never render on the plain surface: the text sits on its own translucent tint
(`rgba(var(--x-rgb), alpha)`) composited over the surface, and RF3 requires
4.5:1 against that *real*, composited background, not the surface alone.
`BORDER_CONTRAST_PAIRS` covers WCAG 1.4.11's non-text 3:1 for the few borders
that are the only thing identifying a control (`.input`, `.btn-ghost`, the
switch's off-state fill) — plain card/table dividers don't need this, they
are not the sole way to identify a component.

A separate test guards RF6 (every element operable by keyboard has a visible
focus indicator): anything wired to `@click` has to be a tag the browser
already puts in the tab order (`<button>`, or `<a href="...">`), never a bare
`<div>`/`<span>`/`<a>` without `href`. Those never receive focus at all, so no
amount of `:focus-visible` CSS makes them keyboard-operable.
"""

import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest

STATIC = Path(__file__).resolve().parent.parent / "rocketdoo" / "gui" / "static"
INDEX_HTML = STATIC / "index.html"

HEX_RE = re.compile(r"(?<!&)#[0-9A-Fa-f]{3,8}")
# A color function is only a literal when its first argument is a number: `rgba(var(--x),.4)`
# is a token reference and must not match, `rgba(26,61,204,.4)` is the literal this guards
# against.
COLOR_FUNC_LITERAL_RE = re.compile(r"(?:rgba?|hsla?)\(\s*\d[^)]*\)")
# The full CSS Color Module Level 4 named-color list (148 keywords), minus `transparent` and
# `currentcolor`, which are allowed. Matched with a hyphen-aware boundary on both sides so it
# never fires inside a class name (`badge-green`, `dot-red`), a property name (`white-space`),
# or mid-word (`instant`, `constant`) — only a standalone color keyword, wherever it appears:
# `border: 1px solid white`, a `linear-gradient(...)` stop, or an SVG `fill="white"`. This is
# deliberately a "reject everything that looks like a raw color" list rather than a "require a
# colon right before it" pattern: the latter is what let `border:1px solid white` and gradient
# stops slip past an earlier, narrower version of this same check.
_CSS_NAMED_COLORS = frozenset(
    """aliceblue antiquewhite aqua aquamarine azure beige bisque black blanchedalmond blue
blueviolet brown burlywood cadetblue chartreuse chocolate coral cornflowerblue cornsilk crimson
cyan darkblue darkcyan darkgoldenrod darkgray darkgreen darkgrey darkkhaki darkmagenta
darkolivegreen darkorange darkorchid darkred darksalmon darkseagreen darkslateblue darkslategray
darkslategrey darkturquoise darkviolet deeppink deepskyblue dimgray dimgrey dodgerblue firebrick
floralwhite forestgreen fuchsia gainsboro ghostwhite gold goldenrod gray grey green greenyellow
honeydew hotpink indianred indigo ivory khaki lavender lavenderblush lawngreen lemonchiffon
lightblue lightcoral lightcyan lightgoldenrodyellow lightgray lightgreen lightgrey lightpink
lightsalmon lightseagreen lightskyblue lightslategray lightslategrey lightsteelblue lightyellow
lime limegreen linen magenta maroon mediumaquamarine mediumblue mediumorchid mediumpurple
mediumseagreen mediumslateblue mediumspringgreen mediumturquoise mediumvioletred midnightblue
mintcream mistyrose moccasin navajowhite navy oldlace olive olivedrab orange orangered orchid
palegoldenrod palegreen paleturquoise palevioletred papayawhip peachpuff peru pink plum
powderblue purple rebeccapurple red rosybrown royalblue saddlebrown salmon sandybrown seagreen
seashell sienna silver skyblue slateblue slategray slategrey snow springgreen steelblue tan teal
thistle tomato turquoise violet wheat white whitesmoke yellow yellowgreen""".split()
)
NAMED_COLOR_LITERAL_RE = re.compile(
    r"(?<![\w-])(?:" + "|".join(sorted(_CSS_NAMED_COLORS, key=len, reverse=True)) + r")(?![\w-])",
    re.IGNORECASE,
)
COLOR_LITERAL_RE = re.compile(f"{HEX_RE.pattern}|{COLOR_FUNC_LITERAL_RE.pattern}|{NAMED_COLOR_LITERAL_RE.pattern}")
VAR_USE_RE = re.compile(r"var\(--([a-zA-Z0-9-]+)\)")
TOKEN_DECL_RE = re.compile(r"--([a-zA-Z0-9-]+):")
TOKEN_VALUE_RE = re.compile(r"--([a-zA-Z0-9-]+):\s*(#[0-9A-Fa-f]{6}|#[0-9A-Fa-f]{3})\b")

TERMINAL_HEX_EXCEPTIONS = {"#7EC87E", "#F87171", "#FCD34D"}

# Every `var(--on-br)` use has to be manually confirmed to render on top of a --br-colored
# surface (a button fill, an active toggle track, or the logo gradient) — that pairing is the
# only thing that makes "on-br" text/icon color legible, and --on-br is #FFFFFF in every theme
# block, so a wrong pairing (text color identical to its own background, like `.logo-text`
# once was: --on-br on the sidebar surface --s, not on --br) passes every other test in this
# file silently, in every theme, because the color literally never changes to trip a contrast
# check. A whitelist by exact snippet, reviewed by hand, closes it the same way
# TERMINAL_HEX_EXCEPTIONS closes the terminal's exception: any new use has to be added here
# explicitly, with the surface it sits on written out for the next reviewer.
ON_BR_USAGES = {
    ".btn-primary { background: var(--br); color: var(--on-br); }": "primary button text, fill is --br",
    "input:checked ~ .toggle-track::before { transform: translateX(18px); background: var(--on-br); }": (
        "checked toggle knob, sits on the track, which is --br once checked"
    ),
    '<span v-html="I.rocket" style="width:16px;height:16px;color:var(--on-br);"></span>': (
        "logo rocket icon, .logo-icon background gradient starts at --br"
    ),
}

# Same shape of bug as --on-br: --term-t is the one text color confirmed legible on --term-b in
# every theme (identical value in all three blocks by design, per RF3's terminal exception), so
# any other token used as text on an inline background:var(--term-b) risks failing contrast in
# at least one theme without ever changing value to trip a test — exactly how --ok, --lk and
# --su each slipped through against --term-b in light mode (T2/T3) before being switched to
# --term-t. Unlike --on-br this doesn't get enumerated by hand: every current use follows the
# same inline `style="...background:var(--term-b)...color:var(--x)..."` shape, so the surface
# and the color are checked together wherever they occur, with no whitelist to maintain.
INLINE_STYLE_RE = re.compile(r'style="([^"]*)"')

# Matches one tag's opening `<name ...>`, treating a whole quoted attribute value (which
# may itself contain a stray `>` from a JS expression like `running>0`) as a single unit
# so it can't be mistaken for the tag's real closing bracket. re.S lets the attribute list
# span multiple lines, since `@click` is often on a line of its own.
TAG_OPEN_RE = re.compile(r"<(\w+)\b((?:\"[^\"]*\"|'[^']*'|[^\">])*)>", re.S)
NON_INTERACTIVE_CLICK_TAGS = {"div", "span", "a"}

# i18n (T4). `L = { es: {...}, en: {...} }` is the whole dictionary — no vue-i18n, no build step,
# per RNF2. `TRANSLATION_CALL_RE` matches both `$t('key'` (used inside `template:` strings) and the
# bare `t('key'` used from plain JS (the nav array and `statusLabel()`, built outside the render
# context where `$t` — a globalProperties method — is not in scope, but the module-level `t()`
# function it wraps is).
LANG_DICT_RE = re.compile(r"const L = \{\n  es: \{(.*?)\n  \},\n  en: \{(.*?)\n  \},\n\}", re.S)
# Requires the backtick right after the colon, so a continuation line of a multi-line value
# (e.g. one starting with "Nota:"/"Note:") can never be mistaken for a new key — that line has
# no backtick of its own right after its colon (T4 review, M2).
DICT_KEY_RE = re.compile(r"^\s*([a-zA-Z0-9_]+):\s*`", re.M)
# Every `key: `value`` pair, key -> value, used to compare interpolation placeholders per key
# (see test_i18n_interpolation_placeholders_match_call_sites). Non-greedy is safe here because,
# same as DICT_KEY_RE, no dictionary value contains a literal backtick.
DICT_ENTRY_RE = re.compile(r"([a-zA-Z0-9_]+):\s*`(.*?)`,", re.S)
TRANSLATION_CALL_RE = re.compile(r"(?<!\w)\$?t\('([a-zA-Z0-9_]+)'")
# A call site that also passes an interpolation object: `$t('key', {a: x, b: y})`.
TRANSLATION_CALL_WITH_VARS_RE = re.compile(r"(?<!\w)\$?t\('([a-zA-Z0-9_]+)',\s*\{([^}]*)\}")
INTERP_PLACEHOLDER_RE = re.compile(r"\{([a-zA-Z0-9_]+)\}")
# `(?:\\.|[^`\\])*` instead of the naive `.*?`: a template that ever needs an escaped backtick
# (`` \` ``) no longer truncates the capture there and silently stops auditing the rest of that
# component (T4 review, M3). JS template literals can't contain an unescaped backtick anyway, so
# this is exact, not just "less wrong".
TEMPLATE_LITERAL_RE = re.compile(r"template:\s*`((?:\\.|[^`\\])*)`", re.S)
INNER_TAG_RE = re.compile(r"<(?:\"[^\"]*\"|'[^']*'|[^>])*>", re.S)
MUSTACHE_RE = re.compile(r"\{\{.*?\}\}", re.S)
HTML_COMMENT_RE = re.compile(r"<!--.*?-->", re.S)
HTML_ENTITY_RE = re.compile(r"&[a-zA-Z]+;")
# `alt` added per T4 review M14 — no `<img>` uses it today, but the other three attributes were
# the only ones audited, so a future `alt=` (or any other static-text attribute) would have
# slipped through unnoticed.
STATIC_TEXT_ATTR_RE = re.compile(r'(?<![:\w])(placeholder|title|aria-label|alt)="([^"]*)"')
WORD_RE = re.compile(r"[A-Za-zÀ-ÖØ-öø-ÿ]{2,}")
# A handful of `placeholder="..."` values are example data, not interface text: a sample URL, a
# domain, an email, or a bare version/port number. They don't need `$t(...)` because there's
# nothing to translate — "github.com" isn't English or Spanish. Anything with a space, or that
# doesn't fully match one of these shapes, still goes through the phrase-level check below.
EXAMPLE_VALUE_RE = re.compile(r"^(https?://\S+|[\w.-]+@[\w.-]+\.\w+|[\w-]+(?:\.[\w-]+)+|\d+(?:\.\d+)?)$")

# Every whole chunk of text that is allowed to survive outside `$t(...)`/mustache interpolation in
# a template, because RF8 explicitly excludes it from translation: product/tool proper nouns, and
# literal `rkd`/`docker`/`gitman` commands or filesystem paths shown as an example. This used to be
# a set of individual words (`ALLOWED_LITERAL_WORDS`), which let any recombination of those words
# survive as a sentence of its own (`rkd up to deploy web` passed, T4 review B2) — comparing the
# *entire* stripped chunk against this list closes that. Derived by hand from every chunk that
# actually survives stripping today (see the two tests below); a new literal chunk introduced in
# either language will not equal any entry here and fails the test, forcing it through `$t(...)`.
ALLOWED_LITERAL_PHRASES = {
    "$ rkd init",
    "$ rkd instance init",
    "$ rkd scaffold",
    "Community",
    "Enterprise —",
    "Gitman",
    "Mailpit",
    "Odoo",
    "Odoo:",
    "PG",
    "RKD",
    "Rocketdoo",
    "SMTP",
    "Traefik",
    "cd /path/to/project",
    "docker",
    "external_addons/",
    "gitman update",
    "native",
    "rkd build --rebuild",
    "rkd deploy init",
    "rkd deploy list-modules",
    "rkd deploy run -t prod",
    "rkd docker restart web",
    "rkd down",
    "rkd gui",
    "rkd info",
    "rkd init",
    "rkd instance deploy --env stage",
    "rkd instance init",
    "rkd logs web -f",
    "rkd mail on/off",
    "rkd pack",
    "rkd restart",
    "rkd scaffold",
    "rkd status",
    "rkd traefik on/off",
    "rkd unpack",
    "rkd up -d",
    "rkd-shared.json",
    "token",
}

# Sinks where interface text is composed from plain JS, outside any `template:` string, and so
# invisible to the two tests above by construction — the exact gap that let 48 `notify()` calls
# (plus `confirm()`, `output.value`, and the two WebSocket components' own connection messages)
# stay in English under a Spanish UI (T4 review B1/B2). `notify(`/`confirm(`/`alert(` are function
# calls; `lines.value.push(` is the one non-object `.push()` call in the file — every other
# `.push()` call site pushes a variable, a spread, or an object, never a literal (verified by hand;
# see the review). `output.value =` is a plain assignment, not a call.
SINK_CALL_RE = re.compile(r"\b(?:notify|confirm|alert|ask)\(|lines\.value\.push\(")
OUTPUT_VALUE_RE = re.compile(r"output\.value\s*=\s*([^;\n]*)")
# A generic net for any other text-returning helper following the same shape as `updateReason()`
# (three `return '...'` sentences that predate this sink list). Restricted to literals containing
# a space so it never trips on the file's many single-token `return 'running'` / `return
# 'badge-green'` style enum helpers (`cstatus`, `dotClass`, `statusBadgeClass`, `lineClass`...),
# none of which are user-facing text — RF8 doesn't reach them and none of them contain a space.
GENERIC_RETURN_LITERAL_RE = re.compile(r"return\s+('(?:\\.|[^'\\])*'|\"(?:\\.|[^\"\\])*\"|`(?:\\.|[^`\\])*`)")
LITERAL_RE = re.compile(r"'(?:\\.|[^'\\])*'|\"(?:\\.|[^\"\\])*\"|`(?:\\.|[^`\\])*`", re.S)
INTERPOLATION_SPAN_RE = re.compile(r"\$\{.*?\}", re.S)
# The only literal words `notify()`'s own `type` parameter ever takes — enum values, not text.
NOTIFY_TYPE_WORDS = {"ok", "err"}

# Text/icons rendered directly on a surface: body/secondary/tertiary text over the page and
# over cards, links over both, button text over the brand button, and the semantic/status
# tokens over the card surface where they render as plain text (not badge text — see
# TINTED_CONTRAST_PAIRS for that). WCAG 2.1 requires 4.5:1 for this kind of normal-size text in
# both themes.
#
# The terminal is excluded on purpose: `.log-term`/`.log-err`/`.log-warn` keep the literal hex
# colors from TERMINAL_HEX_EXCEPTIONS (RF3's own carve-out), and `.code-block` plus every
# `<code>` snippet on the Help page render `--term-t` on `--term-b`, a pair that is identical in
# both themes by construction, so there is nothing theme-dependent left to audit there.
CONTRAST_PAIRS = [
    ("tx", "b", 4.5),
    ("tx", "s", 4.5),
    ("mu", "b", 4.5),
    ("mu", "s", 4.5),
    ("su", "b", 4.5),
    ("su", "s", 4.5),
    ("lk", "b", 4.5),
    ("lk", "s", 4.5),
    ("on-br", "br", 4.5),
    ("ok", "s", 4.5),
    ("wn", "s", 4.5),
    ("er", "s", 4.5),
    ("gy", "s", 4.5),
    ("pu", "s", 4.5),
]

# Badge/pill text: (fg_token, tint_token, alpha, surface_token, threshold). The tint is what
# `.badge-*` actually paints, `rgba(var(--tint-rgb), alpha)`, composited over the surface — this
# is the badge's real background, not the plain surface. tint_token differs from fg_token only
# for badge-blue/v3-badge, whose fill is `--br-rgb` (the brand fill) even though the text
# renders in `--lk` (identical to --br in the light theme, not in the dark one).
TINTED_CONTRAST_PAIRS = [
    ("ok", "ok", 0.18, "s", 4.5),  # .badge-green
    ("wn", "wn", 0.18, "s", 4.5),  # .badge-yellow
    ("er", "er", 0.18, "s", 4.5),  # .badge-red
    ("pu", "pu", 0.22, "s", 4.5),  # .badge-purple
    ("gy", "gy", 0.18, "s", 4.5),  # .badge-gray
    ("lk", "br", 0.22, "s", 4.5),  # .badge-blue
    ("lk", "br", 0.30, "s", 4.5),  # .v3-badge
]

# WCAG 1.4.11 non-text contrast: "visual information required to identify user interface
# components and states". --ln2 is T1's control-border token; these are the cases where the
# border (or, for the switch's off state, the fill itself) is the *only* thing that identifies
# the control — `.input` and `.btn-ghost` sit on the exact same surface as their container, and
# an unchecked switch has no border at all. Plain card/table dividers (--ln) are not the sole
# way to identify a component, so WCAG 1.4.11 does not reach them.
BORDER_CONTRAST_PAIRS = [
    ("ln2", "s", 3.0),
]


def _shell():
    return INDEX_HTML.read_text()


def _css():
    return (STATIC / "app.css").read_text()


def _dict():
    return (STATIC / "i18n.js").read_text()


def _js():
    return (STATIC / "app.js").read_text()


def _script():
    return _dict() + "\n" + _js()


def _text():
    return "\n".join((_shell(), _css(), _script()))


def _root_light_match(style):
    match = re.search(r":root\s*\{(.*?)\n\}", style, re.S)
    assert match, "expected a top-level :root block declaring the light palette"
    return match


def _media_dark_match(style):
    match = re.search(
        r"@media\s*\(prefers-color-scheme:\s*dark\)\s*\{\s*"
        r':root:not\(\[data-theme="light"\]\)\s*\{(.*?)\n\s*\}\n\}',
        style,
        re.S,
    )
    assert match, 'expected @media (prefers-color-scheme: dark) { :root:not([data-theme="light"]) { ... } }'
    return match


def _attr_dark_match(style):
    match = re.search(r':root\[data-theme="dark"\]\s*\{(.*?)\n\}', style, re.S)
    assert match, 'expected a :root[data-theme="dark"] block'
    return match


def _tokens(block_text):
    return set(TOKEN_DECL_RE.findall(block_text))


def _token_values(block_text):
    return dict(TOKEN_VALUE_RE.findall(block_text))


def _theme_blocks(style):
    """Token values for the three theme blocks, keyed by a human-readable label."""
    return {
        ":root (light)": _token_values(_root_light_match(style).group(1)),
        "@media prefers-color-scheme: dark": _token_values(_media_dark_match(style).group(1)),
        ':root[data-theme="dark"]': _token_values(_attr_dark_match(style).group(1)),
    }


def _style_outside_theme_blocks():
    """The stylesheet and the rest of the files, with the three theme blocks removed."""
    style = _css()

    theme_spans = sorted(
        (
            _root_light_match(style).span(),
            _media_dark_match(style).span(),
            _attr_dark_match(style).span(),
        ),
        reverse=True,
    )
    style_outside_themes = style
    for start, end in theme_spans:
        style_outside_themes = style_outside_themes[:start] + style_outside_themes[end:]

    return style_outside_themes, "\n".join((_shell(), _script()))


def _hex_to_rgb(hexval):
    hexval = hexval.lstrip("#")
    if len(hexval) == 3:
        hexval = "".join(c * 2 for c in hexval)
    return tuple(int(hexval[i : i + 2], 16) for i in (0, 2, 4))


def _blend(fg_hex, alpha, bg_hex):
    """`fg_hex` at `alpha` opacity composited over the opaque `bg_hex`, as the browser paints it."""
    fg = _hex_to_rgb(fg_hex)
    bg = _hex_to_rgb(bg_hex)
    blended = (fg[i] * alpha + bg[i] * (1 - alpha) for i in range(3))
    return "#" + "".join(f"{round(c):02X}" for c in blended)


def _relative_luminance(hexval):
    r, g, b = _hex_to_rgb(hexval)

    def channel(c):
        c /= 255
        return c / 12.92 if c <= 0.03928 else ((c + 0.055) / 1.055) ** 2.4

    return 0.2126 * channel(r) + 0.7152 * channel(g) + 0.0722 * channel(b)


def _contrast_ratio(hex_a, hex_b):
    luminance_a = _relative_luminance(hex_a)
    luminance_b = _relative_luminance(hex_b)
    lighter, darker = max(luminance_a, luminance_b), min(luminance_a, luminance_b)
    return (lighter + 0.05) / (darker + 0.05)


def test_every_used_token_is_declared_in_root():
    text = _text()
    style = _css()
    declared = _tokens(_root_light_match(style).group(1))
    used = set(VAR_USE_RE.findall(text))
    missing = used - declared
    assert not missing, f"var(--x) used but never declared in :root: {sorted(missing)}"


def test_theme_blocks_declare_the_same_token_set():
    style = _css()
    light = _tokens(_root_light_match(style).group(1))
    media_dark = _tokens(_media_dark_match(style).group(1))
    attr_dark = _tokens(_attr_dark_match(style).group(1))
    assert light, "light :root declared no tokens"
    assert light == media_dark, "media dark block drifted from :root's token set"
    assert light == attr_dark, "[data-theme=dark] block drifted from :root's token set"


def test_no_color_literals_outside_the_three_theme_blocks():
    style_outside_themes, outside_style_tag = _style_outside_theme_blocks()
    haystack = style_outside_themes + outside_style_tag

    found = set(COLOR_LITERAL_RE.findall(haystack))
    unexpected = found - TERMINAL_HEX_EXCEPTIONS
    assert not unexpected, (
        f"color literals (hex, rgba/rgb/hsl/hsla with numeric arguments, or a CSS named color) "
        f"found outside the theme blocks and the terminal exceptions: {sorted(unexpected)}"
    )


def test_terminal_hex_exceptions_are_only_the_log_level_colors():
    style_outside_themes, outside_style_tag = _style_outside_theme_blocks()
    haystack = style_outside_themes + outside_style_tag

    failures = []
    for hexval in TERMINAL_HEX_EXCEPTIONS:
        total = haystack.count(hexval)
        within_selectors = len(re.findall(rf"\.log-(?:term|err|warn)\s*\{{[^}}]*{re.escape(hexval)}", style_outside_themes))
        if total != within_selectors:
            failures.append(
                f"{hexval} appears {total} time(s) total but only {within_selectors} inside "
                ".log-term/.log-err/.log-warn — it is used somewhere else too"
            )
    assert not failures, "\n".join(failures)


def test_contrast_pairs_meet_wcag_thresholds():
    style = _css()
    failures = []
    for block_name, values in _theme_blocks(style).items():
        for fg, bg, threshold in CONTRAST_PAIRS:
            ratio = _contrast_ratio(values[fg], values[bg])
            if ratio < threshold:
                failures.append(
                    f"{block_name}: --{fg} ({values[fg]}) on --{bg} ({values[bg]}) = {ratio:.2f}:1, needs {threshold}:1"
                )
    assert not failures, "\n".join(failures)


def test_tinted_badge_pairs_meet_wcag_thresholds():
    style = _css()
    failures = []
    for block_name, values in _theme_blocks(style).items():
        for fg, tint, alpha, surface, threshold in TINTED_CONTRAST_PAIRS:
            effective_bg = _blend(values[tint], alpha, values[surface])
            ratio = _contrast_ratio(values[fg], effective_bg)
            if ratio < threshold:
                failures.append(
                    f"{block_name}: --{fg} on {alpha:.0%} --{tint} over --{surface} "
                    f"({effective_bg}) = {ratio:.2f}:1, needs {threshold}:1"
                )
    assert not failures, "\n".join(failures)


def test_border_pairs_meet_wcag_non_text_threshold():
    style = _css()
    failures = []
    for block_name, values in _theme_blocks(style).items():
        for fg, bg, threshold in BORDER_CONTRAST_PAIRS:
            ratio = _contrast_ratio(values[fg], values[bg])
            if ratio < threshold:
                failures.append(
                    f"{block_name}: --{fg} ({values[fg]}) on --{bg} ({values[bg]}) = {ratio:.2f}:1, needs {threshold}:1"
                )
    assert not failures, "\n".join(failures)


def test_on_br_usages_are_all_confirmed_to_sit_on_br():
    text = _text()
    total = text.count("var(--on-br)")
    accounted = 0
    for snippet, surface in ON_BR_USAGES.items():
        count = text.count(snippet)
        assert count, f"reviewed --on-br usage disappeared or changed shape ({surface}): {snippet!r}"
        accounted += count
    assert accounted == total, (
        f"found {total} var(--on-br) uses but only {accounted} are in the reviewed whitelist; "
        "a new --on-br use was added without confirming it renders on a --br surface — add it "
        "to ON_BR_USAGES with the surface it sits on, or use --tx/--lk if it doesn't sit on --br"
    )


def test_no_other_text_color_shares_an_inline_term_b_background():
    text = _text()
    violations = []
    for match in INLINE_STYLE_RE.finditer(text):
        declaration = match.group(1).replace(" ", "")
        if "background:var(--term-b)" not in declaration:
            continue
        colors = set(re.findall(r"color:var\(--([a-zA-Z0-9-]+)\)", declaration))
        bad = colors - {"term-t"}
        if bad:
            line_no = text[: match.start()].count("\n") + 1
            violations.append(f"line {line_no}: color(s) {sorted(bad)} on the same background:var(--term-b)")
    assert not violations, "text color other than --term-t found on an inline background:var(--term-b):\n" + "\n".join(
        violations
    )


def test_click_handlers_only_on_natively_interactive_tags():
    script = _script()
    violations = []
    for match in TAG_OPEN_RE.finditer(script):
        tag, attrs = match.group(1), match.group(2)
        if tag not in NON_INTERACTIVE_CLICK_TAGS or "@click" not in attrs:
            continue
        if tag == "a" and re.search(r"\bhref\s*=", attrs):
            continue
        line_no = script[: match.start()].count("\n") + 1
        violations.append(f"line {line_no}: <{tag} {attrs.strip()[:60]!r}...>")
    assert not violations, (
        "elements wired to @click must be natively focusable (<button> or <a href>), "
        "otherwise :focus-visible never triggers and the keyboard can't reach them:\n" + "\n".join(violations)
    )


def _lang_dicts(text):
    match = LANG_DICT_RE.search(text)
    assert match, "expected `const L = { es: {...}, en: {...} }` in i18n.js"
    return {"es": match.group(1), "en": match.group(2)}


def _dict_keys(block_text):
    return set(DICT_KEY_RE.findall(block_text))


def test_i18n_dictionaries_have_matching_keys():
    dicts = _lang_dicts(_dict())
    es_keys, en_keys = _dict_keys(dicts["es"]), _dict_keys(dicts["en"])
    assert es_keys, "L.es declared no keys"
    assert es_keys == en_keys, (
        f"L.es and L.en have different keys — only in es: {sorted(es_keys - en_keys)}, only in en: {sorted(en_keys - es_keys)}"
    )


def test_i18n_no_unused_or_undeclared_translation_keys():
    text = _text()
    script = _script()
    declared = _dict_keys(_lang_dicts(text)["en"])
    used = set(TRANSLATION_CALL_RE.findall(script))
    assert not (used - declared), f"$t()/t() called with a key never declared in L: {sorted(used - declared)}"
    assert not (declared - used), f"declared in L but never called with $t()/t(): {sorted(declared - used)}"


def _templates(text):
    script = _script()
    templates = TEMPLATE_LITERAL_RE.findall(script)
    assert len(templates) >= 10, "expected one `template: `...`` string per component"
    return templates


def test_i18n_no_static_text_attributes_outside_whitelist():
    """`placeholder`/`title`/`aria-label`/`alt` bound as plain strings (not `:placeholder=...`)
    have to be either `$t(...)` already, a literal example value (URL, port, domain, email) with
    no translatable word in it, or an exact match in `ALLOWED_LITERAL_PHRASES` — never a
    hardcoded instruction or label, and never salvaged by whitelisting one of its words on its
    own (T4 review B2: a value is checked whole, not word by word)."""
    violations = []
    for tpl in _templates(_text()):
        for match in STATIC_TEXT_ATTR_RE.finditer(tpl):
            attr, value = match.group(1), match.group(2)
            if EXAMPLE_VALUE_RE.match(value):
                continue
            if not WORD_RE.search(value):
                continue
            if value in ALLOWED_LITERAL_PHRASES:
                continue
            violations.append(f'{attr}="{value}" (not $t(...) and not in ALLOWED_LITERAL_PHRASES)')
    assert not violations, "static text attribute(s) with untranslated content:\n" + "\n".join(violations)


# Splits a template on every tag, `{{ }}` interpolation, HTML comment and entity, keeping the
# text in between as a list of separate chunks (rather than collapsing them all to blank spaces
# and re-tokenizing into a word soup, which is what let unrelated words from different chunks
# recombine into a sentence that was never actually written anywhere, like "rkd up to deploy web"
# — T4 review B2).
TEMPLATE_CHUNK_SPLIT_RE = re.compile(
    "(?:" + "|".join([HTML_COMMENT_RE.pattern, MUSTACHE_RE.pattern, INNER_TAG_RE.pattern, HTML_ENTITY_RE.pattern]) + ")",
    re.S,
)


def test_i18n_no_untranslated_text_between_tags():
    """Every chunk of text left after stripping tags/interpolation/comments/entities out of a
    template has to be either empty, free of any translatable word (pure punctuation), or an
    *exact* match in `ALLOWED_LITERAL_PHRASES` — compared as the whole chunk, not word by word.
    Anything else is interface text that was never routed through `$t(...)` — the RF7 gap this
    task exists to close.
    """
    violations = []
    for tpl in _templates(_text()):
        for chunk in TEMPLATE_CHUNK_SPLIT_RE.split(tpl):
            collapsed = re.sub(r"\s+", " ", chunk).strip()
            if not collapsed or not WORD_RE.search(collapsed):
                continue
            if collapsed in ALLOWED_LITERAL_PHRASES:
                continue
            violations.append(f"{collapsed!r} not in ALLOWED_LITERAL_PHRASES")
    assert not violations, (
        "untranslated text found between tags (add $t(...) for it, or extend "
        "ALLOWED_LITERAL_PHRASES with a justification if RF8 exempts it):\n" + "\n".join(violations)
    )


def _balanced_span(code, open_idx, open_ch, close_ch):
    """The substring strictly between the `open_ch` at `open_idx` and its matching `close_ch`,
    tracking string/template-literal state so a stray bracket inside a literal (including
    `${...}` inside a backtick) never miscounts as one of the span's own brackets. Shared by
    `_balanced_call_args` (parens, around a call's arguments) and `_balanced_brace_block`
    (braces, around an object literal or a `const X = { ... }` component body)."""
    depth = 0
    i = open_idx
    in_str = None
    template_expr_depth = 0
    n = len(code)
    while i < n:
        c = code[i]
        if in_str:
            if c == "\\":
                i += 2
                continue
            if in_str == "`" and c == "$" and i + 1 < n and code[i + 1] == "{":
                template_expr_depth += 1
                i += 2
                continue
            if in_str == "`" and template_expr_depth > 0:
                if c == "{":
                    template_expr_depth += 1
                elif c == "}":
                    template_expr_depth -= 1
                i += 1
                continue
            if c == in_str:
                in_str = None
            i += 1
            continue
        if c in "'\"`":
            in_str = c
            i += 1
            continue
        if c == open_ch:
            depth += 1
        elif c == close_ch:
            depth -= 1
            if depth == 0:
                return code[open_idx + 1 : i]
        i += 1
    raise ValueError(f"unbalanced {open_ch!r}/{close_ch!r}")


def _balanced_call_args(code, open_paren_idx):
    """The substring strictly between the `(` at `open_paren_idx` and its matching `)`."""
    return _balanced_span(code, open_paren_idx, "(", ")")


def _balanced_brace_block(code, open_brace_idx):
    """The substring strictly between the `{` at `open_brace_idx` and its matching `}`."""
    return _balanced_span(code, open_brace_idx, "{", "}")


def _untranslated_words_in_literal(raw_literal, extra_allowed=frozenset()):
    inner = INTERPOLATION_SPAN_RE.sub(" ", raw_literal[1:-1])
    words = set(WORD_RE.findall(inner))
    return words - ALLOWED_LITERAL_PHRASES_WORDS - extra_allowed


# The phrase whitelist above is for whole template chunks; a literal passed to notify()/etc. is
# free-form JS, not a stripped template chunk, so it's checked at the word level instead (a
# `'Failed'` fallback is one word and still has to be caught). Built once from the same source of
# truth so the two mechanisms cannot silently diverge.
ALLOWED_LITERAL_PHRASES_WORDS = {word for phrase in ALLOWED_LITERAL_PHRASES for word in WORD_RE.findall(phrase)}


def _script_without_templates_and_dict(text):
    script = _script()
    script = LANG_DICT_RE.sub(" ", script)
    script = TEMPLATE_LITERAL_RE.sub(" ", script)
    return script


def test_i18n_no_untranslated_text_in_script_sinks():
    """`notify()`/`confirm()`/`alert()`/`output.value = ...`/the log viewers' own connection
    messages compose interface text from plain JS, outside any `template:` string — invisible to
    the two tests above by construction. This is the scope gap that let 48 `notify()` calls, the
    only destructive `confirm()` in the GUI, and 3 WebSocket status messages stay in English under
    a Spanish UI (T4 review B1/B2). `r.error`/`r.stderr`/`e.message` are exempt by RF8 (they carry
    real system/backend output) and are never literals, so they never reach this check.

    A sink's arguments legitimately contain a *translation key* literal too — `notify(t('failed'))`
    — which is not display text and must not be flagged; `declared_keys` is how those are told
    apart from a stray hardcoded message.
    """
    text = _text()
    declared_keys = _dict_keys(_lang_dicts(text)["en"])
    script = _script_without_templates_and_dict(text)
    violations = []

    for match in SINK_CALL_RE.finditer(script):
        open_idx = match.end() - 1
        args = _balanced_call_args(script, open_idx)
        for lit in LITERAL_RE.finditer(args):
            raw = lit.group(0)
            if raw[1:-1] in declared_keys:
                continue
            bad = _untranslated_words_in_literal(raw, NOTIFY_TYPE_WORDS)
            if bad:
                line = script[: match.start()].count("\n") + 1
                violations.append(f"line {line}: {raw[:70]!r} (untranslated word(s): {sorted(bad)})")

    for match in OUTPUT_VALUE_RE.finditer(script):
        for lit in LITERAL_RE.finditer(match.group(1)):
            raw = lit.group(0)
            if raw[1:-1] in declared_keys:
                continue
            bad = _untranslated_words_in_literal(raw)
            if bad:
                line = script[: match.start()].count("\n") + 1
                violations.append(f"line {line}: output.value = {raw[:70]!r} (untranslated word(s): {sorted(bad)})")

    for match in GENERIC_RETURN_LITERAL_RE.finditer(script):
        raw = match.group(1)
        inner = INTERPOLATION_SPAN_RE.sub(" ", raw[1:-1])
        if " " not in inner:
            continue  # single-token enum return (`return 'running'`, `return 'badge-green'`...)
        bad = _untranslated_words_in_literal(raw)
        if bad:
            line = script[: match.start()].count("\n") + 1
            violations.append(f"line {line}: return {raw[:70]!r} (untranslated word(s): {sorted(bad)})")

    assert not violations, "untranslated text found outside template strings (route it through t(...)):\n" + "\n".join(
        violations
    )


def test_i18n_interpolation_placeholders_match_call_sites():
    """For every key with a `{var}` placeholder: `es` and `en` must declare the exact same set of
    placeholders, and every call site passing an interpolation object must pass exactly that set —
    nothing more, nothing less. Nothing else catches a `{count}`/`{total}` mismatch between the two
    languages, or a call site passing the wrong variable name: `t()` doesn't substitute a missing
    placeholder, it just leaves the literal `{count}` on screen (T4 review I3)."""
    text = _text()
    script = _script()
    dicts = _lang_dicts(text)
    es_entries = dict(DICT_ENTRY_RE.findall(dicts["es"]))
    en_entries = dict(DICT_ENTRY_RE.findall(dicts["en"]))

    call_site_vars = {}
    for match in TRANSLATION_CALL_WITH_VARS_RE.finditer(script):
        key, vars_blob = match.group(1), match.group(2)
        names = frozenset(re.findall(r"([a-zA-Z0-9_]+)\s*:", vars_blob))
        call_site_vars.setdefault(key, []).append(names)

    failures = []
    for key in sorted(set(es_entries) | set(en_entries) | set(call_site_vars)):
        es_placeholders = frozenset(INTERP_PLACEHOLDER_RE.findall(es_entries.get(key, "")))
        en_placeholders = frozenset(INTERP_PLACEHOLDER_RE.findall(en_entries.get(key, "")))
        if es_placeholders != en_placeholders:
            failures.append(f"{key}: es placeholders {sorted(es_placeholders)} != en placeholders {sorted(en_placeholders)}")
            continue
        call_sites = call_site_vars.get(key, [])
        if es_placeholders and not call_sites:
            failures.append(f"{key}: declares placeholders {sorted(es_placeholders)} but no call site passes vars")
        for names in call_sites:
            if names != es_placeholders:
                failures.append(f"{key}: call site passes {sorted(names)}, dict declares {sorted(es_placeholders)}")
    assert not failures, "\n".join(failures)


LANG_ATTR_SYNC_RE = re.compile(r"document\.documentElement\.lang\s*=\s*(?:lang\.value|value)\b")
LANG_WATCH_RE = re.compile(r"watch\(lang,\s*\([^)]*\)\s*=>\s*\{(.*?)\}\)", re.S)


def test_document_lang_attribute_follows_selected_language():
    """`<html lang>` has to track the chosen interface language on first paint and on every
    change via `toggleLang()`, or a screen reader keeps applying the wrong language's
    pronunciation rules to translated text. `document.documentElement.lang` must be set once at
    `lang` ref creation and again inside the `watch(lang, ...)` callback that already persists
    the choice to `localStorage`."""
    script = _script()
    assert len(LANG_ATTR_SYNC_RE.findall(script)) >= 2, (
        "expected document.documentElement.lang to be assigned both at init and inside the `lang` watcher"
    )
    watch_match = LANG_WATCH_RE.search(script)
    assert watch_match, "expected a `watch(lang, (value) => { ... })` callback"
    assert LANG_ATTR_SYNC_RE.search(watch_match.group(1)), (
        "the `lang` watcher must update document.documentElement.lang, not just localStorage"
    )


# I2 (T5 review): T5 introduced a component (`ServiceTable`) shared by two screens, and neither
# of the two gaps below was caught by any existing invariant — removing `Dashboard`'s dead
# `openOdoo` key, or shrinking `ServiceTable`'s `colspan` to the wrong number, both left every
# other test green.
RETURN_OBJECT_RE = re.compile(r"\breturn\s*\{")


def _setup_return_keys_per_template(script):
    """For each `template:` literal, the keys of the `return {...}` object that immediately
    precedes it — found positionally rather than by matching each component by name, because
    every component in this file is shaped `setup() { ... return {...} }, template: \\`...\\``
    with nothing else in between, so the last `return {` before a given `template:` always
    belongs to that same component. Yields `(template_body, [key, ...])` per component; a plain
    identifier (`proj`) and an aliased one (`busy: projBusy`) both contribute their *key*
    (`proj`, `busy`) — the key is what the template actually references, never the alias."""
    results = []
    search_start = 0
    for match in TEMPLATE_LITERAL_RE.finditer(script):
        segment = script[search_start : match.start()]
        return_matches = list(RETURN_OBJECT_RE.finditer(segment))
        if return_matches:
            open_idx = return_matches[-1].end() - 1
            obj_body = _balanced_brace_block(segment, open_idx)
            keys = []
            for entry in _split_top_level(obj_body, ","):
                key = entry.strip().split(":", 1)[0].strip()
                if re.fullmatch(r"[a-zA-Z_$][\w$]*", key):
                    keys.append(key)
            results.append((match.group(1), keys))
        search_start = match.end()
    return results


def _split_top_level(text, sep):
    """`text.split(sep)`, but a `sep` inside a bracketed sub-expression or a string/template
    literal doesn't count — the same nesting a real parser would respect, needed because a
    returned value can itself be a call like `t('key', {a, b})`."""
    parts, current, depth, in_str = [], [], 0, None
    i, n = 0, len(text)
    while i < n:
        c = text[i]
        if in_str:
            current.append(c)
            if c == "\\" and i + 1 < n:
                i += 1
                current.append(text[i])
            elif c == in_str:
                in_str = None
            i += 1
            continue
        if c in "'\"`":
            in_str = c
        elif c in "{[(":
            depth += 1
        elif c in "}])":
            depth -= 1
        if c == sep and depth == 0:
            parts.append("".join(current))
            current = []
            i += 1
            continue
        current.append(c)
        i += 1
    parts.append("".join(current))
    return parts


def test_setup_return_keys_are_all_used_in_their_own_template():
    script = _script()
    violations = []
    for template_body, keys in _setup_return_keys_per_template(script):
        for key in keys:
            if not re.search(r"\b" + re.escape(key) + r"\b", template_body):
                violations.append(key)
    assert not violations, (
        "setup() returns a key never referenced in its own template (dead code, or a rename "
        f"that missed the template): {sorted(set(violations))}"
    )


TABLE_RE = re.compile(r"<thead>(.*?)</thead>.*?<tbody>(.*?)</tbody>", re.S)


def test_table_colspan_matches_its_own_header_count():
    """A `colspan` that doesn't match its table's own `<th>` count breaks the layout the moment
    that row renders — exactly what shrinking `ServiceTable`'s sixth column (Time) would do
    without anyone noticing, since it is shared by two screens and no test looked at either."""
    text = _text()
    violations = []
    for match in TABLE_RE.finditer(text):
        thead, tbody = match.groups()
        th_count = len(re.findall(r"<th\b", thead))
        for cs in re.finditer(r'colspan="(\d+)"', tbody):
            if int(cs.group(1)) != th_count:
                violations.append(f"colspan={cs.group(1)} but <thead> has {th_count} <th>")
    assert not violations, "\n".join(violations)


def test_the_no_token_screen_offers_a_way_back_in():
    """#217: arriving without a token used to be a dead end.

    `rkd gui` prints a tokenised URL, but it is not the only way the GUI gets
    opened: the VSCode port notification and its Ports panel both open the
    bare `http://localhost:8070/`, with no query at all. The card that appears
    then explained where the real URL was and stopped there, which leaves the
    user hunting for the right terminal with no way to act from the page.
    """
    html = _script()
    card = html[html.index('v-if="authError"') :]
    card = card[: card.index("<div v-else")]

    assert 'v-model="tokenEntry"' in card, "the card has no field to paste a token into"
    assert "retryWithToken" in card, "nothing on the card acts on what was pasted"


def test_the_token_is_remembered_for_a_bare_url_arrival():
    """The same bare-URL arrival, in a tab that already had a good token.

    sessionStorage and not the URL: stripping the token from the address bar
    would cost the ability to copy that URL onward, which today works. This
    only adds a fallback for when the URL carries nothing.
    """
    html = _script()

    # The whole resolution block, not the two calls spotted separately: both
    # names appear elsewhere (the helpers themselves, and the paste path), so
    # an assertion per call passes while this block does neither.
    resolution = """let TOKEN = new URLSearchParams(location.search).get('token') || ''
if (TOKEN) {
  rememberToken(TOKEN)
} else {
  TOKEN = rememberedToken()
}"""
    assert resolution in html, "the URL is no longer the first source and sessionStorage the fallback"

    # Both accessors guarded: a private window or blocked site data throws on
    # access, and a GUI that cannot remember a token must still serve one that
    # came in through the URL.
    assert "sessionStorage.getItem(TOKEN_KEY)" in html
    assert "sessionStorage.setItem(TOKEN_KEY" in html
    assert html.count("catch (e)") >= 2


def test_the_mailpit_ports_are_not_hardcoded():
    """The card and the help text read the published ports instead of 8025/1025."""
    html = _script()

    assert "8025" not in html
    assert ":1025" not in html
    assert "mail.web_port" in html
    assert "mail.smtp_port" in html


def test_rebuild_goes_through_the_terminal_not_the_removed_build_endpoint():
    """The gitman button posted to /docker/build, which builds the image but
    leaves the containers on the old one and dies at 300 s."""
    html = _script()

    assert "/docker/build" not in html
    assert 'url="/ws/docker/rebuild"' in html
    assert "docker('rebuild')" in html


def test_rebuild_and_module_update_exclude_each_other():
    """A rebuild recreates the container a module update execs into, so both
    entry points read one shared flag and say why they are disabled."""
    html = _script()

    assert "dockerOp.value !== 'rebuild'" in html
    assert html.count("dockerOp!==''") == 2
    assert html.count("$t('rebuildBlockedByUpdate')") == 2
    assert "t('updateReasonRebuild')" in html


def test_the_panel_terminal_is_labelled_with_the_command_that_runs():
    html = _script()

    assert "'docker compose '+termAction" not in html
    assert "'up -d --build'" in html


def test_the_mailpit_card_does_not_offer_a_link_to_a_stopped_container():
    """The ports come from the compose, which declares them whether the block
    is commented or not, so the card showed a port for a disabled service and
    an "open" link for a container that was not running (#249).
    """
    html = _script()

    assert "mail.enabled && mail.smtp_port" in html
    assert "mail.enabled && mail.web_port" in html
    assert 'v-if="mail.running && mail.web_port"' in html


# ── Offline rendering (#296) ──────────────────────────────────────────────────
# The SPA drew nothing at all when the browser could not fetch Vue: it was the
# page's only hard dependency and `app.mount()` never ran, so not even the
# built-in "paste your token" card appeared. A local dashboard served from
# 127.0.0.1 must not need the internet to render, and an unpinned CDN range
# could change the runtime under a release nobody touched.

VUE_RUNTIME = INDEX_HTML.parent / "vue.global.prod.js"

SCRIPT_SRC_RE = re.compile(r'<script[^>]*\bsrc="([^"]+)"')
STYLESHEET_HREF_RE = re.compile(r'<link[^>]*\brel="stylesheet"[^>]*\bhref="([^"]+)"')


def test_no_script_is_loaded_over_the_network():
    for src in SCRIPT_SRC_RE.findall(_shell()):
        assert not src.startswith(("http://", "https://", "//")), src


def test_no_stylesheet_is_loaded_over_the_network():
    for href in STYLESHEET_HREF_RE.findall(_shell()):
        assert not href.startswith(("http://", "https://", "//")), href


def test_every_local_script_exists_in_the_package():
    for src in SCRIPT_SRC_RE.findall(_shell()):
        name = src.removeprefix("/static/")
        assert (INDEX_HTML.parent / name).is_file(), src


def test_the_vendored_vue_declares_an_exact_version():
    """A range like `vue@3` lets the runtime change without a commit."""
    banner = VUE_RUNTIME.read_text(errors="replace")[:200]
    assert re.search(r"^\* vue v\d+\.\d+\.\d+$", banner, re.M), banner[:120]


def test_the_vendored_vue_keeps_its_license_banner():
    assert "@license MIT" in VUE_RUNTIME.read_text(errors="replace")[:400]


def test_the_import_goes_through_the_websocket_not_rest():
    """A database import can run for hours: it streams its output through the
    terminal and must not be a REST call that holds a threadpool slot."""
    html = _script()

    assert "/ws/instance/import-db" in html
    assert "'/instances/import" not in html
    assert "encodeURIComponent(env)" in html
    assert "import-src-" in html


def test_the_import_terminal_does_not_depend_on_the_instance_list():
    """The terminal opens its WebSocket when it mounts, and opening it runs
    the import: inside the card list, a reload or a project switch that
    unmounted the cards relaunched it with `--yes` when they came back."""
    html = _script()
    view = html[html.index("const Instances = {") : html.index("\nconst ", html.index("const Instances = {"))]
    terminal = view.index('<DockerTerminal :key="importUrl"')

    assert view.count("rkd instance import-db --env") == 1
    assert view.rindex('v-for="i in inst"', 0, terminal) < view.rindex("</template>", 0, terminal)


def test_leaving_the_page_during_an_import_asks_first():
    """Reloading does not cancel the import, but its output is lost: the
    browser asks before leaving, and stops asking once the import is done."""
    view = _script()
    view = view[view.index("const Instances = {") : view.index("\nconst ", view.index("const Instances = {"))]
    done = view[view.index("function onImportDone") : view.index("function closeImport")]
    close = view[view.index("function closeImport") : view.index("onActivated(load)")]
    remove = "window.removeEventListener('beforeunload', warnBeforeUnload)"

    assert "if (!dry.value[env]) window.addEventListener('beforeunload', warnBeforeUnload)" in view
    assert remove in done and remove in close


def test_the_shell_loads_the_split_files_in_order():
    sources = SCRIPT_SRC_RE.findall(_shell())
    assert sources == ["/static/vue.global.prod.js", "/static/i18n.js", "/static/app.js"]
    assert STYLESHEET_HREF_RE.findall(_shell()) == ["/static/app.css"]
    assert "<style" not in _shell()


def test_the_dictionary_file_declares_only_the_dictionary():
    assert re.fullmatch(r"const L = \{\n.*\n\}\n", _dict(), re.S)
    assert "Vue" not in _dict()


def test_every_api_and_websocket_call_goes_through_with_project():
    js = _js()
    request = js[js.index("async function request(") : js.index("const api = {")]
    assert "withProject(p, project)" in request
    wsurl = js[js.index("function wsUrl(") : js.index("async function request(")]
    assert "withProject(path, project)" in wsurl
    assert "project = currentProject.value" in wsurl
    for method in ("get", "post", "probe"):
        assert re.search(rf"async {method}\(p[^)]*project = currentProject\.value\)", js), method


def test_the_router_listens_to_hash_changes_and_knows_every_tab():
    js = _js()
    assert "addEventListener('hashchange'" in js
    tabs = re.search(r"const TABS = \[([^\]]*)\]", js).group(1)
    mapped = re.search(r"const TAB_COMPONENTS = \{(.*?)\}", js, re.S).group(1)
    for tab in re.findall(r"'(\w+)'", tabs):
        assert re.search(rf"\b{tab}:", mapped), tab


def test_the_shell_has_no_sidebar_or_cwd_state():
    js = _js()
    for gone in ("currentPath", "loadNavCounts", "viewMap", "/workspace/navigate", 'class="sidebar"'):
        assert gone not in js, gone
    assert "sidebar" not in _css()


def test_no_native_dialogs_are_used():
    js = _js()
    for native in ("prompt(", "confirm(", "alert("):
        assert not re.search(rf"(?<![\w.]){re.escape(native)}", js), native


def test_the_confirmation_dialog_is_accessible():
    js = _js()
    assert 'role="dialog"' in js and 'aria-modal="true"' in js
    assert "aria-labelledby" in js and "aria-describedby" in js
    assert "e.key === 'Escape'" in js and "e.key !== 'Tab'" in js
    assert "opener.focus()" in js


def test_notifications_render_in_live_regions():
    js = _js()
    assert 'aria-live="polite"' in js and 'aria-live="assertive"' in js
    assert re.search(r"notifs\.value\.push\(", js)
    assert "okNotifs" in js and "errNotifs" in js


def test_the_layout_has_the_two_responsive_breakpoints():
    css = _css()
    assert "@media (max-width: 1100px)" in css
    assert "@media (max-width: 768px)" in css


def test_the_home_keeps_its_scanned_folders_in_local_storage():
    js = _js()
    assert "'rkd_scan_dirs'" in js
    assert "localStorage.setItem(SCAN_KEY" in js and "localStorage.getItem(SCAN_KEY" in js


def test_a_card_action_refreshes_that_card_from_the_summary():
    js = _js()
    done = js[js.index("async function opDone(") : js.index("function openOdooOf(")]
    assert "api.get('/project/summary', c.path)" in done
    assert "'/ws/docker/'+ops[c.path]" in js
    assert "await ask(" in js[js.index("async function stop(c)") : js.index("async function opDone(")]


def test_the_home_has_search_filters_and_the_new_project_card():
    js = _js()
    for needle in ('type="search"', "filterAll", "filterRunning", "filterStopped", 'href="#/new"', "proj-new", "enterProject"):
        assert needle in js, needle
    assert "'/workspace/navigate'" not in js


def test_down_only_opens_after_the_confirmation_dialog():
    containers = _component("Containers", "Modules")
    assert containers.count("'/ws/docker/'+termAction") == 1
    for action in ("down", "down-volumes"):
        assignment = f"termAction.value = '{action}'"
        assert containers.count(assignment) == 1
        assert "await ask(" in containers[containers.rindex("async function", 0, containers.index(assignment)) :]
    volumes = containers[containers.index("async function bringDownWithVolumes") : containers.index("function pullImages")]
    assert "typed:" in volumes and "psummary.value" in volumes and "projectFolder()" in volumes
    assert "if (!(psummary.value && psummary.value.name) && !projectFolder()) return" in volumes
    assert "termAction.value = 'pull'" in containers


def test_the_project_header_carries_the_docker_actions():
    js = _js()
    header = js[js.index("const ProjectHeader = {") : js.index("const SummaryTab = {")]
    for needle in (
        "docker('up')",
        "docker('stop')",
        "docker('restart')",
        "docker('rebuild')",
        "openOdoo",
        '<h1 class="proj-title">',
    ):
        assert needle in header, needle
    assert "position: sticky" in _css()[_css().index(".proj-header {") :].split("}")[0]


def test_deploys_stream_over_websockets_and_not_over_rest():
    js = _js()
    assert "'/instances/deploy'" not in js and "'/deploy/run'" not in js
    assert "'/ws/instance/deploy?env='" in js
    assert "'/ws/deploy/run?target='" in js
    assert "api.post('/deploy/check'" in js


def test_real_deploys_ask_first_and_warn_before_leaving_the_page():
    js = _js()
    instances = js[js.index("const Instances = {") : js.index("const Services = {")]
    deploy_fn = instances[instances.index("async function deploy(i)") : instances.index("function onDeployDone")]
    assert "await ask(" in deploy_fn and "typed: strict ? env : ''" in deploy_fn
    assert "strict = !!i.seed_database || env === 'prod'" in deploy_fn
    assert "!dry.value[env] &&" in deploy_fn
    assert "beforeunload" in deploy_fn
    modules = js[js.index("const Deploy = {") : js.index("const Share = {")]
    assert "await ask(" in modules[modules.index("async function deployTarget") : modules.index("function onRunDone")]
    assert "beforeunload" in modules


def test_the_import_anchors_survive():
    js = _js()
    assert "'/ws/instance/import-db?env='" in js
    assert "'rkd instance import-db --env '" in js


def test_share_only_packs_and_opening_a_zip_goes_through_extract_and_ask():
    js = _js()
    share = js[js.index("const Share = {") : js.index("const OpenZip = {")]
    assert "/pack/pack" in share and "/pack/unpack" not in share
    assert "/odoo/databases" in share
    opener = js[js.index("const OpenZip = {") : js.index("const NewProjectWizard = {")]
    assert "'/workspace/extract'" in opener and "'/pack/unpack-info'" in opener
    restore = opener[opener.index("async function restore()") : opener.index("function onKey")]
    assert "await ask(" in restore and restore.index("await ask(") < restore.index("'/pack/unpack'")


def _wizard():
    js = _js()
    return js[js.index("const NewProjectWizard = {") : js.index("const Home = {")]


def test_wizard_replaces_setup_and_reads_profiles_from_the_api():
    js = _js()
    assert "const Setup = {" not in js
    wizard = _wizard()
    assert "'/setup/profiles'" in wizard
    assert "'/setup/port/check?port='" in wizard
    assert "odoo_port" in wizard and "vsc_port" in wizard


def test_wizard_has_no_hardcoded_versions_in_options():
    assert not re.search(r"<option>\s*\d+(\.0)?\s*</option>", _wizard())
    assert not re.search(r'<option value="\d+(\.0)?">', _wizard())


def test_wizard_creates_in_order_and_keeps_the_directory_on_failure():
    create = _wizard()
    create = create[create.index("async function create()") : create.index("onMounted(")]
    assert create.index("'/workspace/mkdir'") < create.index("'/setup/scaffold'") < create.index("'/setup/init'")
    assert "addScanDir(" in create and "wizardFailedAt" in create


def test_summary_access_card_renders_only_with_data():
    js = _js()
    summary = js[js.index("const SummaryTab = {") : js.index("const Containers = {")]
    assert 'v-if="hasAccess"' in summary
    assert "'http://localhost:' + proj.odoo_port" in summary


def test_docker_operation_state_is_kept_per_project():
    js = _js()
    assert "const dockerOp = ref(" not in js
    assert js.count("const dockerOp = projectOp()") == 2


def test_the_project_context_ignores_answers_for_another_project():
    js = _js()
    load = js[js.index("async function loadProjectContext()") : js.index("function openOdoo()")]
    assert "const project = currentProject.value" in load
    assert load.count("currentProject.value !== project") + load.count("currentProject.value === project") >= 3


def test_the_project_view_stays_alive_when_leaving_it():
    js = _js()
    assert re.search(r"<keep-alive[^>]*>\s*<ProjectView", js)


def test_a_failed_workspace_answer_is_not_cached():
    js = _js()
    load = js[js.index("async function loadWorkspace()") : js.index("function addScanDir")]
    assert load.index("default_scan === undefined") < load.index("loaded: true")


def test_the_dialog_closes_and_the_unload_warning_goes_with_the_view():
    js = _js()
    assert "d.resolve(false)" in js[js.index("addEventListener('hashchange'") : js.index("const currentProject")]
    for view in ("const Instances = {", "const Deploy = {"):
        body = js[js.index(view) :]
        body = body[: body.index("\nconst ")]
        assert "onUnmounted(() => window.removeEventListener('beforeunload'" in body


_COMPILE_SCRIPT = """
const fs = require('fs'), vm = require('vm')
const [vuePath, jsPath] = process.argv.slice(1)
const ctx = { console }; ctx.window = ctx; vm.createContext(ctx)
vm.runInContext(fs.readFileSync(vuePath, 'utf8'), ctx)
const source = fs.readFileSync(jsPath, 'utf8')
const found = [...source.matchAll(/\\n  template: `([^`]*)`/g)]
const failures = []
for (const [, tpl] of found) {
  const errors = []
  ctx.Vue.compile(tpl, { onError: e => errors.push(e.code + ' ' + e.message), decodeEntities: s => s })
  if (errors.length) failures.push(errors[0] + ' :: ' + tpl.trim().slice(0, 60))
}
console.log(JSON.stringify({ count: found.length, failures }))
"""


def _compile_templates(js_path):
    node = shutil.which("node")
    if node is None:
        pytest.skip("node is not installed")
    result = subprocess.run(
        [node, "-e", _COMPILE_SCRIPT, str(STATIC / "vue.global.prod.js"), str(js_path)],
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert result.returncode == 0, result.stderr
    return json.loads(result.stdout)


def test_every_template_compiles():
    report = _compile_templates(STATIC / "app.js")
    assert report["count"] >= 15
    assert report["failures"] == []


def test_the_template_check_sees_a_broken_template(tmp_path):
    broken = tmp_path / "app.js"
    broken.write_text("const A = {\n  template: `<div v-else>x</div>`\n}\n")
    report = _compile_templates(broken)
    assert report["count"] == 1 and len(report["failures"]) == 1


def test_an_update_restarts_the_project_it_was_started_in():
    js = _js()
    modules = js[js.index("const Modules = {") : js.index("const Services = {")]
    assert "updateProject = currentProject.value" in modules
    done = modules[modules.index("async function onUpdateDone") : modules.index("// ── Gitman repos")]
    assert "'/docker/service/restart', { service: 'web' }, updateProject)" in done


def test_a_log_viewer_stops_when_its_project_goes_inactive():
    js = _js()
    viewer = js[js.index("const LogViewer = {") : js.index("const DockerTerminal = {")]
    assert "onDeactivated(stop)" in viewer


def test_a_project_releases_its_docker_operation_when_it_is_discarded():
    js = _js()
    assert "onUnmounted(() => releaseProjectOp(releaseKey))" in js


def _component(name, following):
    js = _js()
    return js[js.index(f"const {name} = {{") : js.index(f"const {following} = {{")]


def test_the_history_tab_reads_the_deploy_history_and_is_routable():
    js = _js()
    assert re.search(r"const TABS = \[[^\]]*'history'", js)
    assert "'/deploy/history" in _component("HistoryTab", "Share")


def test_the_environment_form_creates_with_init_and_edits_with_a_diff_through_patch():
    js = _js()
    assert "request('PATCH'" in js[js.index("const api = {") : js.index("/* ── i18n")]
    form = _component("EnvForm", "Instances")
    assert "'/instances/init'" in form and "api.patch('/instances/'" in form
    assert "ssh_key: ''" in form and "nothingToChange" in form
    instances = _component("Instances", "Services")
    assert "<EnvForm" in instances and "$rkd instance init" not in instances.replace(" ", "")


def test_the_remote_traefik_install_opens_only_after_the_confirmation():
    instances = _component("Instances", "Services")
    assert instances.count("'/ws/instance/traefik") == 1
    install = instances[instances.index("async function installTraefik") : instances.index("function onInstallDone")]
    assert "await ask(" in install[: install.index("'/ws/instance/traefik")]
    assert "!!installing" in instances and "i.type==='docker'" in instances


def test_opening_a_zip_sends_restore_and_build():
    opener = _component("OpenZip", "NewProjectWizard")
    restore = opener[opener.index("async function restore()") : opener.index("function onKey")]
    assert "restore: !noRestore.value" in restore and "build: rebuild.value" in restore


def test_the_module_deploy_sends_the_selection_and_the_skip_flags():
    deploy = _component("Deploy", "HistoryTab")
    assert "'/ws/deploy/run?target='" in deploy and "'&modules='" in deploy
    assert "'&skip_backup='" in deploy and "'&skip_validation='" in deploy


def test_mailpit_calls_carry_the_chosen_database_and_show_the_warnings():
    services = _component("Services", "Deploy")
    for path in ("'/mail/status' + dbQuery()", "'/mail/off' : '/mail/on') + dbQuery()"):
        assert path in services, path
    assert "'?db=' + encodeURIComponent(mailDb.value)" in services
    assert "mailOutranked" in services and "mailFromFilterNote" in services and "dbs.length > 1" in services


def test_the_hosts_guide_only_renders_for_a_local_traefik():
    services = _component("Services", "Deploy")
    assert "traefik.enabled && traefik.mode==='local' && traefik.guide" in services
    assert "traefik.guide.windows" in services and "traefik.guide.wsl" in services


def test_the_settings_tab_drives_ci_through_the_api():
    settings = _component("SettingsTab", "TAB_COMPONENTS")
    for path in ("'/ci/init'", "'/ci/prepare'", "'/ci'"):
        assert path in settings, path
    assert "['pull_request', 'push', 'manual', 'never']" in settings


def _help_chips():
    help_source = _component("Help", "AppDialog")
    return re.findall(r"'(rkd [^']+)'", help_source)


def test_the_help_reads_the_generated_reference_and_the_old_texts_are_gone():
    assert "'/help/commands'" in _component("Help", "AppDialog")
    assert "'/help'" in re.search(r"const GLOBAL_PATHS = \[[^\]]*\]", _js()).group(0)
    keys = _dict_keys(_lang_dicts(_text())["en"])
    stale = {
        key
        for key in keys
        if key.startswith(("cli", "qs"))
        or key
        in {"quickStart", "helpProjectsDesc", "helpServicesDesc", "helpDeployDesc", "helpDashboardDesc", "helpInstancesDesc"}
        or key == "helpSetupDesc"
    }
    assert not stale, sorted(stale)


def test_every_command_the_guide_cites_exists_in_the_generated_reference():
    from rocketdoo.cli import main
    from rocketdoo.gui.api.help import command_reference

    spelled = {name for item in command_reference(main) for name in [item["name"], *item["aliases"]]}
    chips = _help_chips()
    assert len(chips) > 10
    missing = []
    for chip in chips:
        words = [w for w in chip.split()[1:] if not w.startswith("-") and not w.isupper()]
        if " ".join(words) not in spelled:
            missing.append(chip)
    assert not missing, missing


def test_the_guide_does_not_advertise_commands_the_gui_leaves_out():
    for left_out in ("rkd del", "rkd pause"):
        assert left_out not in _js()


def test_the_environment_form_sends_only_the_chosen_credential():
    form = _component("EnvForm", "Instances")
    assert form.count("[unused]: ''") == 1 and "out[unused] = ''" in form and "delete out[unused]" in form
    assert "{ environments: { [props.env]: newEnvironment() } }" in form
    assert "...form.value }" not in form.split("async function save")[1].split("onMounted")[0]


def test_the_seed_selector_shows_a_translated_message_instead_of_the_docker_error():
    js = _js()
    assert (
        """:title="dbsError" style="color:var(--mu);font-size:11px;margin-left:82px;">{{ $t('startProjectToListDbs') }}"""
        in js
    )


def test_deploy_component_adds_and_removes_targets():
    app = (STATIC / "app.js").read_text(encoding="utf-8")
    deploy = app[app.index("const Deploy = {") : app.index("const HistoryTab = {")]
    remove = deploy[deploy.index("async function removeTarget") :]
    assert "api.post('/deploy/targets'" in deploy
    assert "api.del('/deploy/targets/'" in deploy
    assert "danger: true" in remove and "typed: name" in remove
    assert "'/deploy/init'" not in app


def test_the_instance_operations_stream_outside_the_cards_and_never_restore():
    js = _js()
    view = js[js.index("const Instances = {") : js.index("const Services = {")]
    for action in ("health", "logs", "backup"):
        assert f"'/ws/instance/{action}?env='" in view
    cards_end = view.rindex("</template>")
    assert view.index('<DockerTerminal :key="backupUrl"') > cards_end
    assert view.index('<DockerTerminal :key="opRun"') > cards_end
    backup = view[view.index("async function backup(i)") : view.index("function onBackupDone")]
    assert backup.index("await ask(") < backup.index("/ws/instance/backup")
    assert "typed" not in backup and "beforeunload" in backup
    assert "/ws/instance/restore" not in view and "function restore" not in view
