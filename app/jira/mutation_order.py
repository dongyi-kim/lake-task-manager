"""Order writes to one ticket without retaining idle locks or blocking other tickets."""
from functools import wraps
import threading
from weakref import WeakKeyDictionary, WeakValueDictionary

_guard = threading.Lock()
_clients = WeakKeyDictionary()


def ordered_ticket_mutation(method):
    @wraps(method)
    def call(client, key, *args, **kwargs):
        with _guard:
            locks = _clients.setdefault(client, WeakValueDictionary())
            identity = str(key).strip().upper()
            lock = locks.get(identity)
            if lock is None:
                lock = threading.RLock()
                locks[identity] = lock
        with lock:
            return method(client, key, *args, **kwargs)
    return call
