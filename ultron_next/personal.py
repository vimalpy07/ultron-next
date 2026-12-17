"""Profile views are rebuilt from current owner notes, never a second stored copy."""
import re
from dataclasses import dataclass
from .memory import folded

ALL = "profile"
PROFILE_LABELS = {
    "current role": "work", "experience": "experience", "skills": "skills",
    "education": "education", "projects": "projects", "certifications": "certifications",
    "languages": "languages", "background": "background",
}


def profile_topic(text):
    label, sep, _ = text.partition(" — ")
    return PROFILE_LABELS.get(label.lower()) if sep else None


TOPICS = {
    "employer": r"where do i work|who (?:is my employer|do i work for)|my (?:employer|current role)|which company do i work (?:at|for)",
    "skills": r"my (?:professional |technical )?skills|my tech stack|what (?:technologies|skills|tools) (?:do i (?:know|use|have)|am i familiar with)",
    "education": r"my (?:education|qualifications|educational background)|where did i study|what did i study",
    "projects": r"my projects|what projects (?:have i (?:built|worked on)|did i build)",
    "experience": r"my (?:professional |work )?experience|my employment history|where have i worked",
    "languages": r"my languages|what languages do i speak",
    "certifications": r"my (?:certificates|certifications)",
    "background": r"my (?:professional )?background",
    "name": r"my name|what (?:do|should) you call me|என் பெயர்|en peyar|en peru",
    "home": r"where (?:do i live|am i (?:based|living))|my (?:home|city|location)|naan enga|எங்கே வசிக்கிறேன்",
    "origin": r"where am i from|my hometown|my country|my birthplace|my roots",
    "work": r"what (?:do i do|is my (?:job|profession))|my (?:career|occupation|profession|job|livelihood)|work do i do|enna velai|என்ன வேலை",
    "learning": r"how (?:do i|should (?:you|i)) (?:like to |prefer to )?(?:learn|teach|explain|study)|my learning|teach me best|my study style|எப்படி கற்றுக்",
    "preference": r"my (?:likes|preferences|tastes)|what do i (?:like|prefer|enjoy)|enakku enna pidikkum|எனக்கு என்ன பிடிக்கும்",
    "goals": r"my (?:aspirations|ambitions|goals|plans|objectives|dreams)|what (?:am i (?:aiming|working|building|trying)|do i want to (?:do|achieve))",
}
CUES = {
    "name": r"^(?:my name is|call me|i go by|என் பெயர்|en peru)\s",
    "home": r"\b(?:i (?:now )?live in|i(?:'m| am) based in|my (?:city|home) is|i moved to)\b|வசிக்கிறேன்",
    "origin": r"\b(?:from|born in|grew up in|hometown)\b|என் ஊர்",
    "work": r"\b(?:i work|i(?:'m| am) (?:a|an) |my job|developer|engineer|teacher|designer|programmer|profession|occupation|career)\b|வேலை",
    "learning": r"\b(?:learn\w*|study\w*|explain\w*|explanations?|examples?|teaching|taught|tutorials?)\b|கற்ற|உதாரண",
    "preference": r"\b(?:prefer\w*|like|love|enjoy|favo[u]?rite)\b|பிடிக்கும்",
    "goals": r"\b(?:goal|plan|aspire|want to|aim|building|working on|dream|hope to)\b|இலக்கு",
}


def intent(text):
    q = folded(text).replace("’", "'").strip(" .?!")
    q = re.sub(r"^(?:hey |hi )?(?:ultron[, ]+)?(?:please )?", "", q)
    q = re.sub(r"^(?:who are you[, ]+(?:and )?|can you |could you )", "", q)
    if re.fullmatch(
        r"(?:tell me |show me |share )?(?:everything|all|anything|what|how much|what else)(?: that)? "
        r"(?:(?:do |can |did |have )?you(?:'ve)? (?:know|remember|recall|learned|learnt|saved)|is saved) about me"
        r"|(?:tell me |show me )?(?:all |everything |more )?about (?:me|myself)"
        r"|(?:describe|summarize|summarise) me(?: based on (?:your |my )?(?:notes|memories))?"
        r"|who am i(?: to you)?|what do you remember|(?:show |summarize |summarise )?(?:my |me my )profile"
        r"|(?:what|which) (?:information|details|memories|facts) do you (?:have|remember|know) about me"
        r"|(?:enna|en|ennai) (?:pathi|patthi|patti|patri) (?:unakku |unaku )?(?:enna |ellam |laam |theriyum |sollu )*(?:theriyum|sollu|theriyuma|nyabagam irukku)"
        r"|என்னை(?:ப்)? பற்றி(?: உனக்கு| உங்களுக்கு)? (?:என்ன|என்னென்ன|என்னவெல்லாம்|என்ன எல்லாம்) தெரியு(?:ம்|மா)"
        r"|என்னை(?:ப்)? பற்றி (?:சொல்|சொல்லு|கூறு)|நான் யார்|naan yaar", q):
        return ALL
    # Narrow questions get only the relevant facts. Do not intercept unrelated tasks.
    if re.fullmatch(r"(?:what|which) (?:kind of )?(?:work|job) do i do|how do i earn a living", q):
        return "work"
    if len(q) <= 90:
        for topic, pattern in TOPICS.items():
            if re.fullmatch(r"(?:what(?:'s| is| are| kind of)? |tell me (?:about )?|describe |what do you remember about |what do you know about |remind me of )?(?:" + pattern +
                            r")(?: best| for a living| to me| things to me| style| preferences| towards| on| to achieve| to build| என்ன| enna)?", q):
                return topic
    return None


def personal_search(text):
    return bool(re.search(r"\b(?:my|mine|about me|do i|am i|did i|have i|enakku|enna pathi|ennoda)\b|என்", folded(text)))


def sentences(text):
    # Keep the original wording, including names, dates and initials.
    return [p.strip() for p in re.split(r"(?<=[.!?])\s+(?=(?:I\b|I['’]m\b|My\b|Call me\b|என்|நான்))", text, flags=re.I) if p.strip()]


def field(text):
    if profile_topic(text) == "work":
        return "work"
    value = folded(text).replace("’", "'").rstrip(".!")
    if re.match(r"^(?:my name is|call me|i go by) ", value):
        return "name"
    if re.match(r"^(?:i (?:now )?live in|i(?:'m| am) based in|my (?:city|home) is|i moved to) ", value):
        return "home"
    if re.match(r"^(?:i(?:'m| am) from|my hometown is) ", value):
        return "origin"
    if re.match(r"^(?:i work as|my job is|my profession is) ", value) or re.fullmatch(
            r"i(?:'m| am) (?:a|an) (?:[a-z]+ ){0,2}(?:developer|teacher|engineer|designer|programmer|student|doctor|writer)", value):
        return "work"
    if re.match(r"^(?:i prefer learning|i learn best|my learning style is) ", value):
        return "learning"
    return None


def matches(topic, text, kind):
    if topic == ALL:
        return True
    section = profile_topic(text)
    if section:
        return (topic in {section, "background"} or
                (section == "work" and topic in {"employer", "experience"}))
    if topic == "employer":
        return bool(re.search(r"\bi work (?:at|for) ", text, re.I))
    if topic not in CUES:
        return False
    return bool( (topic == "preference" and kind == "preference")
                or (topic == "goals" and kind in {"goal", "intention"})
                or re.search(CUES[topic], folded(text).replace("’", "'")))


def address(text, owner):
    value = text.replace("’", "'").strip()
    if owner and re.match(re.escape(owner) + r"\s", value, re.I):
        verbs = {"is":"are", "has":"have", "prefers":"prefer", "likes":"like",
                 "wants":"want", "works":"work", "lives":"live", "enjoys":"enjoy"}
        rest = value[len(owner):].strip()
        verb, _, detail = rest.partition(" ")
        if verb.lower() in verbs and detail:
            return "You " + verbs[verb.lower()] + " " + detail
    if not re.match(r"^(?:I\b|I'm\b|My\b|Call me\b)", value, re.I):
        return value
    for pat, repl in [(r"^call me ", "You go by "), (r"\bI'm\b", "you're"),
                      (r"\bI am\b", "you are"), (r"\bI was\b", "you were"),
                      (r"\bI've\b", "you've"), (r"\bI'll\b", "you'll"),
                      (r"\bI\b", "you"), (r"\bmy\b", "your"), (r"\bme\b", "you"),
                      (r"\bmyself\b", "yourself")]:
        value = re.sub(pat, repl, value, flags=re.I)
    return value[:1].upper() + value[1:]


def profile_parts(text, owner):
    """Separate coordinated owner facts only for display. Leave the source intact."""
    parts = []
    for sentence in sentences(text):
        named = owner and re.match(re.escape(owner) + r"\s", sentence, re.I)
        if not named and not re.match(r"^I(?:['’]m)?\s", sentence, re.I):
            parts.append(sentence)
            continue
        clauses = re.split(
            r"(?:,\s*(?:and\s+)?|\s+and\s+|;\s*)"
            r"(?=(?:I\s+)?(?:prefers?|likes?|enjoys?|learns?|lives?|wants?|works?)\s|I['’]m\s|I am\s)",
            sentence, flags=re.I)
        for index, clause in enumerate(clauses):
            if index and not re.match(r"^I\b", clause, re.I):
                verb, detail = clause.split(None, 1)
                clause = "I " + verb.lower().removesuffix("s") + " " + detail
            # A trailing project phrase can belong to an occupation description.
            role, marker, project = clause.partition(" building ")
            if (marker and project and re.search(
                    r"\b(?:developer|engineer|designer|programmer|student|teacher)(?: from [\w -]+)?$",
                    role, re.I)):
                parts.extend([role, "I'm building " + project])
            else:
                parts.append(clause)
    return parts


def render(owner, rows, topic, language, scope):
    seen, used, facts, slots = set(), [], [], {}
    for row in rows:
        if profile_topic(row["text"]):
            parts = [row["text"]]
        else:
            parts = (sentences(row["text"]) if language in {"tamil", "tanglish"}
                 else profile_parts(row["text"], owner))
        # A single notebook category cannot classify every clause in a mixed note.
        kind = row["kind"] if len(parts) == 1 else "fact"
        for part in parts:
            key = folded(part).rstrip(".!")
            if key in seen or not matches(topic, part, kind):
                continue
            seen.add(key)
            slot = field(part)
            if slot:
                slots.setdefault(slot, []).append(part)
            facts.append((slot, part))
            if row["id"] not in used:
                used.append(row["id"])
    tamil = language == "tamil"
    tanglish = language == "tanglish"
    lines = []
    if topic in {ALL, "name"} and "name" not in slots and scope == "personal":
        lines.append(f"உங்கள் பெயர் {owner}." if tamil else
                     f"Unga peyar {owner}." if tanglish else f"You're {owner}.")
    def order(item):
        slot, part = item
        if slot == "name":
            return 0
        if slot in {"home", "origin", "work"} or matches("work", part, ""):
            return 1
        if matches("goals", part, ""):
            return 2
        return 3
    facts.sort(key=order)
    conflicts = {k for k, values in slots.items() if len(values) > 1}
    if facts:
        if tamil:
            lines.append("நீங்கள் சேமித்த குறிப்புகள்")
        elif tanglish:
            lines.append("Neenga save panna kurippugal")
        elif scope != "personal":
            lines.append("From your current project notes")
        for slot, part in facts[:24]:
            if slot in conflicts:
                continue
            value = address(part, owner) if not tamil else part
            lines.append(value if value.endswith((".", "!", "?")) else value + ".")
        if conflicts:
            lines.append("சில குறிப்புகள் முரண்படுகின்றன. Memory பகுதியில் சரிபார்க்கவும்." if tamil else
                         "Some notes disagree. Please check these in Memory before I rely on them.")
            lines.extend("• " + text for key in sorted(conflicts) for text in slots[key][:3])
        if len(facts) > 24:
            lines.append("More notes are available in Memory.")
    elif not lines or topic == ALL:
        lines.append("இதைப் பற்றி சேமித்த குறிப்புகள் இல்லை." if tamil else
                     "Idha pathi saved notes illa." if tanglish else
                     "I don't have any saved details about that in this notebook yet.")
    return "\n".join(lines), used


@dataclass(frozen=True)
class Update:
    rows: list
    previous: dict | None = None


def proposal(line):
    """Only explicit owner statements, preserving the text for review."""
    text = re.sub(r"^(?:ultron[ ,]+)?(?:please )?", "", line.strip(), flags=re.I)
    suffix = re.search(r"\s+(?:please )?remember (?:this|that|all (?:of )?this)(?: about me)?[.!]*$", text, re.I)
    leading = re.match(r"remember (?:that )?", text, re.I)
    correction = re.match(r"(?:actually[, ]+|correction[: ,]+|update my profile[: ,]+)", text, re.I)
    if not (suffix or correction or leading) or "?" in text:
        return None
    body = text[:suffix.start()].strip() if suffix else text
    if leading or correction:
        body = body[(leading or correction).end():].strip()
    if not body or re.search(r"\b(?:remind me|set a reminder|enable observation|turn on check.ins)\b", body, re.I):
        return None
    parts = sentences(body)
    if correction and (len(parts) != 1 or not field(body)):
        return None
    if suffix or len(parts)>1 or field(body) or correction:
        return parts
    return None
