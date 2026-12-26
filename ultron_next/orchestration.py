"""One short-lived proposal per local console. No execution from model text."""
from .presentation import write as print
from datetime import datetime, timedelta, timezone
import re
from time import monotonic
from uuid import uuid4

import httpx
from pydantic import ValidationError

from .contracts import Correction
from .interaction import classify
from .documents import is_document
from .continuity import request as discussion_request
from .knowledge import lookup as memory_lookup
from .memory import folded
from .personal import intent, proposal
from .planning import Plan, Step

YES = {"yes", "yes please", "approve", "confirm", "aama", "aamam", "seri", "\u0b86\u0bae\u0bcd", "\u0b9a\u0bb0\u0bbf"}
NO = {"no", "no thanks", "cancel", "stop", "vendam", "illa", "\u0b87\u0bb2\u0bcd\u0bb2\u0bc8", "\u0bb5\u0bc7\u0ba3\u0bcd\u0b9f\u0bbe\u0bae\u0bcd"}
MIXED = re.compile(r"\b(and|then|also|plus|afterwards|apram|appuram|mattum|after that|followed by)\b|[;,]|\u0bae\u0bb1\u0bcd\u0bb1\u0bc1\u0bae\u0bcd", re.I)
CONTROL = re.compile(r"\b(remind|reminder|remember|save|focus|work|study|studying|meeting|memorize|"
                     r"switch|quiet|speak|reply|respond|concentrate|store|note|tamil|tanglish|language|"
                     r"interrupt|disturb|alert|notify|ping|nudge|minutes?|hours?|forgetting|jot|preferences?|tone|concise|playful|pannu|padikka|nyabagam|sollu|pesu|pannunga|sollunga|venum|padikren)\b|[\u0b80-\u0bff]", re.I)


def delay(text):
    match = re.fullmatch(r"(?:in )?([0-9]{1,8})\s*(s|secs?|seconds?|m|mins?|minutes?|nimisham|"
                         r"\u0ba8\u0bbf\u0bae\u0bbf\u0b9f(?:\u0bae\u0bcd|\u0b99\u0bcd\u0b95\u0bb3\u0bcd)|h|hrs?|hours?|days?)", text)
    if match:
        factor = {"s": 1, "h": 3600, "d": 86400}.get(match[2][0], 60)
        return int(match[1]) * factor
    return 0


def describe(step):
    duration = f"{step.seconds//60} minutes" if step.seconds % 60 == 0 else f"{step.seconds} seconds"
    if step.action == "focus":
        return f"Focus {step.value}" + (f" for {duration}" if step.seconds else "")
    if step.action == "reminder":
        return f"Remind you in {duration} to {step.value!r}"
    if step.action == "remember":
        return f"Save {step.value!r} as {classify(step.value)}"
    if step.action == "advice":
        return f"Ask local chat for advice on {step.value!r}"
    return f"Save {step.action} preference {step.value}"


class Coordinator:
    def __init__(self, clock=monotonic):
        self.clock = clock
        self.steps = []
        self.settings = {}
        self.advice = None
        self.index = 0
        self.deadline = 0
        self.scope = ""

    def route(self, line, client, checks, dialogue):
        self.advice = None
        if is_document(line):
            self.steps.clear()
            dialogue.pending = None
            if not checks.local or checks.scope != "personal":
                print("Open the personal notebook in local mode to review a profile. Nothing was sent or saved.")
                return None
            return dialogue.review_document(line, client)
        key = folded(line).rstrip(".!")
        if self.steps:
            if self.clock() >= self.deadline or self.scope != checks.scope or not checks.local:
                self.steps.clear()
                print("Plan expired. No steps ran.")
                if key in YES | NO:
                    return None
            elif key in NO:
                self.steps.clear()
                print("Plan cancelled. No steps ran.")
                return None
            elif self.answer(line, key, client, checks):
                return None
            else:
                self.steps.clear()
                print("Previous plan cancelled. No steps ran.")

        if key == "/continuity on":
            line = "enable conversation memory"
        if not line.startswith("/") and (intent(line) or discussion_request(line) or (memory_lookup(line) and memory_lookup(line)[0] != "person")):
            dialogue.pending = None
            if not checks.local:
                print("Switch to local Ollama to review your private notes.")
                return None
            return line
        if (not checks.local or line.startswith("/") or proposal(line) or key in YES | NO or
                re.match(r"^(quit|health|pause|resume|inbox|cancel|remind \d+)(?: |$)", key)):
            return dialogue.route(line, client, checks)
        # Preserve Phase 6's direct controls, including its separate permission prompts.
        content = re.sub(r"^ultron[ ,]+", "", line, flags=re.I)
        mixed = MIXED.search(content) and CONTROL.search(content)
        missing = re.match(r"^(?:please )?remind me to ", key)
        explicit = re.match(r"^(?:please )?(?:make a plan to|plan this|help me organize|help me organise)\b", key)
        if not mixed and not missing and not explicit:
            result = dialogue.route(line, client, checks)
            if result != line or not CONTROL.search(line):
                return result
        dialogue.pending = None
        try:
            Correction(scope=checks.scope, text=line)
        except ValidationError:
            print("For planning, omit sensitive information and use 500 characters or fewer.")
            return None
        scope, local = checks.scope, checks.local
        print("Checking the request with local Ollama...")
        try:
            response = client.post("/v1/interpret", json={"prompt": line}, timeout=70)
            if not response.is_success:
                raise ValueError()
            plan = Plan.model_validate(response.json())
        except (httpx.HTTPError, ValueError):
            print("I could not validate a local plan. Nothing ran. Try one short request at a time.")
            return None
        if not local or not checks.local or checks.scope != scope:
            print("Notebook or provider changed. Nothing ran.")
            return None
        if not plan.steps or all(s.action == "advice" for s in plan.steps):
            return line
        if any(s.action == "unsupported" for s in plan.steps):
            print("This request includes an unsupported action. Nothing ran. Please split it up.")
            return None
        self.scope = checks.scope
        self.steps = sorted(plan.steps, key=lambda step: step.action == "advice")
        self.index = 0
        self.prompt()
        return None

    def missing(self):
        for i, step in enumerate(self.steps):
            if step.action == "reminder":
                if not step.value:
                    return i, "value"
                if not step.seconds:
                    return i, "seconds"
        return None

    def prompt(self):
        self.deadline = self.clock() + 90
        missing = self.missing()
        if missing:
            i, field = missing
            if field == "value":
                print("What should I remind you about? Reply 'about ...' or cancel.")
            else:
                print(f"How long until I remind you to {self.steps[i].value!r}? Try '20 minutes' or cancel.")
            return
        if self.index == 0:
            print("Proposed plan for", self.scope)
            for i, step in enumerate(self.steps, 1):
                print(f"{i}. {describe(step)}")
            print("Nothing runs until every step is approved. Reply 'no' to cancel the whole plan.")
        print(f"Approve step {self.index+1} of {len(self.steps)}? Reply yes or no within 90 seconds.")

    def answer(self, line, key, client, checks):
        missing = self.missing()
        if missing:
            i, field = missing
            if field == "value":
                if not key.startswith("about "):
                    return False
                value = line.split(maxsplit=1)[-1].strip()
            else:
                value = delay(key)
                if not value:
                    return False
            try:
                if field == "value":
                    Correction(scope=self.scope, text=value)
                row = self.steps[i].model_dump()
                row[field] = value
                self.steps[i] = Step.model_validate(row)
                Plan(steps=self.steps)
            except ValidationError:
                self.steps.clear()
                print("Invalid or duplicate step. No steps ran.")
                return True
            self.prompt()
            return True
        if key not in YES:
            return False
        self.index += 1
        if self.index < len(self.steps):
            self.prompt()
            return True
        steps, self.steps = self.steps, []
        anchor = datetime.now(timezone.utc)
        for i, step in enumerate(steps, 1):
            try:
                receipt = self.execute(step, client, checks, anchor)
            except (httpx.HTTPError, ValueError, KeyError, TypeError):
                print(f"Step {i} unconfirmed. Check its state before retrying. Remaining steps stopped.")
                break
            print(f"Step {i}. {receipt}")
        return True

    def execute(self, step, client, checks, anchor):
        action, value = step.action, step.value
        if action == "focus":
            checks.context.set_focus(value, step.seconds or None)
            return checks.context.describe()
        if action == "reminder":
            due = anchor + timedelta(seconds=step.seconds)
            request = dict(request_id=uuid4().hex, message=value, due_at=due.isoformat())
            job = client.post("/v1/reminders", json=request).raise_for_status().json()
            if job["request_id"] != request["request_id"] or job["message"] != value or job["due"] != due.timestamp():
                raise ValueError()
            return f"Scheduled for {due.astimezone():%H:%M:%S} (ID {job['id']})"
        if action == "remember":
            payload = dict(scope=self.scope, text=value, kind=classify(value))
            saved = client.post("/v1/memories", json=payload).raise_for_status().json()
            if saved["scope"] != self.scope or folded(saved["text"]) != folded(value):
                raise ValueError()
            return "Saved in your current notebook."
        if action in {"language", "style"}:
            saved = client.patch("/v1/preferences", json={action: value}).raise_for_status().json()
            if saved[action] != value:
                raise ValueError()
            self.settings[action] = value
            return f"Saved {action} preference {value}"
        if action == "advice":
            self.advice = value
            return "Requesting advice from local chat."
        raise ValueError()
