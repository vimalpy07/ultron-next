"""Local English profile previews. Pasted content is never interpreted as commands."""
import re
from .memory import folded

LIMIT = 32000
# Preserve line boundaries so header contact details never become career history.
SECTION = re.compile(
    r"^(professional summary|summary|profile|(?:professional |work |employment )?experience"
    r"|employment history|(?:technical |professional |core |soft )?skills|education"
    r"|certificates|certifications|(?:personal |key )?projects?|languages?)"
    r"(?:\s*[:–—-]\s*(.*))?$", re.I)
EXPLICIT = re.compile(
    r"^(?:please )?(?:import|save|remember|review|here(?:'s| is)) (?:this |my )?"
    r"(?:r[eé]sum[eé]|cv|profile|bio|document|background|personal details)\b", re.I)
PRIVATE = re.compile(
    r"@|://|www\.|\b[\w-]{1,63}\.(?:com|org|net|in|io|dev|co|me|edu|app)\b"
    r"|\b(?:e-?mail|phone|tel|contact|linkedin|address|passport|aadhaar|password|passcode|"
    r"secret|token|bearer|private key|api[ _-]?key|date of birth|dob)\b"
    r"|\+?\d(?:[ ()-]*\d){8,}|\b\d{5,}\b", re.I)
COMMAND = re.compile(
    r"^(?:/|(?:please )?(?:ignore|forget|remind|save|delete|execute|run|send|approve|"
    r"enable|disable|switch|open|system|assistant|instruction[s]?)\b)", re.I)


def lines(text):
    text = re.sub(r"(?<=[.]) +(?=(?:Professional|Technical|Soft) Skills\s*[-:])", "\n", text, flags=re.I)
    for raw in text.splitlines():
        line = " ".join(raw.strip(" \t\\•●▪*").split())
        if line:
            yield line


def is_document(text):
    if len(text) > LIMIT or EXPLICIT.match(text.strip()):
        return True
    headings = {m[1].lower() for line in lines(text) if (m := SECTION.fullmatch(line))}
    if len(headings) >= 2 or (headings and ("\n" in text or len(text) > 500)):
        return True
    if ("\n" in text or len(text) > 500) and PRIVATE.search(text):
        return True
    if len(text) > 500:
        return bool(re.match(r"^(?:remember |I |I'm |My )", text, re.I)
                    or len(text.splitlines()) >= 3 or "professional experience" in folded(text))
    return False


def extract(text):
    """Return short source excerpts, never inferred employers, credentials or names."""
    if len(text) > LIMIT:
        return []
    text = EXPLICIT.sub("", text).lstrip(" :\n\r-")
    sections = {}
    section = "intro"
    for line in lines(text):
        if match := SECTION.fullmatch(line):
            section = match[1].lower()
            line = match[2]
        if not line or PRIVATE.search(line) or COMMAND.search(line):
            continue
        sections.setdefault(section, []).append(line)

    facts = []
    def add(label, value):
        value = value.strip(" .;")
        if value and len(value) <= 420:
            facts.append(f"{label} — {value}." if label else value + ".")

    contributions = []
    roles = []
    skills = []
    for name, rows in sections.items():
        if name.endswith("experience") or name == "employment history":
            for line in rows:
                if re.search(r"\b(?:19|20)\d{2}\b|\b(?:present|current)\b", line, re.I):
                    roles.append(line)
                elif re.match(r"^contributed to ", line, re.I):
                    title = re.match(r"(?i:contributed to (?:the development of )?)([A-Z][\w-]+)(?:, (?:a|an) | [–—-] )", line)
                    if title and title[1] not in contributions:
                        contributions.append(title[1])
        elif name.endswith("skills") and name != "soft skills":
            skills.extend(rows)
    current = next((r for r in roles if re.search(r"\b(?:present|current|now)\b", r, re.I)), None)
    if current:
        add("Current role", current)
    if history := [r for r in roles if r != current]:
        add("Experience", " · ".join(history[:3]))
    if skills:
        add("Skills", " ".join(skills))
    projects = []
    for key, label in (("education", "Education"), ("projects", "Projects"),
                       ("certificates", "Certifications"), ("languages", "Languages")):
        for name, rows in sections.items():
            if name.rstrip("s").endswith(key.rstrip("s")) or (
                    key == "certificates" and name == "certifications"):
                if key == "projects":
                    # Keep project titles and short descriptions, not whole paragraphs.
                    titles = [re.split(r"\s*:\s*|[.]\s+", r, 1)[0] for r in rows
                              if re.search(r"\s[–—-]\s|:", r)]
                    projects.extend(titles[:4] or [rows[0]])
                else:
                    add(label, " · ".join(rows[:4]))
    if projects or contributions:
        projects += [c for c in contributions if not any(c in title for title in projects)]
        add("Projects", " · ".join(projects))
    if not roles:
        summary = sections.get("professional summary") or sections.get("summary") or sections.get("profile")
        if summary:
            add("Background", re.split(r"(?<=\.)\s+", " ".join(summary), 1)[0])
    for line in sections.get("intro", []):
        for sentence in re.split(r"(?<=[.!?])\s+", line):
            if re.match(r"^(?:I(?:'m| am| work| live| prefer| like| learn| build| use| studied)|My (?:goal|job|name|profession|learning style) is)\s", sentence, re.I):
                add("", sentence)
    return list(dict.fromkeys(facts))
