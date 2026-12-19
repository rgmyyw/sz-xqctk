"""FastAPI 面板: 服务端渲染 (Jinja2), 表单 POST + 重定向, 无前端构建。"""
from __future__ import annotations

import logging
import re
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from fastapi import FastAPI, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from urllib.parse import quote

from ..notify import CHANNELS, Notifier, to_storage
from ..store import Store
from ..tasks.registry import TASKS
from ..xqctk.parsers import DEFAULT_TYPE_TITLES, VALID_REG_TYPES
from .auth import Auth

log = logging.getLogger("xqctk.web")
STATE_LABEL = {
    "idle": "未运行", "running": "运行中", "ok": "正常", "skipped": "无需操作", "blocked": "已拦截", "error": "出错",
    "auth_error": "密码错误",
}
REG_TYPE_LABEL = {"PTC": "普通小汽车摇号", "CDD": "纯电动小汽车摇号", "JJC": "普通小汽车竞价", "XNY": "新能源小汽车"}
TRIGGER_LABEL = {"manual": "手动", "schedule": "定时", "daily": "每日同步", "result": "摇号日加查"}
PERSON_TYPES = {code: title for title, code in DEFAULT_TYPE_TITLES.items()}


# 内联 SVG 图标 (feather 线条风格), 不用 emoji 当图标
ICONS = {
    "overview": '<path d="M3 9l9-7 9 7v11a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2z"/><polyline points="9 22 9 12 15 12 15 22"/>',
    "users": '<path d="M17 21v-2a4 4 0 0 0-4-4H5a4 4 0 0 0-4 4v2"/><circle cx="9" cy="7" r="4"/><path d="M23 21v-2a4 4 0 0 0-3-3.87"/><path d="M16 3.13a4 4 0 0 1 0 7.75"/>',
    "activity": '<polyline points="22 12 18 12 15 21 9 3 6 12 2 12"/>',
    "settings": '<line x1="4" y1="21" x2="4" y2="14"/><line x1="4" y1="10" x2="4" y2="3"/><line x1="12" y1="21" x2="12" y2="12"/><line x1="12" y1="8" x2="12" y2="3"/><line x1="20" y1="21" x2="20" y2="16"/><line x1="20" y1="12" x2="20" y2="3"/><line x1="1" y1="14" x2="7" y2="14"/><line x1="9" y1="8" x2="15" y2="8"/><line x1="17" y1="16" x2="23" y2="16"/>',
    "logout": '<path d="M9 21H5a2 2 0 0 1-2-2V5a2 2 0 0 1 2-2h4"/><polyline points="16 17 21 12 16 7"/><line x1="21" y1="12" x2="9" y2="12"/>',
    "sync": '<polyline points="23 4 23 10 17 10"/><polyline points="1 20 1 14 7 14"/><path d="M3.51 9a9 9 0 0 1 14.85-3.36L23 10M1 14l4.64 4.36A9 9 0 0 0 20.49 15"/>',
    "repeat": '<polyline points="17 1 21 5 17 9"/><path d="M3 11V9a4 4 0 0 1 4-4h14"/><polyline points="7 23 3 19 7 15"/><path d="M21 13v2a4 4 0 0 1-4 4H3"/>',
    "shield": '<path d="M12 22s8-4 8-10V5l-8-3-8 3v7c0 6 8 10 8 10z"/>',
    "car": '<path d="M5 11l1.5-4.5A2 2 0 0 1 8.4 5h7.2a2 2 0 0 1 1.9 1.5L19 11"/><rect x="3" y="11" width="18" height="6" rx="1.5"/><circle cx="7.5" cy="17" r="1.5"/><circle cx="16.5" cy="17" r="1.5"/>',
    "plus": '<line x1="12" y1="5" x2="12" y2="19"/><line x1="5" y1="12" x2="19" y2="12"/>',
    "send": '<line x1="22" y1="2" x2="11" y2="13"/><polygon points="22 2 15 22 11 13 2 9 22 2"/>',
    "trash": '<polyline points="3 6 5 6 21 6"/><path d="M19 6v14a2 2 0 0 1-2 2H7a2 2 0 0 1-2-2V6m3 0V4a2 2 0 0 1 2-2h4a2 2 0 0 1 2 2v2"/>',
    "lock": '<rect x="3" y="11" width="18" height="11" rx="2"/><path d="M7 11V7a5 5 0 0 1 10 0v4"/>',
    "edit": '<path d="M11 4H4a2 2 0 0 0-2 2v14a2 2 0 0 0 2 2h14a2 2 0 0 0 2-2v-7"/><path d="M18.5 2.5a2.12 2.12 0 0 1 3 3L12 15l-4 1 1-4z"/>',
    "check": '<polyline points="20 6 9 17 4 12"/>',
    "alert": '<path d="M10.29 3.86L1.82 18a2 2 0 0 0 1.71 3h16.94a2 2 0 0 0 1.71-3L13.71 3.86a2 2 0 0 0-3.42 0z"/><line x1="12" y1="9" x2="12" y2="13"/><line x1="12" y1="17" x2="12.01" y2="17"/>',
    "clock": '<circle cx="12" cy="12" r="10"/><polyline points="12 6 12 12 16 14"/>',
    "scan": '<path d="M3 7V5a2 2 0 0 1 2-2h2"/><path d="M17 3h2a2 2 0 0 1 2 2v2"/><path d="M21 17v2a2 2 0 0 1-2 2h-2"/><path d="M7 21H5a2 2 0 0 1-2-2v-2"/><line x1="7" y1="12" x2="17" y2="12"/>',
    "bell": '<path d="M18 8A6 6 0 0 0 6 8c0 7-3 9-3 9h18s-3-2-3-9"/><path d="M13.73 21a2 2 0 0 1-3.46 0"/>',
    "file": '<path d="M14 2H6a2 2 0 0 0-2 2v16a2 2 0 0 0 2 2h12a2 2 0 0 0 2-2V8z"/><polyline points="14 2 14 8 20 8"/><line x1="16" y1="13" x2="8" y2="13"/><line x1="16" y1="17" x2="8" y2="17"/>',
}
MSGS = {
    "added": "账号已添加。建议先点「同步申请状态」确认能登录并看到个人信息。",
    "saved": "已保存。",
    "started": "任务已提交, 正在后台执行, 页面会自动刷新。",
    "busy": "该账号已有任务在运行, 请等待完成。",
}


def mask_phone(p: str | None) -> str:
    p = p or ""
    return p[:3] + "****" + p[-4:] if len(p) >= 7 else "***"


def fmt_dt(iso: str | None) -> str:
    return iso[:16].replace("T", " ") if iso else "—"


def next_run_text(a) -> str:
    """「下次执行」一栏: 密码错误的账号处于暂停, 已停用的账号不再定时, 都不显示时间。"""
    if a.get("state") == "auth_error":
        return "已暂停"
    return fmt_dt(a.get("next_run_at")) if a.get("enabled", True) else "已停用"


@dataclass
class AppContext:
    store: Store
    auth: Auth
    executor: Any  # submit(account_id, task) / current / pending()
    notifier: Notifier
    scheduler: Any = None
    started_at: float = field(default_factory=time.time)


def create_app(ctx: AppContext, templates_dir: str | Path | None = None) -> FastAPI:
    app = FastAPI(title="深圳小汽车增量指标助手", docs_url=None, redoc_url=None)
    app.state.ctx = ctx
    templates = Jinja2Templates(directory=str(templates_dir or Path(__file__).parent / "templates"))
    templates.env.globals.update(
        mask_phone=mask_phone, fmt_dt=fmt_dt, next_run_text=next_run_text, STATE_LABEL=STATE_LABEL, TASKS=TASKS,
        MSGS=MSGS, ICONS=ICONS,
        REG_TYPES=VALID_REG_TYPES, REG_TYPE_LABEL=REG_TYPE_LABEL, PERSON_TYPES=PERSON_TYPES, CHANNELS=CHANNELS,
        TRIGGER_LABEL=TRIGGER_LABEL,
        CHANNEL_FIELDS={k: list(v["fields"]) + list(v.get("optional", ())) for k, v in CHANNELS.items()},
        CHANNEL_HINTS={k: v["hint"] for k, v in CHANNELS.items()},
    )
    # 共享宏注册成全局: 上面几项就位之后再取, 宏体在取 .module 时求值
    macros = templates.env.get_template("_macros.html").module
    templates.env.globals.update(
        icon=macros.icon, badge=macros.badge, run_badge=macros.run_badge, step_badge=macros.step_badge, notice=macros.notice
    )
    app.mount("/static", StaticFiles(directory=str(Path(__file__).parent / "static")), name="static")

    def now() -> str:
        from datetime import datetime

        return datetime.now().astimezone().replace(microsecond=0).isoformat()

    # ---------- 鉴权依赖 ----------

    async def guard(request: Request):
        if not ctx.auth.has_password:
            return RedirectResponse("/setup", status_code=303)
        csrf = ctx.auth.session_csrf(request)
        if not csrf:
            return RedirectResponse("/login", status_code=303)
        return None

    async def page(request: Request, template: str, ctx_extra: dict, status_code: int = 200):
        """鉴权 + 渲染; 未登录直接重定向。"""
        denied = await guard(request)
        if denied:
            return denied
        base = {
            "request": request, "csrf": ctx.auth.session_csrf(request), "path": request.url.path,
            "current": getattr(ctx.executor, "current", None), "pending": getattr(ctx.executor, "pending", lambda: 0)(),
            "scheduler_alive": bool(ctx.scheduler and ctx.scheduler.is_alive()),
            "login_cooldown": ctx.store.get_setting("login_cooldown_until"),
            "daily_sync": ctx.store.get_setting("daily_sync") or {"enabled": True, "time": "09:00"},
            "refresh": bool(ctx_extra.get("refresh")),
            "msg_text": MSGS.get(ctx_extra.get("msg") or "", ctx_extra.get("msg") if ctx_extra.get("msg") not in MSGS else None),
        }
        return templates.TemplateResponse(request, template, {**base, **ctx_extra}, status_code=status_code)

    async def form_of(request: Request):
        form = await request.form()
        if not ctx.auth.check_csrf(request, form.get("csrf")):
            raise PermissionError("会话已失效或令牌不匹配, 请刷新页面重试")
        return form

    @app.exception_handler(PermissionError)
    async def _forbidden(request: Request, exc: PermissionError):
        return HTMLResponse(f"<h1>403</h1><p>{exc}</p><p><a href='/'>返回首页</a></p>", status_code=403)

    # ---------- 基础 ----------

    @app.get("/healthz")
    async def healthz():
        return JSONResponse({"ok": True, "started_at": ctx.started_at, "time": now()})

    @app.get("/setup")
    async def setup(request: Request):
        if ctx.auth.has_password:
            return RedirectResponse("/", status_code=303)
        return templates.TemplateResponse(request, "login.html", {"request": request, "error": None})

    @app.post("/setup")
    async def setup_post(request: Request):
        if ctx.auth.has_password:
            return RedirectResponse("/", status_code=303)
        form = await request.form()
        pw, pw2 = str(form.get("password", "")), str(form.get("password2", ""))
        if len(pw) < 8:
            return templates.TemplateResponse(request, "login.html", {"request": request, "error": "口令至少 8 位"}, status_code=400)
        if pw != pw2:
            return templates.TemplateResponse(request, "login.html", {"request": request, "error": "两次输入不一致"}, status_code=400)
        ctx.auth.set_password(pw)
        resp = RedirectResponse("/", status_code=303)
        ctx.auth.login(resp)
        return resp

    @app.get("/login")
    async def login(request: Request, error: str | None = None):
        if not ctx.auth.has_password:
            return RedirectResponse("/setup", status_code=303)
        return templates.TemplateResponse(request, "login.html", {"request": request, "error": error})

    @app.post("/login")
    async def login_post(request: Request):
        form = await request.form()
        if ctx.auth.check_password(str(form.get("password", ""))):
            resp = RedirectResponse("/", status_code=303)
            ctx.auth.login(resp)
            return resp
        time.sleep(1)  # 拖慢口令爆破
        return templates.TemplateResponse(request, "login.html", {"request": request, "error": "口令错误"}, status_code=401)

    @app.post("/logout")
    async def logout(request: Request):
        form = await request.form()
        resp = RedirectResponse("/login", status_code=303)
        if ctx.auth.check_csrf(request, form.get("csrf")):
            ctx.auth.logout(resp)
        return resp

    # ---------- 概览 ----------

    @app.get("/")
    async def overview(request: Request):
        accounts = ctx.store.list_accounts()
        extra = {
            "accounts": accounts,
            "runs": ctx.store.list_runs(limit=12),
            "changes": ctx.store.query("SELECT * FROM status_changes ORDER BY id DESC LIMIT 12"),
            "n_error": sum(1 for a in accounts if a.state in ("error", "auth_error")),
            "n_blocked": sum(1 for a in accounts if a.state == "blocked"),
            "next_run": min(
                (a.next_run_at for a in accounts if a.enabled and a.next_run_at and a.state != "auth_error"), default=None
            ),
            "daily_sync": ctx.store.get_setting("daily_sync"),
            "tasks": list(TASKS.values()),
            # 有任务在跑时整页自动刷新, 结果出来后停
            "refresh": any(a.state == "running" for a in accounts) or bool(getattr(ctx.executor, "current", None)),
        }
        return await page(request, "overview.html", extra)

    # ---------- 账号 ----------

    def _validate(data: dict, *, require_password: bool) -> tuple[dict, list[str]]:
        errors, clean = [], {}
        label = str(data.get("label", "")).strip()
        phone = re.sub(r"\D", "", str(data.get("phone", "")))
        if not label:
            errors.append("请填写账号备注")
        if not re.fullmatch(r"1\d{10}", phone):
            errors.append("手机号应为 11 位")
        reg = str(data.get("reg_type", "PTC"))
        if reg not in VALID_REG_TYPES:
            errors.append("申请类型不合法")
        try:
            day, hour, minute = int(data.get("schedule_day", 2)), int(data.get("schedule_hour", 9)), int(data.get("schedule_minute", 30))
            if not (1 <= day <= 28 and 0 <= hour <= 23 and 0 <= minute <= 59):
                raise ValueError
        except ValueError:
            errors.append("定时时间不合法 (日 1–28, 时 0–23, 分 0–59)")
            day, hour, minute = 2, 9, 30
        ptype = str(data.get("person_type", "")).strip()
        if ptype and ptype not in PERSON_TYPES:
            errors.append("身份类型不合法")
        pw = str(data.get("password", "") or "")
        if require_password and not pw:
            errors.append("请填写官网登录密码")
        clean.update(
            label=label, phone=phone, reg_type=reg, person_type=ptype, schedule_day=day, schedule_hour=hour,
            schedule_minute=minute, address_override=str(data.get("address_override", "")).strip(),
            post_code_override=str(data.get("post_code_override", "")).strip(), password=pw,
        )
        return clean, errors

    @app.get("/accounts")
    async def accounts(request: Request):
        return await page(request, "accounts.html", {"accounts": ctx.store.list_accounts(), "msg": None, "err": None})

    @app.get("/accounts/new")
    async def account_new(request: Request):
        return await page(request, "account_form.html", {
            "mode": "new", "a": None, "errors": [], "values": {"reg_type": "PTC", "schedule_day": 2, "schedule_hour": 9, "schedule_minute": 30},
        })

    @app.post("/accounts/new")
    async def account_create(request: Request):
        form = await form_of(request)
        clean, errors = _validate(dict(form), require_password=True)
        if not errors:
            try:
                a = ctx.store.create_account(label=clean["label"], phone=clean["phone"], password=clean["password"], now=now(),
                                             reg_type=clean["reg_type"], person_type=clean["person_type"],
                                             schedule_day=clean["schedule_day"], schedule_hour=clean["schedule_hour"],
                                             schedule_minute=clean["schedule_minute"], address_override=clean["address_override"],
                                             post_code_override=clean["post_code_override"])
            except ValueError as e:
                errors.append(str(e))
            else:
                if ctx.scheduler:
                    ctx.scheduler.plan_account(a.id)
                return RedirectResponse(f"/accounts/{a.id}?msg=added", status_code=303)
        values = {k: v for k, v in dict(form).items() if k != "password"}
        return await page(request, "account_form.html", {"mode": "new", "a": None, "errors": errors, "values": values}, status_code=400)

    @app.get("/accounts/{account_id}")
    async def account_detail(request: Request, account_id: int, tab: str = "profile", msg: str | None = None):
        a = ctx.store.get_account(account_id)
        if not a:
            return RedirectResponse("/accounts", status_code=303)
        import json

        st = ctx.store.get_state(account_id) or {}
        latest = json.loads(st.get("latest_json") or "null") if st.get("latest_json") else None
        extra = {
            "a": ctx.store.query_one(
                "SELECT a.*, s.state, s.state_text, s.last_sync_at, s.last_run_at, s.next_run_at FROM accounts a "
                "LEFT JOIN account_state s ON s.account_id=a.id WHERE a.id=?", (account_id,)),
            "tab": tab, "msg": msg, "latest": latest,
            "runs": ctx.store.list_runs(account_id=account_id, limit=50),
            "changes": ctx.store.list_status_changes(account_id),
            "snapshots": ctx.store.list_snapshots(account_id, limit=30),
            "refresh": bool(ctx.store.active_run(account_id)),
        }
        return await page(request, "account_detail.html", extra, status_code=200)

    @app.post("/accounts/{account_id}")
    async def account_update(request: Request, account_id: int):
        form = await form_of(request)
        if not ctx.store.get_account(account_id):
            return RedirectResponse("/accounts", status_code=303)
        clean, errors = _validate(dict(form), require_password=False)
        if errors:
            a = ctx.store.get_account(account_id)
            values = {**dict(a), **{k: v for k, v in dict(form).items()}}
            return await page(request, "account_form.html", {"mode": "edit", "a": a, "errors": errors, "values": values}, status_code=400)
        ctx.store.update_account(
            account_id, now=now(), password=clean["password"] or None, label=clean["label"], phone=clean["phone"],
            reg_type=clean["reg_type"], person_type=clean["person_type"], schedule_day=clean["schedule_day"],
            schedule_hour=clean["schedule_hour"], schedule_minute=clean["schedule_minute"],
            address_override=clean["address_override"], post_code_override=clean["post_code_override"],
            enabled=bool(form.get("enabled")),
        )
        # 密码错误后自动任务是暂停的; 改了密码才算解除, 只改备注不算
        if clean["password"] and (ctx.store.get_state(account_id) or {}).get("state") == "auth_error":
            ctx.store.set_state(account_id, state="idle", state_text="")
        if ctx.scheduler:
            ctx.scheduler.plan_account(account_id)
        return RedirectResponse(f"/accounts/{account_id}?tab=settings&msg=saved", status_code=303)

    @app.post("/accounts/{account_id}/delete")
    async def account_delete(request: Request, account_id: int):
        await form_of(request)
        ctx.store.delete_account(account_id)
        return RedirectResponse("/accounts", status_code=303)

    @app.post("/accounts/{account_id}/run")
    async def account_run(request: Request, account_id: int):
        form = await form_of(request)
        task = str(form.get("task", "sync"))
        if task not in TASKS:
            raise PermissionError("未知任务")
        if not ctx.store.get_account(account_id):
            return RedirectResponse("/accounts", status_code=303)
        if ctx.store.active_run(account_id):
            return RedirectResponse(f"/accounts/{account_id}?tab=runs&msg=busy", status_code=303)
        ctx.executor.submit(account_id, task)
        return RedirectResponse(f"/accounts/{account_id}?tab=runs&msg=started", status_code=303)

    # ---------- 运行记录 ----------

    @app.get("/runs")
    async def runs(request: Request, account_id: int | None = None):
        return await page(request, "runs.html", {
            "runs": ctx.store.list_runs(account_id=account_id, limit=200), "accounts": ctx.store.list_accounts(),
            "account_id": account_id,
        })

    @app.get("/runs/{run_id}")
    async def run_detail(request: Request, run_id: int):
        run = ctx.store.get_run(run_id)
        if not run:
            return RedirectResponse("/runs", status_code=303)
        return await page(request, "run_detail.html", {"run": run, "steps": ctx.store.get_run_steps(run_id)})

    # ---------- 设置 ----------

    def _notify_cfg(form) -> dict:
        keys = ("type", "url", "token", "sendkey", "secret", "host", "port", "user", "password", "to")
        notify = {k: str(form.get(f"notify_{k}", "")).strip() for k in keys}
        return {} if not notify["type"] else notify

    @app.get("/settings")
    async def settings(request: Request, msg: str | None = None, err: str | None = None):
        current = ctx.notifier.config
        return await page(request, "settings.html", {
            # 邮箱授权码只写不读: 页面不带明文, 只告诉用户有没有存过
            "notify": {k: v for k, v in current.items() if k != "password"}, "notify_has_password": bool(current.get("password")),
            "daily_sync": ctx.store.get_setting("daily_sync") or {"enabled": True, "time": "09:00"},
            "msg": msg, "err": err,
        })

    def _save_notify(notify: dict):
        """校验并应用通知配置; 不合法时带回错误重定向, 由调用方返回。"""
        current = ctx.notifier.config
        if notify and notify["type"] == "email" and not notify["password"] and current.get("type") == "email":
            if current.get("user") != notify["user"]:
                return RedirectResponse("/settings?err=" + quote("换了发件邮箱, 需要重新填写授权码"), status_code=303)  # 旧授权码属于另一个邮箱
            notify["password"] = current["password"]  # 授权码留空 = 沿用已保存的
        try:
            ctx.notifier.configure(notify)
        except ValueError as e:
            return RedirectResponse(f"/settings?err={quote(str(e))}", status_code=303)
        ctx.store.set_setting("notify", to_storage(notify, ctx.store.cred_key))
        return None

    @app.post("/settings")
    async def settings_save(request: Request):
        form = await form_of(request)
        rejected = _save_notify(_notify_cfg(form))
        if rejected:
            return rejected
        ds_time = str(form.get("sync_time", "09:00")).strip()
        if not re.fullmatch(r"([01]\d|2[0-3]):[0-5]\d", ds_time):
            ds_time = "09:00"
        ctx.store.set_setting("daily_sync", {"enabled": bool(form.get("daily_enabled")), "time": ds_time})
        return RedirectResponse("/settings?msg=saved", status_code=303)

    @app.post("/settings/notify/test")
    async def notify_test(request: Request):
        """「保存并发送测试」: 带了渠道字段就先按表单保存, 再往这个渠道发一条测试消息。"""
        form = await form_of(request)
        if "notify_type" in form:
            rejected = _save_notify(_notify_cfg(form))
            if rejected:
                return rejected
        ok, msg = ctx.notifier.send_test()
        return RedirectResponse(f"/settings?{'msg' if ok else 'err'}={quote(msg)}", status_code=303)

    @app.post("/settings/password")
    async def password_change(request: Request):
        """修改面板口令: 验证当前口令, 新口令至少 8 位且两次一致。"""
        form = await form_of(request)
        current, new, confirm = (str(form.get(k, "")) for k in ("current", "new", "confirm"))
        if not ctx.auth.check_password(current):
            return RedirectResponse("/settings?err=" + quote("当前口令不正确"), status_code=303)
        if len(new) < 8:
            return RedirectResponse("/settings?err=" + quote("新口令至少 8 位"), status_code=303)
        if new != confirm:
            return RedirectResponse("/settings?err=" + quote("两次输入的新口令不一致"), status_code=303)
        ctx.auth.set_password(new)
        return RedirectResponse("/settings?msg=" + quote("面板口令已更新"), status_code=303)

    return app
