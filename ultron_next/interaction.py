"""Conservative local interpretation of owner input. Never parse assistant output."""
from .presentation import write as print
import re
from time import monotonic
from pydantic import ValidationError

from .contracts import Note, Correction
from .memory import folded
from .documents import extract, LIMIT
from .personal import Update, field, sentences, proposal


COMMANDS = {
    "/continuity on": ("enable conversation memory", "remember our conversations", "turn on conversation memory"),
    "/continuity off": ("disable conversation memory", "stop remembering our conversations", "turn off conversation memory"),
    "/continuity status": ("is conversation memory on", "conversation memory status"),
    "/help": ("show commands", "show me the commands", "show advanced controls"),
    "/focus study": ("i'm studying", "i'm going to study", "i am studying", "i am going to study",
                     "i'm studying now", "i'm going to study now", "i am going to study now", "study mode"),
    "/focus work": ("i'm working", "i am working", "i need to focus", "i'm busy", "do not disturb"),
    "/focus meeting": ("i'm in a meeting", "i am in a meeting", "i'm on a call", "i have a meeting now"),
    "/focus off": ("i'm free", "i'm free now", "i am free now", "i'm done studying", "my meeting is over",
                   "the meeting is over", "end focus mode", "i'm done working"),
    "/focus status": ("how long have i been studying", "how long have i been working", "focus status"),
    "/memories": ("what do you know about me", "what do you remember about me", "what do you remember",
                  "show my memories", "show my notes"),
    "/context on": ("you can observe my work activity", "enable observation", "turn on observation",
                    "observe my work activity"),
    "/context off": ("stop observing", "stop observing me", "disable observation", "turn off observation"),
    "/context status": ("are you observing me", "what can you see"),
    "/initiative on": ("feel free to remind me about important things", "enable check-ins",
                       "turn on check-ins", "check in with me"),
    "/initiative off": ("stop checking in", "turn off check-ins", "disable check-ins"),
    "/initiative snooze": ("snooze check-ins", "give me an hour"),
    "/initiative daily": ("enable daily conversations", "start conversations with me", "enable daily greetings"),
    "/initiative notes": ("only follow up on notes", "disable daily conversations", "stop daily greetings"),
    "/initiative morning": ("check in in the morning", "check in mornings", "check in with me in the morning"),
    "/initiative afternoon": ("check in afternoons", "check in with me in the afternoon"),
    "/initiative evening": ("check in evenings", "check in with me in the evening"),
    "/initiative anytime": ("check in anytime", "reset check-in hours"),
    "/initiative status": ("are check-ins on", "check-in status"),
    "/status": ("show my settings", "what are my settings"),
    "/personal": ("switch to personal", "open my personal notebook"),
    "/checkin": ("what should i work on next", "what did i leave unfinished"),
    "/new": ("start a new chat", "start a new conversation"),
    "/style focused": ("keep your replies short", "be concise", "keep it short"),
    "/style playful": ("be playful", "use a playful tone"),
    "/style balanced": ("use a balanced tone", "use your usual tone"),
    "/language auto": ("match my language", "use automatic language"),
}
PHRASES = {phrase: cmd for cmd, phrases in COMMANDS.items() for phrase in phrases}
CONFIRM = {
    "/continuity on": ("Save up to 100 short excerpts of your typed local messages about progress and decisions "
                       "in this notebook across restarts? Excerpts can include personal details. Review or forget "
                       "them in Memory. Automatic filtering can miss sensitive information."),
    "/context on": "Allow local checks of foreground app, time since input and Windows notification state for this session?",
    "/initiative on": "Allow one local check-in per 24 hours across restarts? This may show unfinished notes on screen.",
    "/initiative daily": "Allow a daily conversation starter when personal check-ins have no note to suggest?",
    "/new": "Clear this conversation's recent messages?",
}


def classify(text):
    value = folded(text)
    for prefix, kind in (("i prefer ", "preference"), ("i like ", "preference"), ("i learn best ", "preference"),
                         ("my goal is ", "goal"), ("i plan to ", "intention"),
                         ("i will ", "intention"), ("i promised to ", "intention"),
                         ("i need to finish ", "unfinished"), ("i stopped ", "unfinished"), ("i left off ", "unfinished")):
        if value.startswith(prefix):
            return kind
    return "fact"


class Dialogue:
    def __init__(self, clock=monotonic):
        self.clock = clock
        self.pending = None

    def propose(self, scope, action, question):
        self.pending = (scope, self.clock() + 90, action)
        print(question, "Reply yes or no within 90 seconds.")
        return None

    def review(self, scope, parts, client):
        if len(parts) > 8:
            print("Please save at most eight details at once.")
            return None
        try:
            entries = [Note(scope=scope, kind=classify(text), text=text).model_dump() for text in parts]
        except ValidationError:
            print("I skipped that group. Keep each detail short and omit sensitive information.")
            return None
        saved = client.post("/v1/memories/search", json=dict(scope=scope)).raise_for_status().json()
        existing = [(part, row) for row in saved if row["kind"] != "discussion" for part in sentences(row["text"])]
        known = {folded(part).rstrip(".!") for part, _ in existing}
        additions, replacements, fields = [], [], set()
        for entry in entries:
            text = entry["text"]
            key = folded(text).rstrip(".!")
            if key in known:
                continue
            known.add(key)
            slot = field(text)
            matches = [(part, row) for part, row in existing if slot and field(part) == slot]
            if len(matches) > 1 or (slot and slot in fields):
                print("Those details conflict. Please review the matching notes in Memory.")
                return None
            fields.add(slot)
            if matches:
                old, row = matches[0]
                replacement = row["text"].replace(old, text.rstrip(".!") + ".", 1)
                try:
                    Correction(scope=scope, text=replacement)
                except ValidationError:
                    print("Review this change in Memory before saving.")
                    return None
                replacements.append((row, replacement))
            else:
                additions.append(entry)
        if replacements:
            if additions or len(replacements)>1:
                print("Please correct the existing details separately before adding more notes.")
                return None
            old, new = replacements[0]
            return self.propose(scope, Update([new], old),
                                f"Replace {old['text']!r} with {new!r} in {scope}?")
        if not additions:
            print("You already have those details saved here.")
            return None
        preview = "\n".join(f"- {row['text']}" for row in additions)
        return self.propose(scope, Update(additions), f"Save these details in {scope}?\n{preview}\n")

    def review_document(self, line, client):
        if len(line) > LIMIT:
            print("Please paste a shorter section of up to 32,000 characters. Nothing was saved.")
            return
        parts = extract(line)
        if not parts:
            print("No safe profile details found. Try separate headings like Work Experience, Skills and Education. Nothing saved.")
            return
        saved = client.post("/v1/memories/search", json={"scope":"personal"}).raise_for_status().json()
        known = {folded(p).rstrip(".!") for row in saved if row["kind"] != "discussion" for p in sentences(row["text"])}
        slots = {field(p) for p in known} - {None}
        entries = []
        skipped = 0
        for text in parts:
            key = folded(text).rstrip(".!")
            if key in known:
                continue
            slot = field(text)
            if len(entries) >= 8 or (slot and slot in slots):
                skipped += 1
                continue
            try:
                entry = Note(scope="personal", kind=classify(text), text=text)
            except ValidationError:
                skipped += 1
                continue
            known.add(key)
            slots.add(slot)
            entries.append(entry.model_dump())
        if skipped:
            print("Some details were skipped. Review existing facts in Memory or submit smaller sections.")
        if not entries:
            print("No new details to save. Check Memory for existing notes.")
            return
        preview = "\n".join("- " + row["text"] for row in entries)
        return self.propose("personal", Update(entries),
                            "Profile review. Check each excerpt for accuracy and privacy.\n" +
                            preview + "\nSave only these details in your personal notebook?")

    def route(self, line, client, checks):
        scope = checks.scope
        text = re.sub(r"^(?:ultron[ ,]+)?(?:please )?", "", line, flags=re.I).strip()
        key = folded(text).replace("’", "'").rstrip(".!").strip()
        pending, self.pending = self.pending, None
        if pending and key in {"yes", "yes please", "confirm", "no", "cancel", "no thanks"}:
            old_scope, deadline, action = pending
            if key in {"no", "cancel", "no thanks"} or old_scope != scope or self.clock() >= deadline:
                print("Cancelled. Nothing changed.")
                return None
            if isinstance(action, Update):
                if action.previous:
                    row = action.previous
                    response = client.patch("/v1/memories/" + row["id"], params={"expected":row["updated"]},
                                            json={"scope":scope,"text":action.rows[0]})
                    if response.is_success:
                        checks.selection = None
                        print("Note updated. Recent local chat cleared for", scope)
                    else:
                        print("Could not apply the correction. Review the current note in Memory.")
                else:
                    response = client.post("/v1/memories/group", json={"entries":action.rows})
                    if response.is_success:
                        count = len(action.rows)
                        print("Saved one detail." if count == 1 else f"Saved {count} details.")
                    else:
                        print("Could not save the group. Review your notebook.")
                return None
            if isinstance(action, tuple):
                note_id, updated = action
                response = client.delete("/v1/memories/" + note_id,
                                         params={"scope": scope, "expected": updated})
                checks.selection = None
                print("Note forgotten. Recent local chat cleared." if response.is_success
                      else "Could not forget this note. Review your notes again.")
                return None
            return action
        if not text or line.startswith("/"):
            return line
        parts = proposal(line)
        if parts:
            return self.review(scope, parts, client)
        question = key.endswith("?")
        command = PHRASES.get(key.rstrip("?").strip())
        if question:
            return command if command in {"/continuity status", "/help", "/status", "/memories", "/context status", "/focus status",
                                           "/initiative status", "/checkin"} else line
        timed = re.fullmatch(r"(.+) for ([0-9]{1,4}) (minute|hour)s?", key)
        if timed and PHRASES.get(timed[1]) in {"/focus meeting", "/focus work", "/focus study"}:
            duration = int(timed[2]) * (60 if timed[3] == "minute" else 3600)
            if not 0 < duration <= 86400:
                print("Choose a focus duration between one minute and one day.")
                return None
            checks.context.set_focus(PHRASES[timed[1]].split()[1], duration)
            print(checks.context.describe())
            return None
        if command in CONFIRM:
            return self.propose(scope, command, CONFIRM[command])
        if command:
            return command
        if checks.selection:
            if key in {"ask me tomorrow", "check back tomorrow", "revisit this tomorrow"}:
                return "/followup tomorrow"
            if key in {"i finished this", "mark this finished", "i completed this"}:
                return "/followup done"
            if key in {"skip this", "skip this check-in", "stop asking about this"}:
                return "/followup skip"
        if checks.selection and key in {"continue", "let's continue", "continue where we left off"}:
            return "/continue"
        match = re.fullmatch(r"(?:speak|talk|reply|respond)(?: to me)? in (english|tamil|tanglish)", key)
        if match:
            return "/language " + match[1]
        match = re.fullmatch(r"(?:switch to|open) project ([a-z0-9_-]{1,40})", key)
        if match:
            return "/project " + match[1]
        match = re.fullmatch(r"remind me in ([0-9]{1,8}) (second|minute|hour|day)s? to (.+)", text, re.I)
        if match:
            delay = int(match[1]) * {"second":1, "minute":60, "hour":3600, "day":86400}[match[2].lower()]
            if not 0 < delay <= 99999999 or len(match[3]) > 1000:
                print("Choose a shorter reminder and a positive delay.")
                return None
            return self.propose(scope, f"remind {delay} {match[3]}",
                                f"Remind you in {delay} seconds to {match[3]!r}?")
        if key.startswith("remind me "):
            print("Try 'Remind me in 20 minutes to stretch'. No reminder scheduled.")
            return None
        match = re.fullmatch(r"forget (?:what i told you about |my note about |about |that )?(.+)", text, re.I)
        if match:
            query = folded(match[1]).rstrip(".!")
            if query in {"this", "it", "that", "everything", "all", "me"} or len(query) < 3:
                print("Which note? Say 'forget my note about' followed by a specific phrase.")
                return None
            result = client.post("/v1/memories/search", json={"scope": scope, "query": query})
            rows = [n for n in result.json() if query in folded(n["text"])] if result.is_success else []
            if len(rows) != 1:
                print("I need one matching note. Try a more specific phrase. Nothing changed.")
                return None
            row = rows[0]
            return self.propose(scope, (row["id"], row["updated"]),
                                f"Forget {row['text']!r} in {scope} and clear recent local chat there?")
        match = re.fullmatch(r"remember (?:that )?(.+)", text, re.I)
        value = match[1] if match else text
        kind = classify(value)
        if match or kind != "fact":
            try:
                note = Note(scope=scope, text=value, kind=kind)
            except ValidationError:
                print("I skipped that note. Keep it short and omit sensitive information.")
                return None
            return self.propose(scope, f"/remember {kind} {note.text}",
                                f"Save {note.text!r} in {scope} under {kind}?")
        return line
