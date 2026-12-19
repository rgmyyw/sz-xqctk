"""口令学工具: 站点登录 AES、本地凭据 AES-GCM、管理口令 PBKDF2、面板会话签名。"""
from __future__ import annotations

import base64
import hashlib
import hmac
import os
import secrets
import time

from Crypto.Cipher import AES
from Crypto.Random import get_random_bytes
from Crypto.Util.Padding import pad

SITE_AES_KEY = b"Szxqctk@2019_key"  # 站点 aes.js 内置密钥, 非本项目机密
PBKDF2_ITERATIONS = 210_000
SESSION_TTL = 12 * 3600


def encrypt_password(password: str) -> str:
    """站点登录口令加密: AES-128-ECB + PKCS7, 输出 base64。"""
    c = AES.new(SITE_AES_KEY, AES.MODE_ECB)
    return base64.b64encode(c.encrypt(pad(password.encode("utf-8"), 16))).decode()


def hkdf_sha256(ikm: bytes, salt: bytes, info: bytes, length: int) -> bytes:
    """RFC 5869 HKDF-SHA256 (extract + expand)。"""
    prk = hmac.new(salt or b"\x00" * 32, ikm, hashlib.sha256).digest()
    okm, t = b"", b""
    for i in range(1, -(-length // 32) + 1):
        t = hmac.new(prk, t + info + bytes([i]), hashlib.sha256).digest()
        okm += t
    return okm[:length]


def derive_key(secret: str, info: str) -> bytes:
    """由 SECRET_KEY 派生用途隔离的 32 字节密钥。"""
    return hkdf_sha256(secret.encode("utf-8"), b"", info.encode(), 32)


def encrypt_secret(key: bytes, plaintext: str) -> str:
    """AES-256-GCM, 随机 nonce, 输出 base64(nonce + 密文 + tag)。"""
    c = AES.new(key, AES.MODE_GCM, nonce=get_random_bytes(12))
    enc, tag = c.encrypt_and_digest(plaintext.encode("utf-8"))
    return base64.b64encode(c.nonce + enc + tag).decode()


def decrypt_secret(key: bytes, token: str) -> str:
    raw = base64.b64decode(token)
    if len(raw) < 12 + 16:
        raise ValueError("密文长度不合法")
    c = AES.new(key, AES.MODE_GCM, nonce=raw[:12])
    return c.decrypt_and_verify(raw[12:-16], raw[-16:]).decode("utf-8")


def pbkdf2_hash(password: str, iterations: int = PBKDF2_ITERATIONS) -> str:
    salt = secrets.token_bytes(16)
    dk = hashlib.pbkdf2_hmac("sha256", password.encode(), salt, iterations)
    return f"pbkdf2_sha256${iterations}${base64.b64encode(salt).decode()}${base64.b64encode(dk).decode()}"


def pbkdf2_verify(password: str, stored: str | None) -> bool:
    try:
        algo, iters, salt, digest = (stored or "").split("$")
        if algo != "pbkdf2_sha256":
            return False
        dk = hashlib.pbkdf2_hmac("sha256", password.encode(), base64.b64decode(salt), int(iters))
        return hmac.compare_digest(dk, base64.b64decode(digest))
    except Exception:
        return False


def _hmac_key(secret: str | bytes) -> bytes:
    return secret if isinstance(secret, bytes) else secret.encode()


def sign_token(secret: str | bytes, payload: str, expires_at: int | None = None) -> str:
    """会话 cookie: base64(载荷).base64(到期时间).HMAC-SHA256。密钥可为口令字符串或派生出的字节。"""
    key = _hmac_key(secret)
    exp = int(expires_at if expires_at is not None else time.time() + SESSION_TTL)
    body = f"{base64.urlsafe_b64encode(payload.encode()).decode().rstrip('=')}.{base64.urlsafe_b64encode(str(exp).encode()).decode().rstrip('=')}"
    return f"{body}.{hmac.new(key, body.encode(), hashlib.sha256).hexdigest()}"


def verify_token(secret: str | bytes, token: str | None, now: float | None = None) -> str | None:
    if not token or token.count(".") != 2:
        return None
    body, sig = token.rsplit(".", 1)
    expect = hmac.new(_hmac_key(secret), body.encode(), hashlib.sha256).hexdigest()
    if not hmac.compare_digest(expect, sig):
        return None
    p_b64, e_b64 = body.split(".")
    try:
        exp = int(base64.urlsafe_b64decode(e_b64 + "=" * (-len(e_b64) % 4)))
        payload = base64.urlsafe_b64decode(p_b64 + "=" * (-len(p_b64) % 4)).decode()
    except Exception:
        return None
    if exp < (now if now is not None else time.time()):
        return None
    return payload


def new_csrf() -> str:
    return secrets.token_urlsafe(24)
