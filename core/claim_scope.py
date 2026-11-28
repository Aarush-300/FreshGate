"""Evidence checks for calendar events, component inventories and numbered release histories."""
import re
from datetime import datetime

DATE = re.compile(r"\b(?:[A-Za-z]+ \d{1,2}, \d{4}|\d{1,2} [A-Za-z]+ \d{4}|\d{4}-\d{2}-\d{2})\b")
COUNTS = "one two three four five six seven eight nine ten eleven twelve thirteen fourteen fifteen sixteen seventeen eighteen nineteen twenty".split()
COUNT_WORD = r"(?:\d+|" + "|".join(COUNTS) + ")"


def date_value(value):
    for fmt in ("%B %d, %Y", "%d %B %Y", "%Y-%m-%d"):
        try:
            return datetime.strptime(value, fmt).date()
        except ValueError:
            continue
    return None


def historical_query(text):
    """Search for the unknown value while retaining the entity, version and event."""
    if any(date_value(m[0]) for m in DATE.finditer(text)):
        return DATE.sub(lambda m: "" if date_value(m[0]) else m[0], text).rstrip(" .") + " official event date"
    count = re.search(rf"(?<![\w.]){COUNT_WORD} (?P<unit>[a-z]+s)\b", text, re.I)
    if not count:
        # Multiword units such as "release candidates".
        count = re.search(rf"(?<![\w.]){COUNT_WORD} (?P<unit>[a-z]+ [a-z]+s)\b", text, re.I)
    if count:
        suffix = " official release schedule timeline" if "release" in count["unit"].lower() else " official specifications total number"
        return text[:count.start()] + count["unit"] + text[count.end():].rstrip(".") + suffix
    return None


def check_scope(text, quote, stance):
    if not quote or stance == "invalid":
        return stance
    # Bind a single dated assertion to the same subject and event. A date on a
    # separate economic measure, approval, or announcement cannot establish it.
    match = re.fullmatch(r"(.+?) on (" + DATE.pattern + r")\.?", text, re.I)
    if match and (claim_day := date_value(match[2])):
        event = match[1].casefold()
        direct = re.search(r"(?:^|[.!?]\s+)(?:on )?(" + DATE.pattern + r"),?\s+" +
                           re.escape(event) + r"(?=\s+and\b|[.!?]|$)", quote, re.I)
        if direct and (day := date_value(direct[1])):
            if day == claim_day:
                return "supports"
            # A different occurrence only refutes a uniquely defined milestone.
            if re.search(r"\b(adopted|became the first|first|maiden|inaugural)\b", event):
                return "contradicts"
        if stance == "supports" and not any(date_value(m[0]) == claim_day for m in DATE.finditer(quote)):
            return "contextual"
        if stance == "supports" and event.endswith(tuple(())):
            return stance
        if stance == "supports" and re.search(r"\badopted\b", event) and not re.search(
                r"\b(adopt\w*|introduc\w*|joined|replaced|began using|entered circulation)\b", quote, re.I):
            return "contextual"

    inventory = re.match(r"(.+?\b([\w-]+)) (?:was|is|were|are) (?:equipped|fitted) with \d+\b", text, re.I)
    if inventory and stance == "supports":
        # A mission-wide, system-wide or fleet-wide total does not identify the
        # particular component. A bare "the vehicle" also needs its named owner.
        head = inventory[2].casefold()
        names = set(re.findall(r"\b[A-Z][A-Za-z0-9-]+\b", inventory[1])) - {"A", "An", "The"}
        if not re.search(rf"\b{re.escape(head)}\b", quote, re.I) or (
            names and not any(re.search(rf"\b{re.escape(name)}\b", quote, re.I) for name in names)
        ):
            return "contextual"
    return stance
