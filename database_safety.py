"""SQLite path checks shared by the workspace, maintenance CLI and offline runner."""
from contextlib import contextmanager
from contextvars import ContextVar
import os
import sqlite3
import sys
from pathlib import Path
from urllib.parse import parse_qs, urlsplit
from urllib.request import url2pathname

ROOT = Path(__file__).resolve().parent
LIVE = ROOT / "data/web_ui_workspace/workspace.sqlite3"
ACCEPTANCE = ROOT / "results/ui_acceptance"


def testing():
    return (any(k in os.environ for k in ("LEAD_UI_BROWSER_FIXTURE", "LEAD_UI_TEST_WORKSPACE", "LEAD_OFFLINE_ROOT"))
            or os.environ.get("LEAD_UI_ACCEPTANCE", "0") != "0"
            or "PYTEST_CURRENT_TEST" in os.environ or "unittest" in sys.orig_argv)


def isolated_root(value):
    if not value or not Path(value).is_absolute():
        raise ValueError("验收必须指定绝对路径 LEAD_UI_TEST_WORKSPACE")
    path = Path(value).resolve()
    if ACCEPTANCE not in path.parents or LIVE.parent in path.parents:
        raise ValueError("验收工作区须为 results/ui_acceptance 下的独立子目录")
    return path


def configured_root():
    root = isolated_root(os.environ.get("LEAD_UI_TEST_WORKSPACE"))
    if "LEAD_OFFLINE_ROOT" in os.environ:
        scope = isolated_root(os.environ["LEAD_OFFLINE_ROOT"])
        if scope != root and scope not in root.parents:
            raise ValueError("测试工作区不在本次验收范围内")
    fixture = os.environ.get("LEAD_UI_BROWSER_FIXTURE")
    if fixture is not None and isolated_root(fixture) != root:
        raise ValueError("浏览器验收目录与测试工作区不一致")
    return root


def live_path(path):
    path = Path(path).resolve()
    return path == LIVE or (path.exists() and LIVE.exists() and path.samefile(LIVE))


_staging = ContextVar("workspace_staging", default=None)


@contextmanager
def publishing_stage(destination, stage):
    validate_write(destination / "test_ui_acceptance.db")
    if stage.parent!=destination.parent or not stage.name.startswith(".ui-init-"):
        raise ValueError("无效工作区暂存目录")
    token=_staging.set((destination,stage))
    try:
        yield
    finally:
        _staging.reset(token)


def validate_write(path, root=None):
    path = Path(path).resolve()
    if root is None and testing():
        root = isolated_root(os.environ.get("LEAD_OFFLINE_ROOT")) if "LEAD_OFFLINE_ROOT" in os.environ else configured_root()
    if root is not None:
        stage=_staging.get()
        staging=stage and (stage[0]==root or root in stage[0].parents) and stage[1] in path.parents
        if (root not in path.parents and not staging) or LIVE.parent in path.parents or live_path(path) or (path.exists() and path.stat().st_nlink > 1):
            raise ValueError("验收禁止写入隔离目录以外的数据库或文件别名")
    return path


def readonly(path):
    db = sqlite3.connect(Path(path).resolve().as_uri() + "?mode=ro", uri=True, timeout=30)
    db.row_factory = sqlite3.Row
    db.execute("PRAGMA query_only=ON")
    return db


def install_offline_guard(root):
    """Cover raw sqlite3.connect in tests and block non-loopback transports before imports."""
    root = isolated_root(root)
    attempts = []
    def guard(event, args):
        if event in ("socket.connect", "socket.getaddrinfo"):
            host = args[1][0] if event == "socket.connect" else args[0]
            if host not in ("localhost", "127.0.0.1", "::1"):
                attempts.append(str(host))
                raise PermissionError("离线验收禁止外部网络连接")
        if event != "sqlite3.connect":
            return
        target = os.fsdecode(args[0])
        if target == ":memory:":
            return
        if target.startswith("file:"):
            uri = urlsplit(target)
            if uri.netloc not in ("", "localhost"):
                raise ValueError("验收禁止远程 SQLite 路径")
            target = url2pathname(uri.path)
            if parse_qs(uri.query).get("mode") == ["ro"]:
                return
        validate_write(target, root)
    sys.addaudithook(guard)
    return attempts
