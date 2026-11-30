"""A PIN asked on the lock screen once the face is recognized.

Only a slow, salted hash is kept, in a file only the user can read. It can be checked, not read
back.
"""

import hashlib
import hmac
import json
import os
import queue
import re

from files import private_dir, write_private
from paths import APP_DIR, data_home

PIN_PATTERN = re.compile(r"[0-9]{4,8}")
# About a tenth of a second and 32 MB per check, so trying every PIN from a copy of the file is
# slow, and on the lock screen there are only three tries anyway.
SCRYPT = {"n": 2 ** 15, "r": 8, "p": 1}
PIN_TIMEOUT_S = 30


def pin_path():
    return os.path.join(data_home(), APP_DIR, "pin.json")


def _hash(pin, salt, n, r, p):
    return hashlib.scrypt(pin.encode(), salt=salt, n=n, r=r, p=p, maxmem=64 * 1024 * 1024, dklen=32)


def set_pin(pin):
    """Saves the PIN's hash. Raises ValueError unless it's 4 to 8 digits."""
    if not PIN_PATTERN.fullmatch(pin):
        raise ValueError("The PIN must be 4 to 8 digits")
    salt = os.urandom(16)
    record = {"salt": salt.hex(), **SCRYPT, "hash": _hash(pin, salt, **SCRYPT).hex()}
    private_dir(os.path.dirname(pin_path()))
    write_private(pin_path(), json.dumps(record).encode())


def has_pin():
    return os.path.exists(pin_path())


def check_pin(pin):
    try:
        with open(pin_path()) as handle:
            record = json.load(handle)
        expected = bytes.fromhex(record["hash"])
        actual = _hash(pin, bytes.fromhex(record["salt"]), record["n"], record["r"], record["p"])
    except (OSError, ValueError, KeyError, TypeError):
        return False
    return hmac.compare_digest(actual, expected)


def ask_pin(lines, emit, timeout_s=PIN_TIMEOUT_S):
    """Asks the lock screen for the PIN. Returns None if it matches, or why not.

    lines is a queue of what the extension sends: "pin 1234", or "pin" alone when cancelled.
    """
    emit("unlock_step", step="pin")
    try:
        while True:
            line = lines.get(timeout=timeout_s)
            if line == "pin" or line.startswith("pin "):
                break
    except queue.Empty:
        return "No PIN was entered"
    entered = line[4:].strip()
    if not entered:
        return "No PIN was entered"
    emit("unlock_step", step="checking")
    return None if check_pin(entered) else "Wrong PIN"
