"""Generate Web Push VAPID keys for YNOVA STORE.
Run locally with: python generate_vapid_keys.py
Keep VAPID_PRIVATE_KEY secret and store it only in Render Environment.
"""
import base64
from cryptography.hazmat.primitives.asymmetric import ec


def b64url(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


key = ec.generate_private_key(ec.SECP256R1())
private_number = key.private_numbers().private_value.to_bytes(32, "big")
public_number = key.public_key().public_numbers()
public_bytes = b"\x04" + public_number.x.to_bytes(32, "big") + public_number.y.to_bytes(32, "big")
print("VAPID_PUBLIC_KEY=" + b64url(public_bytes))
print("VAPID_PRIVATE_KEY=" + b64url(private_number))
print("VAPID_SUBJECT=mailto:YOUR-ADMIN-EMAIL")
print("\nKeep the private key secret. Do not commit it to GitHub or share it publicly.")
