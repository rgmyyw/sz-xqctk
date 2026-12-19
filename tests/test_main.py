"""应用装配 (build_context): 密钥文件的生成与沿用, ADMIN_PASSWORD 只在还没有口令时播种, 通知配置里的邮件授权码在启动时解密。"""
import os

from app.main import build_context
from app.notify import to_storage
from tests.test_notify import EMAIL


def test_secret_key_is_generated_once_and_reused(tmp_path):
    ctx = build_context(tmp_path)
    key_file = tmp_path / "secret_key"
    saved = key_file.read_text().strip()
    assert len(saved) == 64
    assert (key_file.stat().st_mode & 0o777) == 0o600
    assert build_context(tmp_path).store.cred_key == ctx.store.cred_key  # 重启后还是同一把密钥, 已存的账号密码才解得开


def test_empty_secret_key_file_is_regenerated(tmp_path):
    """写入中途被杀会留下空文件; 空密钥派生出的加密密钥人人可算, 不能沿用。"""
    (tmp_path / "secret_key").write_text("")
    build_context(tmp_path)
    assert len((tmp_path / "secret_key").read_text().strip()) == 64


def test_env_secret_key_wins_without_touching_data_dir(tmp_path, monkeypatch):
    monkeypatch.setenv("SECRET_KEY", "z" * 64)
    build_context(tmp_path)
    assert not (tmp_path / "secret_key").exists()


def test_env_secret_key_blank_is_treated_as_unset(tmp_path, monkeypatch):
    """.env.example 里写的是 SECRET_KEY= (空值), 必须等同于没配。"""
    monkeypatch.setenv("SECRET_KEY", "")
    build_context(tmp_path)
    assert len((tmp_path / "secret_key").read_text().strip()) == 64


def test_admin_password_env_only_seeds_first_time(tmp_path, monkeypatch):
    monkeypatch.setenv("ADMIN_PASSWORD", "")
    assert not build_context(tmp_path).auth.has_password
    monkeypatch.setenv("ADMIN_PASSWORD", "env-pass-1234")
    ctx = build_context(tmp_path)
    assert ctx.auth.check_password("env-pass-1234")
    ctx.auth.set_password("panel-pass-123")
    monkeypatch.setenv("ADMIN_PASSWORD", "other-pass-123")
    ctx = build_context(tmp_path)
    assert ctx.auth.check_password("panel-pass-123") and not ctx.auth.check_password("other-pass-123")


def test_default_data_dir_comes_from_env(tmp_path, monkeypatch):
    monkeypatch.setenv("DATA_DIR", str(tmp_path / "nested"))
    build_context()
    assert os.listdir(tmp_path / "nested")  # 目录不存在会自动建出来


def test_notify_email_password_is_decrypted_at_startup(tmp_path):
    ctx = build_context(tmp_path)
    ctx.store.set_setting("notify", to_storage(EMAIL, ctx.store.cred_key))
    again = build_context(tmp_path)  # 重启: 用同一把密钥把授权码解回内存
    assert again.notifier.config == EMAIL


def test_undecryptable_notify_password_disables_notify_instead_of_crashing(tmp_path, monkeypatch):
    """换了 SECRET_KEY (或只恢复数据库没恢复密钥): 程序照常启动, 通知停用等用户重填。"""
    monkeypatch.setenv("SECRET_KEY", "a" * 64)
    ctx = build_context(tmp_path)
    ctx.store.set_setting("notify", to_storage(EMAIL, ctx.store.cred_key))
    monkeypatch.setenv("SECRET_KEY", "b" * 64)
    again = build_context(tmp_path)
    assert again.notifier.config == {} and again.notifier.send_test() == (False, "未配置通知渠道")
