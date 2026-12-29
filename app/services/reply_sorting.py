"""Sorting replies with Jev (TypeSafe): what the contact answered, in which language, and whether to act.

Jev only answers three narrow questions about one reply. Everything else is plain code here:
- English, French and German replies Jev is sure about move automatically (undoable, shown as "Jev" in the
  history).
- Any other language, or anything Jev is unsure about, waits in "Replied" with Jev's suggestion.
- "Talk to X instead": the person who says so is declined and X becomes a new contact (see referrals.py).
"""
from dataclasses import dataclass

from app.services import jev

MODEL = "jev-latest"
PRICE_PER_INPUT_TOKEN = 0.042 / 1_000_000  # USD; output tokens are free

# Thresholds (probabilities from 0 to 1). Start strict; they can be tuned once we see how Jev does.
AUTO_OUTCOME = 0.80   # sure enough about what they answered
STOP_YES = 0.80       # "please stop contacting me"
STOP_MAYBE = 0.30     # possibly asks to stop -> always ask the user
SUGGEST_PERSON = 0.60  # sure enough who they refer you to, to suggest that person
AUTO_PERSON = 0.80     # ... and to add them without asking

LANGUAGES = {"english": "English", "french": "French", "german": "German", "other": "another language"}

# label -> (what it means for Jev, stage job to move to, words for the user). Order matters little but the
# catch-all goes last (Jev leans slightly towards the first options).
OUTCOMES = {
    "question": ({"what": "Asks a question, asks for more information, or sets a condition before deciding",
                  "examples": ["What would the interview be used for?", "Can you send the questions first?"]},
                 "your_turn", "asks something before deciding"),
    "agrees": ({"what": "Says yes to the request, even if the exact time still has to be found",
                "examples": ["Happy to help, when suits you?", "Sure, let's talk next week."]},
               "agreed", "agrees"),
    "later": ({"what": "Interested but not now: asks to be contacted again later or after a date",
               "not_for": "A clear yes with a proposed time (that is agrees)"},
              "your_turn", "says not now, maybe later"),
    "referral": ({"what": "Points to another person or team who should be contacted instead",
                  "examples": ["My colleague Ana handles this, ana@coop.example"]},
                 "your_turn", "refers you to someone else"),
    "declines": ({"what": "Says no: not interested, no time, not the right person, without naming anyone else"},
                 "lost", "declines"),
    "out_of_office": ({"what": "An absence notice: out of office, on leave, away until a date"},
                      None, "is out of office"),
    "unclear": ({"what": "None of the above, unrelated to the request, or impossible to tell"},
                "replied", "is unclear"),
}


@dataclass
class Verdict:
    language: str
    language_p: float
    outcome: str
    outcome_p: float
    stop_p: float
    model: str = MODEL
    input_tokens: int = 0
    referral_email: str | None = None  # the address Jev picked as "the person to contact instead"
    referral_p: float = 0.0
    referral_name: str | None = None   # ... and their name, when the reply gives one
    referral_name_p: float = 0.0

    @property
    def cost_usd(self) -> float:
        return self.input_tokens * PRICE_PER_INPUT_TOKEN

    @property
    def names_someone(self) -> bool:
        """They refer you to a particular person, even if Jev isn't sure which one."""
        return self.outcome == "referral" and bool(self.referral_email or self.referral_name)

    def referred_person(self, min_p: float) -> tuple[str, str] | None:
        """(email or "", name or "") of the person they send you to, if Jev is at least this sure of either."""
        if self.outcome != "referral":
            return None
        email = self.referral_email if self.referral_email and self.referral_p >= min_p else ""
        name = self.referral_name if self.referral_name and self.referral_name_p >= min_p else ""
        if self.referral_email and not email:
            return None  # an address is given but it's unclear whose: don't fall back to the name alone
        return (email, name) if email or name else None

    def summary(self) -> str:
        """e.g. "agrees (93%)"."""
        return f"{OUTCOMES[self.outcome][2]} ({round(self.outcome_p * 100)}%)"


@dataclass
class Decision:
    auto: bool                 # act without asking
    role: str | None           # stage job to move to; None = don't move (out of office)
    reason: str                # plain words, shown with the reply
    add_person: bool = False   # also add the person they refer you to


def decide(verdict: Verdict | None, available_roles: set[str], error: str | None = None) -> Decision:
    """Plain rules on top of Jev's answers. Never acts on uncertain replies.
    The reason says why (shown as "needs your decision: <reason>" when not automatic)."""
    if verdict is None:
        return Decision(False, "replied", error or "Jev isn't set up (add the TypeSafe key in Settings)")
    if verdict.language not in ("english", "french", "german"):
        return Decision(False, "replied", "written in another language")
    if STOP_MAYBE <= verdict.stop_p < STOP_YES:
        return Decision(False, "replied", "they may be asking not to be contacted")
    if verdict.stop_p >= STOP_YES:
        return Decision(True, "lost", "asked not to be contacted again")
    if verdict.outcome_p < AUTO_OUTCOME:
        return Decision(False, "replied", f"Jev isn't sure ({round(verdict.outcome_p * 100)}%)")
    if verdict.names_someone and verdict.referred_person(AUTO_PERSON) is None:
        return Decision(False, "replied", "Jev isn't sure who they refer you to")
    role = suggested_role(verdict)
    if role is None:
        return Decision(True, None, f"out-of-office reply ({round(verdict.outcome_p * 100)}%)")
    if role == "replied":
        return Decision(False, "replied", f"the reply {verdict.summary()}")
    if role not in available_roles:
        return Decision(False, "replied", f"Jev: {verdict.summary()}, but this campaign has no stage for that")
    return Decision(True, role, f"Jev: {verdict.summary()}", add_person=verdict.names_someone)


def suggested_role(verdict: Verdict | None) -> str | None:
    """What Jev would do if you agree, for the buttons in Replied."""
    if verdict is None:
        return None
    if verdict.stop_p >= STOP_YES:
        return "lost"
    if verdict.names_someone:
        return "lost"  # you go on with the other person. When nobody is named, you still have to ask who.
    return OUTCOMES[verdict.outcome][1]


class JevSorter:
    """Asks Jev about one reply. Tests replace this with a fake via app.state.reply_sorter."""

    def __init__(self, transport=None):
        self._transport = transport  # tests: a fake network

    def available(self) -> bool:
        return bool(jev.api_key())

    def sort(self, reply_text: str, subject: str, request: str, earlier_email: dict | None,
             candidates: list[str] | None = None, names: list[str] | None = None) -> Verdict:
        """candidates, names: email addresses and names found in the reply by code; Jev only picks among them
        (or none)."""
        import typesafe_sdk
        from typesafe_sdk import Choice, Noul
        state = {"reply": {"subject": subject, "text": reply_text},
                 "request_they_are_answering": request or "a short conversation with the sender"}
        if earlier_email:
            state["earlier_email_from_sender"] = earlier_email
        questions = {
            "language": Choice(
                instructions="In which language is `reply.text` written? Ignore names, email addresses and "
                             "signatures; judge the sentences.",
                criteria={key: label for key, label in LANGUAGES.items()}),
            "outcome": Choice(
                instructions="`reply.text` is a contact's answer to an email asking them for "
                             "`request_they_are_answering`. What do they answer?",
                criteria={key: meaning for key, (meaning, _role, _words) in OUTCOMES.items()}),
            "stop": Noul(instructions="Does `reply.text` ask the sender to stop contacting them, for example "
                                      "to remove them from a list or not to email again?"),
        }
        labels = {f"address_{i + 1}": address for i, address in enumerate(candidates or [])}
        if labels:  # asked in the same request: costs nothing extra in time
            questions["referral_email"] = Choice(
                instructions="`reply.text` may suggest contacting another person instead of its author. Which "
                             "email address belongs to that suggested person?",
                criteria={**labels, "none": "None of these: no other person is suggested, or the address is the "
                                            "author's own, a generic one, or someone merely copied in"})
        name_labels = {f"name_{i + 1}": name for i, name in enumerate(names or [])}
        if name_labels:
            questions["referral_name"] = Choice(
                instructions="`reply.text` may suggest contacting another person instead of its author. Which of "
                             "these is that suggested person's name?",
                criteria={**name_labels, "none": "None of these: no other person is suggested, or it is the author, "
                                                 "a company, a place or an ordinary word"})
        try:
            with typesafe_sdk.TypeSafeClient(api_key=jev.api_key(), model=MODEL, timeout=20,
                                             retry=typesafe_sdk.RetryPolicy(max_retries=1),
                                             transport=self._transport) as client:
                response = client.system_one(state=state, questions=questions)
        except typesafe_sdk.TypeSafeAuthenticationError:
            raise jev.JevError("TypeSafe rejected the key (check it in Settings)")
        except typesafe_sdk.TypeSafeRateLimitError:
            raise jev.JevError("TypeSafe is busy (rate limit)")
        except typesafe_sdk.TypeSafeAPIConnectionError:
            raise jev.JevError("can't reach TypeSafe")
        except typesafe_sdk.TypeSafeError as e:
            raise jev.JevError(f"TypeSafe had a problem ({type(e).__name__})")
        language, outcome = response.choices["language"], response.choices["outcome"]
        referral = response.choices.get("referral_email") if labels else None
        named = response.choices.get("referral_name") if name_labels else None
        return Verdict(language=language.choice, language_p=language.probabilities[language.choice],
                       outcome=outcome.choice, outcome_p=outcome.probabilities[outcome.choice],
                       stop_p=response.nouls["stop"].noul, model=response.model or MODEL,
                       input_tokens=(response.usage.input_tokens or 0) if response.usage else 0,
                       referral_email=labels.get(referral.choice) if referral else None,
                       referral_p=referral.probabilities[referral.choice] if referral else 0.0,
                       referral_name=name_labels.get(named.choice) if named else None,
                       referral_name_p=named.probabilities[named.choice] if named else 0.0)
