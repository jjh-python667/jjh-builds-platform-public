"""Versioned CurrentUser encryption for the guest credential ledger."""

from base64 import b64decode, b64encode
from hashlib import sha256
from secrets import compare_digest, token_bytes

from .ai_ecosystem import _dpapi, _plain
from .evolution import _atomic_text


V1 = b"JJHGC\x01"
V2 = b"JJHGC\x02"
CANARY = b"18767/guest-credentials/canary/v2"


class GuestCredentialCipher:
    def __init__(self, runtime, db, records):
        db.execute("""CREATE TABLE IF NOT EXISTS v2_guest_cipher_state (
            singleton INTEGER PRIMARY KEY CHECK (singleton=1), canary BLOB NOT NULL
        )""")
        saved = db.execute("SELECT canary FROM v2_guest_cipher_state WHERE singleton=1").fetchone()
        path = runtime / "secrets" / "vm-guest-entropy.b64"
        path.parent.mkdir(exist_ok=True)
        if not _plain(path.parent.lstat(), directory=True):
            raise ValueError("Unsafe guest entropy directory")
        try:
            info = path.lstat()
        except FileNotFoundError:
            if saved or any(blob.startswith(V2) for _, blob in records):
                raise ValueError("Guest entropy is required")
            _atomic_text(path, b64encode(token_bytes(32)).decode("ascii") + "\n")
            info = path.lstat()
        if not _plain(info, directory=False) or info.st_size > 64:
            raise ValueError("Unsafe guest entropy file")
        self.entropy = b64decode(path.read_text(encoding="utf-8-sig").strip(), validate=True)
        if len(self.entropy) != 32:
            raise ValueError("Invalid guest entropy size")

        sealed = saved[0] if saved else self.seal(CANARY)
        if not sealed.startswith(V2) or not compare_digest(self.open(sealed), CANARY):
            raise ValueError("Guest cipher canary mismatch")
        if saved is None:
            db.execute("INSERT INTO v2_guest_cipher_state VALUES (1, ?)", (sealed,))

        for name, old in records:
            if old.startswith(V2):
                self.open(old)
                continue
            plaintext = self.open(old)
            upgraded = self.seal(plaintext)
            if not compare_digest(self.open(upgraded), plaintext):
                raise ValueError("Guest credential upgrade verification failed")
            db.execute("UPDATE v2_guest_credentials SET sealed=? WHERE vm_id=?", (upgraded, name))
            db.execute("""UPDATE v2_vm_guest_evidence SET credential_revision=?
                WHERE vm_id=? AND credential_revision=?""",
                (sha256(upgraded).digest(), name, sha256(old).digest()))

    def seal(self, plaintext):
        return V2 + _dpapi(plaintext, encrypt=True, entropy=self.entropy)

    def open(self, blob):
        if blob.startswith(V2):
            return _dpapi(blob[len(V2):], encrypt=False, entropy=self.entropy)
        if blob.startswith(V1):
            blob = blob[len(V1):]
        return _dpapi(blob, encrypt=False)
