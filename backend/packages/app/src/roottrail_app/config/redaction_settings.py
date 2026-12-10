"""`roottrail.redaction.*`: the keyed-HMAC pseudonymisation key of the redactor (research R3).

The key is a file of the `roottrail-redaction-hmac` Secret, mounted into `roottrail-api` and
`roottrail-worker` at `/var/run/secrets/roottrail/redaction-hmac/key` (research R14a). It is never
logged.
"""

from pathlib import Path
from typing import Final

from pydantic import BaseModel, ConfigDict, SecretBytes

DEFAULT_HMAC_KEY_FILE: Final = Path("/var/run/secrets/roottrail/redaction-hmac/key")


class RedactionSettings(BaseModel):
    model_config = ConfigDict(frozen=True)

    hmac_key_file: Path = DEFAULT_HMAC_KEY_FILE

    def load_hmac_key(self) -> SecretBytes:
        """The key bytes; raises when the file is missing or empty (fail closed)."""
        if not self.hmac_key_file.is_file():
            msg = f"redaction HMAC key file {self.hmac_key_file} is missing"
            raise ValueError(msg)
        key = self.hmac_key_file.read_bytes().strip()
        if not key:
            msg = f"redaction HMAC key file {self.hmac_key_file} is empty"
            raise ValueError(msg)
        return SecretBytes(key)
