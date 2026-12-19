"""面板鉴权: 单管理员口令 (PBKDF2) + HMAC 签名会话 cookie + CSRF。"""
from __future__ import annotations

import time

from fastapi import Request, Response

from ..xqctk.crypto import new_csrf, pbkdf2_hash, pbkdf2_verify, sign_token, verify_token

COOKIE = "xqctk_session"
SESSION_TTL = 12 * 3600


class Auth:
    def __init__(self, store, session_key: str | bytes) -> None:
        self.store = store
        self.key = session_key

    # ---------- 管理员口令 ----------

    @property
    def has_password(self) -> bool:
        return bool(self.store.get_setting("admin_password_hash"))

    def bootstrap(self, password_from_env: str | None) -> None:
        if password_from_env and not self.has_password:
            self.store.set_setting("admin_password_hash", pbkdf2_hash(password_from_env))

    def set_password(self, password: str) -> None:
        self.store.set_setting("admin_password_hash", pbkdf2_hash(password))

    def check_password(self, password: str) -> bool:
        return pbkdf2_verify(password, self.store.get_setting("admin_password_hash"))

    # ---------- 会话 ----------

    def login(self, response: Response) -> str:
        csrf = new_csrf()
        token = sign_token(self.key, f"v1;csrf={csrf}", expires_at=int(time.time()) + SESSION_TTL)
        response.set_cookie(COOKIE, token, max_age=SESSION_TTL, httponly=True, samesite="strict", path="/")
        return csrf

    def logout(self, response: Response) -> None:
        response.delete_cookie(COOKIE, path="/")

    def session_csrf(self, request: Request) -> str | None:
        payload = verify_token(self.key, request.cookies.get(COOKIE))
        if not payload or not payload.startswith("v1;csrf="):
            return None
        return payload.split("=", 1)[1]

    def check_csrf(self, request: Request, csrf: str | None) -> bool:
        mine = self.session_csrf(request)
        return bool(mine and csrf and mine == csrf)
