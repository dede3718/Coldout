"""Check how well the real Jev sorts replies, on made-up examples (no contact data, nothing stored).

Uses the TypeSafe key from Coldout's .env and the exact code Coldout runs during Outlook sync.
Run: python tools/jev_eval.py        (cost: well under one cent)
"""
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from app.services.reply_sorting import OUTCOMES, JevSorter, decide  # noqa: E402

REQUEST = "A 20-minute video interview about how your company sources green coffee, for a research report."
EARLIER = {"subject": "Interview request: coffee value chain research",
           "text": "Dear Ms Rochat, I am a researcher researching the green coffee value chain. "
                   "Would you have 20 minutes for a short video interview in the coming weeks? Best regards, Sam"}
ALL_ROLES = {"new", "contacted", "follow_up", "replied", "your_turn", "their_turn", "agreed", "meeting", "won", "lost"}

# (language, acceptable outcomes, asks to stop, reply text)
CASES = [
    ("english", {"agrees"}, False, "Happy to help! Tuesday or Wednesday afternoon works for me."),
    ("english", {"agrees"}, False, "Sure, send me a calendar invite for next week."),
    ("english", {"question"}, False, "Before I agree, what will the interview be used for and will my name appear anywhere?"),
    ("english", {"question"}, False, "Could you send me the questions in advance?"),
    ("english", {"later"}, False, "Interesting topic, but we're in the middle of harvest season. Please get back to me in November."),
    ("english", {"referral"}, False, "I'm not the right person for this. Please contact my colleague Maria Gomez at maria.gomez@coop.example."),
    ("english", {"declines"}, False, "Thanks for thinking of me, but I don't have time for this at the moment."),
    ("english", {"declines"}, False, "Our company doesn't take part in research, sorry."),
    ("english", {"out_of_office"}, False, "I am out of the office until 20 October with limited access to email."),
    ("english", {"declines"}, True, "Please remove me from your mailing list and do not contact me again."),
    ("english", {"unclear"}, False, "Received."),
    ("english", {"question"}, False, "Is this for a university or for a company?"),
    ("english", {"agrees"}, False, "Count me in. The second week of January is quiet for us, pick a day."),
    ("english", {"agrees", "question"}, False, "Yes, as long as it's under 15 minutes."),
    ("english", {"declines"}, False, "I'd love to, but unfortunately I can't."),
    ("english", {"agrees"}, False, "No problem at all, happy to chat. How about Friday?"),
    ("english", {"referral"}, False, "You should really talk to our head of sourcing instead."),
    ("english", {"agrees"}, False, "Sounds good, let's do Thursday.\n\nCordialement,\nÉlise Rochat\nResponsable achats"),
    ("french", {"agrees"}, False, "Avec plaisir, je suis disponible jeudi après-midi."),
    ("french", {"question"}, False, "Pouvez-vous m'en dire plus sur l'utilisation des résultats ?"),
    ("french", {"declines"}, False, "Merci, mais je ne suis pas intéressé."),
    ("french", {"out_of_office"}, False, "Je suis absent du bureau jusqu'au 15 octobre."),
    ("german", {"agrees"}, False, "Gerne, nächste Woche passt mir gut."),
    ("german", {"declines"}, False, "Leider habe ich dafür keine Zeit."),
    ("german", {"referral"}, False, "Bitte wenden Sie sich an meinen Kollegen Herrn Keller."),
    ("german", {"declines"}, True, "Bitte kontaktieren Sie mich nicht mehr."),
    ("other", {"agrees"}, False, "Volentieri, mi scriva per fissare un orario."),
]


# Referral address picking: (reply text, the address Jev should pick, or None)
REFERRAL_CASES = [
    ("I'm not the right person. Please contact my colleague Maria Gomez at maria.gomez@coop.example.",
     "maria.gomez@coop.example"),
    ("Thanks! I've copied our assistant (office@coop.example). Our head of sourcing, Peter Lang "
     "(p.lang@coop.example), is the one you should talk to.", "p.lang@coop.example"),
    ("Happy to help, you can also reach me directly at ana.private@mail.example.", None),
    ("Bitte wenden Sie sich an Herrn Keller: keller@roesterei.example (in Kopie: info@roesterei.example).",
     "keller@roesterei.example"),
]


# Referral name picking: (reply text, the name Jev should pick, or None)
NAME_CASES = [
    ("I'm not the right person. Please contact my colleague Maria Gomez at maria.gomez@coop.example.", "Maria Gomez"),
    ("You should really talk to Peter Lang, our head of sourcing. He knows this much better than I do.", "Peter Lang"),
    ("Sourcing moved to our Geneva office last year. Ask Ms Keller there.", "Keller"),
    ("Contact Thomas de Vries instead, he runs procurement at Kaffee Handel.", "Thomas de Vries"),
    ("You should really talk to our head of sourcing instead.", None),
    ("Please write to our purchasing team in Zurich, they handle these requests.", None),
]


def check_names(sorter):
    from app.services.referrals import AUTO_PROBABILITY, candidate_emails, candidate_names
    right = 0
    print("\nreferral name picking:")
    for text, expected in NAME_CASES:
        names = candidate_names(text, exclude=["Ana Rochat", "Sam"])
        verdict = sorter.sort(text, "Re: " + EARLIER["subject"], REQUEST, EARLIER,
                              candidate_emails(text, exclude={"ana@coop.example"}), names)
        ok = verdict.referral_name == expected
        right += ok
        action = "added by itself" if verdict.referred_person(AUTO_PROBABILITY) else "asks or nothing"
        print(f"  {text[:58]:<60} picked {verdict.referral_name or 'none':<18} {verdict.referral_name_p:>4.0%} "
              f"{verdict.outcome} {verdict.outcome_p:.0%} {action}  from {names}{'' if ok else '   <-- miss'}")
    print(f"referral name right: {right}/{len(NAME_CASES)}")


def check_referrals(sorter):
    from app.services.referrals import candidate_emails
    right = 0
    print("\nreferral address picking:")
    for text, expected in REFERRAL_CASES:
        verdict = sorter.sort(text, "Re: " + EARLIER["subject"], REQUEST, EARLIER,
                              candidate_emails(text, exclude={"ana@coop.example"}))
        ok = verdict.referral_email == expected
        right += ok
        print(f"  {text[:58]:<60} picked {verdict.referral_email or 'none':<28} {verdict.referral_p:>4.0%}"
              f"{'' if ok else '   <-- miss'}")
    print(f"referral address right: {right}/{len(REFERRAL_CASES)}")


def main():
    from dotenv import load_dotenv
    from app.services.referrals import candidate_emails, candidate_names
    load_dotenv(ROOT / ".env")
    sorter = JevSorter()
    if not sorter.available():
        sys.exit("No TYPESAFE_API_KEY in .env")
    rows, tokens = [], 0
    for language, expected, stop, text in CASES:
        verdict = sorter.sort(text, "Re: " + EARLIER["subject"], REQUEST, EARLIER, candidate_emails(text, set()),
                              candidate_names(text, exclude=["Élise Rochat", "Sam"]))
        tokens += verdict.input_tokens
        decision = decide(verdict, ALL_ROLES)
        # A referral to someone in particular ends the conversation; without a name you have to ask who.
        named = "referral" in expected and "head of sourcing" not in text
        right_roles = {"lost"} if stop or named else {OUTCOMES[o][1] for o in expected}
        rows.append({
            "text": text.split("\n")[0][:60], "language": language, "verdict": verdict, "decision": decision,
            "language_ok": verdict.language == language, "outcome_ok": verdict.outcome in expected,
            "stop_ok": (verdict.stop_p >= 0.5) == stop,
            "auto_ok": decision.role in right_roles if decision.auto else None,
        })
    for r in rows:
        v, d = r["verdict"], r["decision"]
        action = (f"AUTO -> {d.role or 'no move'}" if d.auto else "needs you")
        flag = "" if r["outcome_ok"] and r["language_ok"] else "   <-- miss"
        if d.auto and not r["auto_ok"]:
            flag = "   <-- WRONG AUTO MOVE"
        print(f"{r['text']:<62} {v.language:<8}{v.language_p:>4.0%} {v.outcome:<14}{v.outcome_p:>4.0%} "
              f"stop {v.stop_p:>4.0%}  {action}{flag}")
    n = len(rows)
    english = [r for r in rows if r["language"] == "english"]
    autos = [r for r in rows if r["decision"].auto]
    print()
    print(f"language right:       {sum(r['language_ok'] for r in rows)}/{n}")
    print(f"outcome right:        {sum(r['outcome_ok'] for r in rows)}/{n}"
          f"  (English {sum(r['outcome_ok'] for r in english)}/{len(english)}, "
          f"other languages {sum(r['outcome_ok'] for r in rows if r['language'] != 'english')}/{n - len(english)})")
    print(f"'stop' right:         {sum(r['stop_ok'] for r in rows)}/{n}")
    print(f"acted automatically:  {len(autos)}/{n}, of which correct {sum(bool(r['auto_ok']) for r in autos)}")
    french_german = [r for r in rows if r["language"] in ("french", "german")]
    print(f"French and German acted on: {sum(r['decision'].auto for r in french_german)}/{len(french_german)}")
    sure = [r for r in rows if r["verdict"].outcome_p >= 0.8]
    unsure = [r for r in rows if r["verdict"].outcome_p < 0.8]
    print(f"outcome right when Jev >= 80% sure: {sum(r['outcome_ok'] for r in sure)}/{len(sure)}; "
          f"when < 80%: {sum(r['outcome_ok'] for r in unsure)}/{len(unsure)}")
    print(f"input tokens: {tokens}  cost: ${tokens * 0.042 / 1_000_000:.6f}")
    check_referrals(sorter)
    check_names(sorter)


if __name__ == "__main__":
    main()
