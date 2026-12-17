"""One owner. The scheduler can deliver reminders but cannot invoke models."""
from enum import Enum


class Actor(Enum):
    OWNER = "owner"
    SCHEDULER = "scheduler"


GRANTS = {
    Actor.OWNER: frozenset({"read", "local_vision", "schedule", "cancel", "pause", "clear_chat", "memory", "initiative", "preferences", "local_text", "cloud_text"}),
    Actor.SCHEDULER: frozenset({"deliver"}),
}


def require(actor, capability):
    if capability not in GRANTS.get(actor, ()):
        raise PermissionError("Capability denied.")
