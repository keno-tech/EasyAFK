"""What a picture of Anime Pixel Legends shows, as far as getting into a raid needs it. No I/O here.

It reads no words, so the game may be in any language: buttons are recognised by their colour and exact edges, and the
bosses by their artwork (raidlooks.py). A menu that the game changed is not recognised, and nothing in it is clicked.
"""
from dataclasses import dataclass, replace

import raidlooks as looks

SIZE = (1280, 720)
TABS = (175, 333, 491)  # The middle of each boss's tab
TAB_Y = 98
# Where to look first. The third tab has shown different bosses in different updates.
TAB_BOSSES = (("arsenal-horror",), ("siege-golem",), ("owl-empress", "twin-devils"))
BOSSES = tuple(looks.BOSSES)
DIFFICULTIES = ("normal", "nightmare", "abyss")
CHAT_ICON = (129, 27, 148, 37)  # Filled while the chat is open, an outline while it is closed
START_BUTTON = (380, 530, 444, 540)  # The end that the chat does not reach
AUTO_BUTTON = (480, 604, 560, 610)

# The upper edge of a button, above its text: left, top, right, bottom
PAUSE = (405, 104, 540, 109)          # Only Infinite has it.
SPEED_AFTER_PAUSE = (585, 104, 700, 109)
SPEED = (510, 104, 620, 109)          # In every other fight
LEAVE = (474, 153, 618, 158)          # Raids and the story
BESIDE_LEAVE = (646, 153, 790, 158)
GIVE_UP = (562, 157, 716, 161)        # Alone in the middle: rushes and the dummy
BESIDE_GIVE_UP = ((490, 157, 535, 161), (745, 157, 790, 161))  # A red warning in a raid is wider.
RAGE = (572, 60, 668, 84)             # The middle of the small line in the banner. The story has a name there.
RAGE_DOTS, NAME_DOTS = 40, 100
SURE_RAGE_DOTS = 90                   # Red ones, without a look at the other buttons
MODE_BUTTONS = tuple((left, 430, left + 210, 435) for left in (135, 401, 667, 933))
MODE_BUTTONS_BELOW = tuple((left, 627, left + 210, 631) for left in (135, 401, 667))
# Sample above the text and clear of the NEW badge on the upper right, even on an inactive tab.
TAB_TOPS = tuple((middle - 68, 82, middle + 32, 86) for middle in TABS)
LEVEL_EDGE = (670, 108, 900, 112)     # Of the box around the difficulty. The player list does not reach it.
LEVEL_COLOURS = {"normal": (110, 231, 137), "nightmare": (255, 70, 112), "abyss": (169, 93, 254)}
LEVEL_ALIKE = 30   # How far off the colour may be. They are more than 80 apart.
COLLECT = (498, 466, 780, 471)
BESIDE_COLLECT = ((440, 466, 484, 471), (796, 466, 840, 471))
REVIVE = ((366, 432, 486, 437), (794, 432, 914, 437))  # Both ends of the button that costs Robux
REVIVE_AREA = (350, 420, 930, 490)
FILLED = .85
ART_ALIKE = 12     # How far the colours may be off, of 255. The same boss is off by up to 4, another by 23 or more.
ART_LOADED = 12    # A picture that did not load yet is one plain colour.

# The red square with a cross that closes a window. It is not always the same size.
CLOSE_WIDTHS = range(48, 60)
CLOSE_ROWS = range(6, 420, 2)
CLOSE_TALL = (36, 54)
CLOSE_LEFT = 380   # Further left are the game's own buttons.
CROSS = (           # The arms of the cross, seen from the middle, as parts of the width
    (-.2, -.17), (.2, -.17), (-.2, .23), (.2, .23))
OUTLINE = 4        # How far around each arm to look. Only its outline is dark: some crosses are red inside.
OUTLINED = .15     # So much of that is dark. It is .22 to .5 on every cross, and nothing on plain red.
PLAIN = ((-.4, 0), (.4, 0), (0, -.33), (-.4, -.33), (.4, -.33))


@dataclass(frozen=True)
class Screen:
    page: str = ""            # raid, battle (surely another mode), play, bosses or "" if unknown
    tab: int | None = None    # Which tab of the raid menu is chosen
    boss: str = ""            # Its boss, "" if the artwork is not known
    drawn: bool = False       # The artwork has loaded.
    difficulty: str = ""
    auto: bool | None = None  # Whether the next raid starts by itself
    ready: bool = False       # The button that starts the raid is there.
    can_leave: bool = False
    close: tuple | None = None
    reward: bool = False      # What the team earned while it was away waits to be collected.
    revive: bool = False      # The team fell, and a button offers to go on for Robux.
    listed: bool = False      # The player list of Roblox is open. It lies over the difficulty and the close button.
    chatting: bool = False    # So is its chat.


def filled(picture, colour, area):
    return picture.share(colour, *area) >= FILLED


def count(picture, colour, area):
    left, top, right, bottom = area
    return sum(row.bit_count() for row in picture.dots(colour, left, top, right - left, bottom - top))


def near_revive(spot):
    left, top, right, bottom = REVIVE_AREA
    return left <= spot[0] <= right and top <= spot[1] <= bottom


def is_cross(picture, left, top, width, tall):
    x, y = left + width / 2, top + tall / 2

    def red(spot, around):
        # Some pixels together, so that one edge does not decide.
        reach = range(-around, around + 1)
        return sum(picture.is_a("red", round(x + spot[0] * width) + dx, round(y + spot[1] * width) + dy)
                   for dx in reach for dy in reach) / len(reach) ** 2
    return all(red(spot, 1) > .5 for spot in PLAIN) and all(red(spot, OUTLINE) < 1 - OUTLINED for spot in CROSS)


def find_close(picture):
    """Where a window can be closed, or None."""
    columns = {}
    for y in CLOSE_ROWS:
        line, x = picture.dots("red", CLOSE_LEFT, y, picture.width - CLOSE_LEFT, 1)[0], 0
        for piece in f"{line:0{picture.width - CLOSE_LEFT}b}".split("0"):
            if len(piece) in CLOSE_WIDTHS:
                columns.setdefault((CLOSE_LEFT + x) // 4, []).append((CLOSE_LEFT + x, y, len(piece)))
            x += len(piece) + 1
    for found in columns.values():
        left, top, width = found[0]
        tall = found[-1][1] - top + 2
        if CLOSE_TALL[0] <= tall <= CLOSE_TALL[1] and is_cross(picture, left, top, width, tall):
            return left + width // 2, top + tall // 2
    return None


def apart(one, other):
    """How far two thumbnails are apart, 0 to 255."""
    return sum(abs(a - b) for a, b in zip(one, other)) / len(one)


def recognise(seen, known, alike=ART_ALIKE):
    """The name of the artwork or colour that a thumbnail shows, or "" if it is not known."""
    name = min(known, key=lambda each: apart(seen, known[each]))
    return name if apart(seen, known[name]) <= alike else ""


def is_drawn(seen):
    plain = [sum(seen[at::3]) / (len(seen) // 3) for at in range(3)]
    return apart(seen, plain * (len(seen) // 3)) >= ART_LOADED


def is_reward(picture):
    # Other green buttons in this place cost Robux, so its present has to be there too.
    return (filled(picture, "green", COLLECT) and all(filled(picture, "navy", area) for area in BESIDE_COLLECT)
            and bool(recognise(picture.thumbnail(*looks.PRESENT_AREA), {"present": looks.PRESENT})))


def read_level(picture):
    return recognise(picture.thumbnail(*LEVEL_EDGE, 1, 1), LEVEL_COLOURS, LEVEL_ALIKE)


def read_bosses(picture, tab, close):
    art = picture.thumbnail(*looks.BOSS_AREA)
    auto = [filled(picture, colour, AUTO_BUTTON) for colour in ("green", "grey")]
    return Screen("bosses", tab=tab, close=close, drawn=is_drawn(art), boss=recognise(art, looks.BOSSES),
                  difficulty=read_level(picture), ready=filled(picture, "gold", START_BUTTON),
                  auto=auto[0] if any(auto) else None)


def chosen_tab(picture):
    """Which tab is pinkish red while the others are grey, or None."""
    colours = [next((colour for colour in ("rose", "grey") if filled(picture, colour, area)), "") for area in TAB_TOPS]
    return colours.index("rose") if sorted(colours) == ["grey"] * (len(TABS) - 1) + ["rose"] else None


def read_fight(picture):
    """What the buttons under the banner say. Something may cover some of them."""
    if filled(picture, "purple", PAUSE) and filled(picture, "blue", SPEED_AFTER_PAUSE):
        return Screen("battle")
    if not filled(picture, "blue", SPEED):
        return Screen()
    leave = filled(picture, "red", LEAVE) and any(filled(picture, colour, BESIDE_LEAVE) for colour in ("green", "grey"))
    red, gold = (count(picture, colour, RAGE) for colour in ("ember", "gold"))
    if leave and red + gold >= RAGE_DOTS or red >= SURE_RAGE_DOTS:
        return Screen("raid", can_leave=leave)
    alone = filled(picture, "red", GIVE_UP) and not any(picture.share("red", *area) > .1 for area in BESIDE_GIVE_UP)
    return Screen("battle" if alone or leave and count(picture, "lilac", RAGE) >= NAME_DOTS else "")


def read_game(picture):
    if (picture.width, picture.height) != SIZE:
        raise ValueError("Unknown size")
    close = find_close(picture)
    if not close:
        return read_fight(picture)
    if all(filled(picture, "green", area) for area in REVIVE):
        return Screen(close=close, revive=True)
    tab = chosen_tab(picture)
    if tab is not None:
        return read_bosses(picture, tab, close)
    if all(filled(picture, "blue", area) for area in MODE_BUTTONS + MODE_BUTTONS_BELOW):
        card = picture.thumbnail(*looks.RAID_CARD_AREA)
        # The game may move the raids to another place in this menu.
        return Screen("play" if not is_drawn(card) or recognise(card, {"raids": looks.RAID_CARD}) else "", close=close)
    return Screen(close=close, reward=is_reward(picture))


def list_open(picture):
    """The cross of the player list. Roblox draws it, not the game."""
    left, top, width, colour, rows = looks.LIST_CLOSE
    best = 0
    for down in (-2, -1, 0, 1, 2):
        for across in (-2, -1, 0, 1, 2):
            seen = picture.dots(colour, left + across, top + down, width, len(rows))
            both = sum((a & b).bit_count() for a, b in zip(seen, rows))
            best = max(best, both / (sum((a | b).bit_count() for a, b in zip(seen, rows)) or 1))
    return best >= looks.LIST_CLOSE_ALIKE


def read(picture):
    return replace(read_game(picture), listed=list_open(picture),
                   chatting=picture.share("white", *CHAT_ICON) > 0.6)
