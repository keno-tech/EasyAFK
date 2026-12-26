"""Recognise the path to the guild's Luck Boost on a 1280 by 720 Anime Pixel Legends screen."""

import raidscreen as game


# The Guild castle, Treasury chest (selected and unselected), four-leaf clover and blue currency icon.
# Each sample is a rectangle, its thumbnail dimensions and the RGB values from pixels.Picture.thumbnail.
GUILD = (28, 408, 72, 451, 6, 5), bytes.fromhex(
    "40ac7640ad773584607b313b3a6d5639996b39996a484e446d333a7a2530493637358e63415249982b49832e65834545"
    "8a1e365a4d48316c568a73688637698849487a615a487c6e416861726462554046423436574b4f405f60")
CHEST = (125, 496, 159, 530, 6, 5)
TREASURY = CHEST, bytes.fromhex(
    "665c7c594e654f435562555d584d575b4f67564e698c632986644e824e5c97642a40213a574f65455d5eb99a4b7a638e"
    "9341387247364f434b8a8670827a504f575d9b6f2d7a513c3a334274624a5c422d564f498a642b584543")
SELECTED = CHEST, bytes.fromhex(
    "ebc240c09c37a5842ebd9a34af8f30c9a335c4a038966b2487654d834f5b98652a472737be9c37596c56ba9a4b7b648d"
    "94423796612695782c8b876f837a5050585c9c702db67f217660288e763e77562170643ea4791fa07c24")
CLOVER = (951, 286, 1069, 402, 7, 7), bytes.fromhex(
    "13282d1f2824695e2c9c802c95741338321d13262c121c229981108a95218472078090259c7b0a312b1c6f61168e8407"
    "5cca2a5cb40154cb0d48700991630d91720c9d630a59a1224aaf034cad0266540da2680a7257118c760641bf12478f06"
    "59cf0345700890630f1e2225a36e0a6060083d510e4a570baa6e0931291a14282f1f23256f4e0f875d0a84590f2a2620"
    "14282f")
GEM = (890, 573, 924, 598, 6, 4), bytes.fromhex(
    "d2ad3a78845464ac905baa90727b54d5af3a4f7b6248dfee03defd04b2fa0452ec75605aac943b279ba402b9f90356f0"
    "232d93b19235d5af3acba738637e766e625ccba738d5af3a")
# After the first tap the same button briefly turns orange and asks "SURE?".
CONFIRM = (997, 577, 1064, 597, 8, 4), bytes.fromhex(
    "b46a208e5320744420744420744420744420744420b36920a27a5a4d475656505fc3c1c6a09da587838d7c7883a2826a"
    "9c6e4788848e625d6aa3a0a8b3b0b6acaab06b5b5c9f6632b46a207444207c4820744420744420744420754420b46a20")

# Check each character of 150K separately. A different price or currency must never trigger a purchase.
PRICE = (
    (951, 9, (0x38, 0x38, 0x78, 0x78, 0x38, 0x38, 0x38, 0x38, 0x38, 0xff, 0x1ff)),
    (961, 11, (0x7fc, 0x7fc, 0x700, 0x7fc, 0x3fc, 0x7, 0x7, 0x7, 0x707, 0x3fe, 0x1fc)),
    (973, 10, (0x78, 0x78, 0x18e, 0x387, 0x387, 0x387, 0x387, 0x3c7, 0x1c6, 0xfc, 0x78)),
    (984, 11, (0x70e, 0x70e, 0x71c, 0x770, 0x770, 0x7e0, 0x7f0, 0x7f8, 0x77c, 0x71e, 0x71e)),
)
BOOSTS, GEAR = (269, 167, 690, 174), (722, 167, 1160, 174)
CLOSE = (1170, 51)


def matches(picture, sample):
    area, known = sample
    return game.apart(picture.thumbnail(*area), known) <= game.ART_ALIKE


def price_matches(picture):
    for x, width, expected in PRICE:
        seen = picture.dots("pale", x, 571, width, len(expected))
        if sum((a ^ b).bit_count() for a, b in zip(seen, expected)) > 4:
            return False
    return True


def read(picture):
    """A known screen, or an empty string when it is unsafe to interact."""
    screen = game.read_game(picture)
    if screen.page in ("battle", "raid") and matches(picture, GUILD):
        return "battle"
    if screen.revive or screen.close != CLOSE or not game.filled(picture, "gold", (407, 20, 855, 26)):
        return ""
    if matches(picture, TREASURY):
        return "guild"
    if not matches(picture, SELECTED):
        return ""
    if game.filled(picture, "grey", BOOSTS) and game.filled(picture, "gold", GEAR):
        return "gear"
    if not (game.filled(picture, "gold", BOOSTS) and game.filled(picture, "grey", GEAR)):
        return ""
    if not matches(picture, CLOVER) or not matches(picture, GEM):
        return "unavailable"
    if (matches(picture, CONFIRM)
            and game.apart(picture.thumbnail(1075, 570, 1120, 605, 1, 1), (213, 125, 33)) < 10):
        return "confirm"
    if (price_matches(picture)
            and game.filled(picture, "gold", (888, 554, 1133, 561))
            and game.filled(picture, "gold", (895, 606, 1129, 613))):
        return "luck"
    return "unavailable"
