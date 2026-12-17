"""Route output to the interface attached to the calling thread."""
import builtins
from threading import local

_channel = local()


def attach(target):
    _channel.target = target


def write(*args, **options):
    target = getattr(_channel, "target", None)
    if target is None:
        return builtins.print(*args, **options)
    target.message(*args)


def signal(state):
    target = getattr(_channel, "target", None)
    if target is not None:
        target.post("audio", state)
