"""The campaign's own emails: one first email and its follow-ups, the same for every contact.

[Brackets] are the only parts that change. Coldout fills in what it knows ([first name], [company], any CSV
column); a bracket that isn't a contact detail, like [one sentence on why their work matters here], is a small
writing task for Claude. Everything outside the brackets is never touched.

Stored in the Campaign columns from the earlier "example emails" setup, so old campaigns keep working:
- example_fidelity 1-3: the first text in example_emails IS the first email, follow_up_example holds the follow-ups.
- example_fidelity 4-5: those texts were only style examples. They are kept as samples for when Claude writes
  the campaign's emails, and never sent to anyone.
A line of dashes (---) separates texts.
"""
import re
import unicodedata
from dataclasses import dataclass, field
from difflib import SequenceMatcher

from app.models import Campaign

SEPARATOR = "\n\n---\n\n"
_SEPARATOR_LINE = re.compile(r"^[ \t]*-{3,}[ \t]*$", re.MULTILINE)
_SUBJECT_LINE = re.compile(r"\A\s*(?:subject|objet|betreff|oggetto)[ \t]*:[ \t]*(.*)(?:\n|\Z)", re.IGNORECASE)
_BRACKET = re.compile(r"\[([^\[\]]{1,500})\]")
_MASK = re.compile("\x00(\\d+)\x00")
# Sentence ends, but not after "Dr." and the like.
_SENTENCE_GAP = re.compile("(?<=[.!?])[ \t]+(?=[\x00\"'«“A-ZÀ-ÖØ-Þ])")
_ABBREVIATION = re.compile(r"\b(?:Dr|Mr|Mrs|Ms|Prof|M|Mme|Hr|Fr|St)\.$")

RIGID = 1
LOOSE = 4


def split(text: str) -> list[str]:
    """Texts separated by a line of dashes. An empty first text is kept: it means "no first email yet"."""
    parts = [p.strip() for p in _SEPARATOR_LINE.split((text or "").replace("\r\n", "\n"))]
    return parts[:1] + [p for p in parts[1:] if p]


def has_separator(text: str) -> bool:
    return bool(_SEPARATOR_LINE.search((text or "").replace("\r\n", "\n")))


def split_subject(text: str) -> tuple[str, str]:
    """("Subject: Hello\\n\\nDear ...") -> ("Hello", "Dear ...")."""
    match = _SUBJECT_LINE.match(text or "")
    return (match.group(1).strip(), text[match.end():].strip()) if match else ("", (text or "").strip())


def has_brackets(text: str) -> bool:
    return bool(_BRACKET.search(text or ""))


def join_subject(subject: str, body: str) -> str:
    subject = " ".join((subject or "").split())
    return f"Subject: {subject}\n\n{body.strip()}" if subject else body.strip()


@dataclass
class EmailTexts:
    subject: str = ""
    first: str = ""
    follow_ups: list[str] = field(default_factory=list)
    samples: list[str] = field(default_factory=list)  # style examples only


def read(campaign: Campaign) -> EmailTexts:
    examples = split(campaign.example_emails)
    follow_ups = [t for t in split(campaign.follow_up_example) if t]
    if campaign.example_fidelity >= LOOSE:
        return EmailTexts(samples=[t for t in examples if t] + follow_ups)
    subject, first = split_subject(examples[0])
    return EmailTexts(subject, first, follow_ups, examples[1:])


def store(campaign: Campaign, subject: str, first: str, follow_ups: list[str]) -> None:
    """Set the campaign's emails; style examples from the earlier setup stay stored behind them."""
    samples = read(campaign).samples
    campaign.example_emails = SEPARATOR.join([join_subject(subject, first), *samples])
    campaign.follow_up_example = SEPARATOR.join(t.strip() for t in follow_ups if t.strip())
    campaign.example_fidelity = RIGID


# ---- Filling in the brackets -------------------------------------------------------------------------------

def bracket_key(name: str) -> str:
    """"[Their first name]" and a CSV column "First_Name" are the same thing."""
    plain = "".join(c for c in unicodedata.normalize("NFKD", name) if not unicodedata.combining(c)).casefold()
    return re.sub(r"[^a-z0-9]", "", re.sub(r"^\s*(?:their|the contact's)\s+", "", plain))


@dataclass
class Gap:
    """One marked spot Claude has to write."""
    number: int
    task: str

    @property
    def marker(self) -> str:
        return f"⟦{self.number}⟧"


def fill(text: str, values: dict[str, str]) -> tuple[str, list[Gap]]:
    """Fill the known brackets. `values`: bracket_key -> value, "" when the contact doesn't have it.

    What is left for Claude: brackets that aren't contact details, and whole sentences that need a detail this
    contact doesn't have ("at [company]" without a company can't be fixed by filling in nothing)."""
    text = text.replace("\r\n", "\n").replace("\x00", "")
    brackets: list[str] = []

    def mask(match: re.Match) -> str:
        brackets.append(" ".join(match.group(1).split()))
        return f"\x00{len(brackets) - 1}\x00"

    gaps: list[Gap] = []

    def add(task: str) -> str:
        gaps.append(Gap(len(gaps) + 1, task))
        return gaps[-1].marker

    def sentence(part: str) -> str:
        names = [brackets[int(i)] for i in _MASK.findall(part)]
        missing = [n for n in names if values.get(bracket_key(n)) == ""]

        def known(match: re.Match, otherwise) -> str:
            name = brackets[int(match.group(1))]
            return values.get(bracket_key(name)) or otherwise(name)
        if not missing:
            return _MASK.sub(lambda m: known(m, lambda name: add(f"Write: {name}")), part)
        shown = _MASK.sub(lambda m: known(m, lambda name: f"[{name}]"), part)
        lead = part[:len(part) - len(part.lstrip())]
        return lead + add(f"Rewrite this so it reads naturally without {', '.join(f'[{n}]' for n in missing)}, "
                          f"which we don't know, changing as little as possible: {shown.strip()}")

    lines = []
    for line in _BRACKET.sub(mask, text).split("\n"):
        out, start = "", 0
        for gap in _SENTENCE_GAP.finditer(line):
            if _ABBREVIATION.search(line[start:gap.start()]):
                continue
            out += sentence(line[start:gap.start()]) + gap.group()
            start = gap.end()
        lines.append(out + sentence(line[start:]))
    return "\n".join(lines), gaps


def insert(text: str, gaps: list[Gap], written: dict[int, str]) -> str:
    """Put Claude's words into the marked spots."""
    for gap in gaps:
        words = written[gap.number].strip()
        if not words:  # nothing to say here: close the hole
            text = re.sub(rf"(?m) {gap.marker}(?=[ .,;:!?]|$)|{gap.marker} ?", "", text, count=1)
            continue
        position = text.index(gap.marker)
        after = text[position + len(gap.marker):]
        if words[-1] in ".!?" and after[:1] in (".", "!", "?"):
            words = words[:-1]
        text = text[:position] + words + after
    return re.sub(r"\n{3,}", "\n\n", text).strip()


# ---- Which words are only for this person --------------------------------------------------------------------

_TOKEN = re.compile(r"\s+|\w+|[^\w\s]")


def personal_spans(template: str, text: str) -> list[list[int]]:
    """[start, end] of the words in a finished email that aren't in the campaign's own text, so the review
    can highlight them. Positions count like JavaScript does. Empty when the email isn't based on it."""
    plain = _BRACKET.sub("\x00", template.replace("\r\n", "\n"))
    ours, theirs = [t for t in re.split(r"(\x00|\s+|[^\w\s])", plain) if t], _TOKEN.findall(text)
    match = SequenceMatcher(None, ours, theirs, autojunk=False)
    if not text.strip() or match.ratio() < 0.35:
        return []
    starts = [0]
    for token in theirs:
        starts.append(starts[-1] + len(token.encode("utf-16-le")) // 2)
    spans: list[list[int]] = []
    for kind, _a, _b, start, end in match.get_opcodes():
        while start < end and theirs[start].isspace():
            start += 1
        while end > start and theirs[end - 1].isspace():
            end -= 1
        if kind != "equal" and end > start:
            if spans and not text_between(theirs, starts, spans[-1][1], starts[start]).strip():
                spans[-1][1] = starts[end]  # one phrase, not a row of single words
            else:
                spans.append([starts[start], starts[end]])
    return spans


def text_between(tokens: list[str], starts: list[int], left: int, right: int) -> str:
    return "".join(t for t, s in zip(tokens, starts) if left <= s < right)
