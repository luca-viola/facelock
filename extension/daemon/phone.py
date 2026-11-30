"""Pairing phones, up to three, and asking them to approve an unlock with a passkey.

The phone runs a web page (web/ in this repository, published on GitHub Pages). Pairing:
this computer shows a one-time code; the page derives a topic and a key from it, creates a
passkey, subscribes to Web Push, and sends all that back on the topic, sealed with the key.

Unlocking: this computer pushes a challenge to every paired phone. You approve on one, which
signs the challenge with its passkey, and the page posts the signature back through the relay.
Only a paired phone's signature over this computer's own single-use challenge is accepted. The
first answer decides, and "Not me" on any phone declines.
"""

import hashlib
import json
import logging
import os
import queue
import re
import secrets
import socket
import threading
import time

from errors import GuardError
from files import private_dir, write_private
from paths import APP_DIR, data_home, runtime_home
from relay import DEFAULT_SERVER, Relay, seal, unseal
from webpush import b64url, unb64url

log = logging.getLogger("facelock")

PAGE_URL = "https://luca-viola.github.io/facelock/"
CODE_ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"  # no 0, 1, I or O, which look alike
CODE_LENGTH = 12  # 60 bits
PAIR_TIMEOUT_S = 600
APPROVE_TIMEOUT_S = 60
MAX_PHONES = 3

# What the phone signs with. A passkey asks for Face ID or a fingerprint each time. Where the
# phone can't make one, the page makes its own key, which Chrome won't let be copied out, and
# the phone's screen lock is what protects it.
PASSKEY = "passkey"
DEVICE_KEY = "device"
DEVICE_KEY_CONTEXT = b"facelock device-key approval\x00"  # web/app.js signs the same


def phone_path():
    return os.path.join(data_home(), APP_DIR, "phone.json")


def page_origin(page_url):
    """The page's origin. Passkeys need https, except on localhost, for testing."""
    match = re.match(r"^(https://[^/:]+(?::\d+)?|http://localhost(?::\d+)?)(?:/|$)", page_url)
    if not match:
        raise GuardError("phone", f"The phone page must be on https: {page_url}", retryable=False)
    return match.group(1)


def rp_id(page_url):
    """The passkey's relying party: the page's host name."""
    return re.sub(r"^https?://", "", page_origin(page_url)).split(":")[0]


def computer_name():
    return socket.gethostname().split(".")[0] or "this computer"


# --- Pairing --- #

def new_code():
    return "".join(secrets.choice(CODE_ALPHABET) for _ in range(CODE_LENGTH))


def show_code(code):
    return "-".join(code[i:i + 4] for i in range(0, len(code), 4))


def derive_pairing(code):
    """The topic and key both sides work out from the code. web/app.js does the same."""
    from cryptography.hazmat.primitives import hashes
    from cryptography.hazmat.primitives.kdf.hkdf import HKDF

    normalized = re.sub(r"[^A-Z0-9]", "", code.upper()).encode()

    def derive(info, length):
        return HKDF(algorithm=hashes.SHA256(), length=length, salt=b"facelock pairing",
                    info=info).derive(normalized)

    return "facelock-" + derive(b"topic", 16).hex(), derive(b"key", 32)


def check_pairing_reply(reply):
    """Raises ValueError unless the phone sent everything needed, in usable form."""
    from cryptography.hazmat.primitives.serialization import load_der_public_key

    from webpush import vapid_key_from_jwk

    for field in ("credential", "public_key", "subscription", "vapid", "topic", "key"):
        if not reply.get(field):
            raise ValueError(f"no {field}")
    load_der_public_key(unb64url(reply["public_key"]))
    vapid_key_from_jwk(**{k: reply["vapid"][k] for k in ("d", "x", "y")})
    if reply.get("kind", PASSKEY) not in (PASSKEY, DEVICE_KEY):
        raise ValueError("unknown kind of key")
    if len(unb64url(reply["key"])) != 32 or not re.fullmatch(r"[-_A-Za-z0-9]{16,64}", reply["topic"]):
        raise ValueError("bad relay topic or key")
    subscription = reply["subscription"]
    if not subscription.get("endpoint", "").startswith("https://") or not subscription.get("keys"):
        raise ValueError("bad push subscription")


def pair(relay_server, page_url, emit, timeout_s=PAIR_TIMEOUT_S):
    """Shows a code, then waits for a phone to pair with it and adds it to the paired ones."""
    import segno

    if len(load_phones()) >= MAX_PHONES:
        raise GuardError("phone", f"{MAX_PHONES} phones are paired already. Forget one first.",
                         retryable=False)
    code = new_code()
    topic, key = derive_pairing(code)
    name = computer_name()
    url = f"{page_url}#pair={code}&name={name}"
    if relay_server.rstrip("/") != DEFAULT_SERVER:
        url += f"&relay={relay_server.rstrip('/')}"
    qr_path = os.path.join(private_dir(os.path.join(runtime_home(), APP_DIR)), "pair.png")
    segno.make(url, error="m").save(qr_path, kind="png", scale=8, border=2)
    emit("pair_code", code=show_code(code), url=url, qr=qr_path)

    relay = Relay(relay_server)
    try:
        for text in relay.listen(topic, timeout_s):
            reply = unseal(key, topic, text)
            if reply is None:
                continue
            try:
                check_pairing_reply(reply)
            except (ValueError, KeyError, TypeError) as error:
                log.warning("Ignoring an unusable pairing reply: %s", error)
                continue
            phone = {
                "page_url": page_url,
                "relay": relay_server.rstrip("/"),
                "kind": reply.get("kind", PASSKEY),
                "credential": reply["credential"],
                "public_key": reply["public_key"],
                "subscription": reply["subscription"],
                "vapid": {k: reply["vapid"][k] for k in ("d", "x", "y")},
                "topic": reply["topic"],
                "key": reply["key"],
                "device": str(reply.get("device", ""))[:80],
                "paired_at": int(time.time()),
            }
            save_phones([*load_phones(), phone][-MAX_PHONES:])
            push(phone, {"v": 1, "type": "paired", "name": name})
            emit("paired", device=phone["device"], kind=phone["kind"])
            return
    finally:
        try:
            os.remove(qr_path)
        except OSError:
            pass
    raise GuardError("pair_timeout", "No phone answered. Start pairing again.", retryable=False)


def load_phones():
    """The paired phones, oldest first. A file from before there could be several has one."""
    try:
        with open(phone_path()) as handle:
            saved = json.load(handle)
    except FileNotFoundError:
        return []
    except (OSError, ValueError) as error:
        raise GuardError("phone", f"Can't read the phone pairings: {error}. Pair the phones again.",
                         retryable=False) from error
    if isinstance(saved, dict) and "credential" in saved:
        return [saved]
    return list(saved.get("phones", [])) if isinstance(saved, dict) else []


def save_phones(phones):
    private_dir(os.path.dirname(phone_path()))
    write_private(phone_path(), json.dumps({"phones": phones}, indent=2).encode())


def push(phone, payload):
    import requests

    import webpush

    vapid = webpush.vapid_key_from_jwk(**phone["vapid"])
    try:
        webpush.send(phone["subscription"], payload, vapid, phone["page_url"])
    except requests.HTTPError as error:
        status = error.response.status_code if error.response is not None else None
        if status in (404, 410):
            raise GuardError("phone", "The phone no longer accepts notifications. Pair it again.",
                             retryable=False) from error
        raise GuardError("phone", f"The push service refused the notification ({status})",
                         retryable=True) from error
    except requests.RequestException as error:
        raise GuardError("phone", "Couldn't reach the push service. Check the connection.",
                         retryable=True) from error


# --- Approving an unlock --- #

def number_choices(rng=secrets.SystemRandom()):
    """The number to show, and it among two others in random order, for the phone."""
    numbers = rng.sample(range(10, 100), 3)
    shown = numbers[0]
    rng.shuffle(numbers)
    return shown, numbers


def challenge_for(nonce, pick):
    """What the passkey signs: the nonce bound to the number picked, so a wrong pick can't pass."""
    return hashlib.sha256(nonce + str(pick or "").encode()).digest()


def verify_answer(phone, answer, challenge):
    """Whether answer is the paired phone's signature over challenge."""
    if phone.get("kind", PASSKEY) == DEVICE_KEY:
        return verify_device_signature(phone, answer, challenge)
    return verify_assertion(phone, answer, challenge)


def verify_device_signature(phone, answer, challenge):
    """Whether answer is the page's device key signing challenge. WebCrypto gives r and s as is."""
    from cryptography.exceptions import InvalidSignature
    from cryptography.hazmat.primitives import hashes
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.hazmat.primitives.asymmetric.utils import encode_dss_signature
    from cryptography.hazmat.primitives.serialization import load_der_public_key

    try:
        if answer.get("credential") != phone["credential"]:
            return False
        raw = unb64url(answer["signature"])
        if len(raw) != 64:
            return False
        signature = encode_dss_signature(int.from_bytes(raw[:32], "big"), int.from_bytes(raw[32:], "big"))
        public_key = load_der_public_key(unb64url(phone["public_key"]))
        public_key.verify(signature, DEVICE_KEY_CONTEXT + challenge, ec.ECDSA(hashes.SHA256()))
    except (InvalidSignature, KeyError, ValueError, TypeError, AttributeError):
        return False
    return True


def verify_assertion(phone, answer, challenge):
    """Whether answer is the paired passkey's signature over challenge, made on the page."""
    from cryptography.exceptions import InvalidSignature
    from cryptography.hazmat.primitives import hashes
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.hazmat.primitives.serialization import load_der_public_key

    try:
        if answer.get("credential") != phone["credential"]:
            return False
        client_data_bytes = unb64url(answer["client_data"])
        auth_data = unb64url(answer["authenticator_data"])
        signature = unb64url(answer["signature"])
        client_data = json.loads(client_data_bytes)
    except (KeyError, ValueError, TypeError, AttributeError):
        return False

    origin = page_origin(phone["page_url"])
    if client_data.get("type") != "webauthn.get" or client_data.get("origin") != origin \
            or client_data.get("crossOrigin") or client_data.get("challenge") != b64url(challenge):
        return False
    if len(auth_data) < 37 or auth_data[:32] != hashlib.sha256(rp_id(phone["page_url"]).encode()).digest():
        return False
    flags = auth_data[32]
    if not flags & 0x01 or not flags & 0x04:  # user present, and verified with Face ID or similar
        return False
    try:
        public_key = load_der_public_key(unb64url(phone["public_key"]))
        public_key.verify(signature, auth_data + hashlib.sha256(client_data_bytes).digest(),
                          ec.ECDSA(hashes.SHA256()))
    except (InvalidSignature, ValueError, TypeError):
        return False
    return True


def asking_topic(topic):
    """Where requests go for a phone page that's open. Answers come back on topic itself."""
    return f"{topic}-ask"


def _listen_all(phones, timeout_s, on_open, events):
    """Listens for every phone's answers, on each relay server they use, all at once.

    Puts ("answer", topic, text), ("error", error) and, once per server, ("end",) on events.
    on_open runs once all are listening. Returns how many servers there are.
    """
    servers = {}
    for phone in phones:
        servers.setdefault(phone.get("relay", DEFAULT_SERVER), []).append(phone["topic"])
    opened = []
    lock = threading.Lock()

    def opened_one():
        with lock:
            opened.append(True)
            if len(opened) == len(servers):
                on_open()

    def listen(server, topics):
        try:
            for topic, text in Relay(server).listen_many(topics, timeout_s, on_open=opened_one):
                events.put(("answer", topic, text))
        except Exception as error:  # the relay, mostly
            events.put(("error", error))
        events.put(("end",))

    for server, topics in servers.items():
        threading.Thread(target=listen, args=(server, topics), daemon=True).start()
    return len(servers)


def approve(phones, number_match, emit, timeout_s=APPROVE_TIMEOUT_S):
    """Asks the phones to approve. Returns None if one did, or why not as a short sentence."""
    nonce = os.urandom(32)
    shown, numbers = number_choices() if number_match else (None, None)
    challenge = challenge_for(nonce, shown)
    by_topic = {phone["topic"]: phone for phone in phones}
    name = computer_name()
    expires = int(time.time() + timeout_s)

    def request(phone):
        return {"v": 1, "type": "unlock", "topic": phone["topic"], "nonce": b64url(nonce),
                "numbers": numbers, "name": name, "expires": expires}

    def tell_pages(phone, message):
        # Also on the relay, kept there, so the page finds it when opened even if the
        # notification never came or opened the wrong thing. Sealed, and expires in a minute.
        ask_topic = asking_topic(phone["topic"])
        try:
            Relay(phone.get("relay", DEFAULT_SERVER)).publish(
                ask_topic, seal(unb64url(phone["key"]), ask_topic, message))
        except Exception as error:
            log.info("Couldn't post to the page through the relay: %s", error)

    failures = []
    events = queue.Queue()

    def ask():
        for phone in phones:
            try:
                push(phone, request(phone))
            except GuardError as error:
                log.warning("Couldn't notify %s: %s", phone.get("device") or "a phone", error)
                failures.append(str(error))
            tell_pages(phone, request(phone))
        if len(failures) == len(phones):
            events.put(("fail", failures[0]))
        emit("unlock_step", step="phone", number=shown)

    def decide(reason):
        # The other phones can drop the request now.
        for phone in phones:
            tell_pages(phone, {"v": 1, "type": "done", "topic": phone["topic"], "nonce": b64url(nonce)})
        return reason

    listeners = _listen_all(phones, timeout_s, ask, events)
    deadline = time.monotonic() + timeout_s
    errors = []
    ended = 0
    while ended < listeners:
        try:
            event = events.get(timeout=max(0.1, deadline - time.monotonic() + 5))
        except queue.Empty:
            break
        if event[0] == "end":
            ended += 1
        elif event[0] == "error":
            log.warning("Phone approval failed: %s", event[1])
            errors.append(event[1])
        elif event[0] == "fail":
            return event[1]
        else:
            _kind, topic, text = event
            phone = by_topic.get(topic)
            answer = unseal(unb64url(phone["key"]), topic, text) if phone else None
            if not answer or answer.get("nonce") != b64url(nonce):
                continue  # not for this request, or not from a paired phone
            if answer.get("deny"):
                return decide("Declined on the phone")
            if number_match and answer.get("pick") != shown:
                return decide("That wasn't the number on the screen")
            if verify_answer(phone, answer, challenge):
                return decide(None)
            return decide("The phone's answer didn't check out")
    if errors and len(errors) == listeners:
        return "Couldn't reach the relay"
    return "No phone answered" if len(phones) > 1 else "The phone didn't answer"
