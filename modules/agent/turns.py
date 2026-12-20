"""In-process cancellation signals for active agent turns."""
from threading import Event, Lock
from typing import Dict, Tuple


_lock = Lock()
_active: Dict[Tuple[str, str], Event] = {}


def begin_turn(user_id: str, conversation_id: str) -> Event:
    key = (str(user_id), str(conversation_id))
    event = Event()
    with _lock:
        previous = _active.get(key)
        if previous:
            previous.set()
        _active[key] = event
    return event


def cancel_turn(user_id: str, conversation_id: str) -> bool:
    with _lock:
        event = _active.get((str(user_id), str(conversation_id)))
        if not event:
            return False
        event.set()
        return True


def finish_turn(user_id: str, conversation_id: str, event: Event) -> None:
    key = (str(user_id), str(conversation_id))
    with _lock:
        if _active.get(key) is event:
            _active.pop(key, None)
