"""凭据与口令学: 站点 AES 登录加密 (openssl 独立生成的已知答案)、本地 AES-GCM、PBKDF2、会话签名。"""
import pytest

from app.xqctk.crypto import (
    decrypt_secret,
    derive_key,
    hkdf_sha256,
    encrypt_password,
    encrypt_secret,
    pbkdf2_hash,
    pbkdf2_verify,
    sign_token,
    verify_token,
)


def test_encrypt_password_known_answer():
    # printf 'Dummy123456' | openssl enc -aes-128-ecb -K <hex(Szxqctk@2019_key)> -nosalt -base64
    assert encrypt_password("Dummy123456") == "xLg3cX88+8S8faVqWFZVXw=="


def test_encrypt_password_handles_block_sized_and_unicode():
    assert encrypt_password("A" * 16)  # 整块也要补一整块 padding
    assert isinstance(encrypt_password("密码123"), str)


def test_hkdf_rfc5869_case1():
    okm = hkdf_sha256(b"\x0b" * 22, bytes(range(13)), bytes(range(0xF0, 0xFA)), 42)
    assert okm.hex() == (
        "3cb25f25faacd57a90434f64d0362f2a2d2d0a90cf1a5a4c5db02d56ecc4c5bf34007208d5b887185865"
    )


def test_derive_key_is_deterministic_and_purpose_scoped():
    a = derive_key("s" * 64, "cred")
    assert len(a) == 32 and a == derive_key("s" * 64, "cred")
    assert a != derive_key("s" * 64, "other") and a != derive_key("t" * 64, "cred")


def test_secret_roundtrip():
    key = b"k" * 32
    tok = encrypt_secret(key, "p@ssw0rd中文")
    assert tok != "p@ssw0rd中文" and "p@ssw0rd" not in tok
    assert decrypt_secret(key, tok) == "p@ssw0rd中文"


def test_secret_ciphertext_is_randomized():
    key = b"k" * 32
    assert encrypt_secret(key, "x") != encrypt_secret(key, "x")


def test_secret_wrong_key_fails():
    tok = encrypt_secret(b"k" * 32, "x")
    with pytest.raises(Exception):
        decrypt_secret(b"j" * 32, tok)
    with pytest.raises(Exception):
        decrypt_secret(b"k" * 32, "not-a-token")


def test_pbkdf2_hash_and_verify():
    stored = pbkdf2_hash("admin123")
    assert "admin123" not in stored
    assert pbkdf2_verify("admin123", stored)
    assert not pbkdf2_verify("admin124", stored)
    assert not pbkdf2_verify("x", "garbage")
    assert pbkdf2_hash("a") != pbkdf2_hash("a")  # 随机盐


def test_token_sign_and_verify():
    secret = "s" * 64
    tok = sign_token(secret, "uid=1;csrf=abc", expires_at=2_000_000_000)
    assert "uid=1;csrf=abc" not in tok
    assert verify_token(secret, tok, now=1_000_000_000) == "uid=1;csrf=abc"
    assert verify_token(secret, tok, now=2_000_000_001) is None  # 过期
    assert verify_token("other", tok, now=1) is None  # 换密钥
    assert verify_token(secret, tok[:-2] + "AA", now=1) is None  # 篡改
    assert verify_token(secret, "garbage", now=1) is None


def test_token_accepts_derived_bytes_key():
    key = derive_key("s" * 64, "session")  # main.py 传给 Auth 的就是这种原始字节密钥
    tok = sign_token(key, "uid=1", expires_at=2_000_000_000)
    assert verify_token(key, tok, now=1_000_000_000) == "uid=1"
    assert verify_token(derive_key("s" * 64, "other"), tok, now=1_000_000_000) is None
