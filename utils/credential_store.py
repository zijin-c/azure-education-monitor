"""Encrypt passwords explicitly retained for unattended Azure sign-in."""

import os

from cryptography.fernet import Fernet


class CredentialStore:
    def __init__(self, directory):
        self.key_path = directory / "relogin.key"

    def encrypt(self, password):
        self.key_path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        try:
            with os.fdopen(os.open(self.key_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "wb") as key:
                key.write(Fernet.generate_key())
        except FileExistsError:
            pass
        return self._cipher().encrypt(password.encode()).decode("ascii")

    def decrypt(self, token):
        return self._cipher().decrypt(token.encode("ascii")).decode()

    def _cipher(self):
        return Fernet(self.key_path.read_bytes())
