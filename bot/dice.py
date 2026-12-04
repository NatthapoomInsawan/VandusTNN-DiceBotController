"""Success Point (SP) dice rolling logic. NdM, count dice landing in the pass range."""

import random

from bot.errors import InvalidDiceCountRangeError

# Fraction of the die's faces that count as a pass, keeping success
# probability constant across die sizes.
PASS_RATIOS = {
    "normal": 0.5,
    "adv": 2 / 3,
    "dis": 1 / 3,
}

# Die sizes the bot supports for the "dice" notation parameter.
SUPPORTED_FACES = (4, 6, 8, 10, 12, 20)

# Allowed number of dice in one roll, for typed notation ("3d6") and for
# pools computed from the sheet alike. The upper bound also keeps the reply
# far below Discord's 2000-character message limit.
MIN_DICE = 1
MAX_DICE = 100

# Display labels used in the roll output line, e.g. "rolled [Normal] 6d6: ..."
DISPLAY_LABELS = {
    "normal": "Normal",
    "adv": "ADV",
    "dis": "DIS",
}


def pass_values(faces: int, roll_type: str) -> set[int]:
    """Computes the set of face values that count as a pass for a die with
    the given number of faces.

    min_pass = faces - round(faces * ratio) + 1, where ratio is the target
    pass-probability for the roll type. Reproduces the original hardcoded
    d6 ranges exactly (Normal 4-6, ADV 3-6, DIS 5-6).
    """
    key = roll_type.strip().lower()
    if key not in PASS_RATIOS:
        raise ValueError(f"Unknown roll type: {roll_type!r}")
    ratio = PASS_RATIOS[key]
    min_pass = faces - round(faces * ratio) + 1
    return set(range(min_pass, faces + 1))

def get_sign(value: int) -> str:
    """Returns "+" for positive values, "-" for negative, and "" for zero."""
    if value > 0:
        return "+"
    elif value < 0:
        return "-"
    else:
        return ""


# Backward-compatible d6 pass sets.
PASS_VALUES = {key: pass_values(6, key) for key in PASS_RATIOS}


def roll_dice(num_dice: int, roll_type: str, faces: int = 6) -> tuple[list[int], int]:
    """Roll num_dice dice with the given number of faces and count successes
    for the given roll type.

    Returns (rolls, sp). Raises ValueError for an unrecognized roll_type.
    """
    if (num_dice < MIN_DICE) or (num_dice > MAX_DICE):
        raise InvalidDiceCountRangeError(num_dice, MIN_DICE, MAX_DICE)

    key = roll_type.strip().lower()
    pass_set = pass_values(faces, key)
    rolls = [random.randint(1, faces) for _ in range(num_dice)]
    sp = sum(1 for r in rolls if r in pass_set)
    return rolls, sp


def format_roll_line(roll_type: str, num_dice: int, rolls: list[int], faces: int = 6, dice_description: str | None = None, mod_description: str | None = None, mod_dice: int | None = None) -> str:
    """Formats: 'rolled [Normal] 6d6: 3, 4, 4, 1, 6, 5'"""
    key = roll_type.strip().lower()
    if key not in DISPLAY_LABELS:
        raise ValueError(f"Unknown roll type: {roll_type!r}")
    label = DISPLAY_LABELS[key]
    dice_str = ", ".join(format_roll(r, roll_type, faces) for r in rolls)

    title = dice_description if dice_description is not None else "Total"
    mod_description = mod_description if mod_description is not None else ""

    roll_str = f"**{title}**: {num_dice}d{faces}"

    if mod_dice is not None:
        original_dice = num_dice - mod_dice # Adjust the number of dice to reflect original roll count before modifier
        mod_sign = "+" if mod_dice >= 0 else "-"
        roll_str = f"**{title}**: {original_dice}d{faces} {mod_sign} {abs(mod_dice)}d{faces}{mod_description} = `{original_dice + mod_dice}d{faces}`"
        roll_str += "\n**Rolled**: "

    return f"{roll_str} ({dice_str}) `[{label}]`"

def format_roll(roll: int, roll_type: str, faces: int):
    pass_ratio = PASS_RATIOS[roll_type]
    if roll > faces - ( faces * pass_ratio):
        return f"**{str(roll)}**"
    else:
        return str(roll)
