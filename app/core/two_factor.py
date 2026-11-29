
import base64
from io import BytesIO

import pyotp
import qrcode
from cryptography.fernet import Fernet, InvalidToken

from app.core.config import settings


def _fernet() -> Fernet:
    key = settings.SECRETS_ENCRYPTION_KEY

    if not key:
        raise RuntimeError("SECRETS_ENCRYPTION_KEY is not configured")

    return Fernet(key.encode())


def encrypt_totp_secret(secret: str) -> str:
    return _fernet().encrypt(secret.encode()).decode()


def decrypt_totp_secret(encrypted_secret: str) -> str:
    try:
        return _fernet().decrypt(encrypted_secret.encode()).decode()
    except InvalidToken as exc:
        raise ValueError("Unable to decrypt 2FA secret") from exc


def generate_totp_setup(email: str) -> dict:
    secret = pyotp.random_base32()
    totp = pyotp.TOTP(secret)

    uri = totp.provisioning_uri(
        name=email,
        issuer_name="Agni AI",
    )

    image = qrcode.make(uri)
    buffer = BytesIO()
    image.save(buffer, format="PNG")

    qr_code = base64.b64encode(buffer.getvalue()).decode()

    return {
        "secret": secret,
        "provisioning_uri": uri,
        "qr_code": f"data:image/png;base64,{qr_code}",
    }


def verify_totp_code(secret: str, code: str) -> bool:
    return pyotp.TOTP(secret).verify(code, valid_window=1)
