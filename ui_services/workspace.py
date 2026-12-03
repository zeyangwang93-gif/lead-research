"""Initialize a private, restart-safe workspace. Historical databases are only opened mode=ro."""
import json
import shutil
import sqlite3
from contextlib import closing, contextmanager
from pathlib import Path
from stat import S_ISREG
from uuid import uuid4

from database_safety import live_path, publishing_stage, readonly, testing, validate_write
from outreach_store import require_current
import contacts
import mail_drafts

ROOT=Path(__file__).resolve().parents[1]
HOME=ROOT/"data/web_ui_workspace"
ACCEPT=ROOT/"results/ui_acceptance"
PRIMARY=Path("results/tidenvo-de-final-qa/review.sqlite3")
SEARCH_LEDGER=Path("results/tidenvo-de-20261130-01/ledger.sqlite3")
UI_SCHEMA="""
CREATE TABLE IF NOT EXISTS ui_tasks(id TEXT PRIMARY KEY, supplier TEXT NOT NULL, kind TEXT NOT NULL,
 params TEXT NOT NULL, state TEXT NOT NULL, started TEXT NOT NULL, finished TEXT, result TEXT, error TEXT, progress TEXT);
CREATE UNIQUE INDEX IF NOT EXISTS ui_active ON ui_tasks(supplier,kind) WHERE state='running';
CREATE TABLE IF NOT EXISTS ui_search_calls(id INTEGER PRIMARY KEY,task TEXT NOT NULL REFERENCES ui_tasks(id),
 query TEXT NOT NULL,state TEXT NOT NULL,http_status INTEGER,hits INTEGER,error TEXT,created TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS ui_added(prospect_id TEXT PRIMARY KEY REFERENCES prospects(id),created TEXT NOT NULL);
"""

def backup(source,dest):
    dest=validate_write(dest)
    if live_path(dest):
        raise ValueError("正式数据库不能用作备份目标")
    if dest==source.resolve() or (dest.exists() and dest.samefile(source)):
        raise ValueError("备份源和目标数据库相同")
    dest.parent.mkdir(parents=True,exist_ok=True)
    with closing(readonly(source)) as src,closing(sqlite3.connect(dest,timeout=30)) as target:
        src.backup(target)
        return dict(mode=src.execute("PRAGMA journal_mode").fetchone()[0],tables=[r[0] for r in src.execute(
            "SELECT name FROM sqlite_master WHERE type='table' ORDER BY name")])

@contextmanager
def snapshot_stage(parent):
    # A Windows TemporaryDirectory is owner-only. A same-volume rename keeps
    # that ACL, even when the web server runs as a different project user.
    parent=parent.resolve(strict=True)
    stage=parent/(".ui-init-"+uuid4().hex[:16])
    stage.mkdir()  # Inherit the configured project data-directory permissions.
    try:
        yield stage
    finally:
        if stage.exists() and stage.resolve().parent==parent and not stage.is_junction() and not stage.is_symlink():
            shutil.rmtree(stage)

class Workspace:
    def __init__(self,root=HOME):
        self.root=Path(root).resolve()
        if self.root!=HOME and self.root!=ACCEPT and ACCEPT not in self.root.parents:
            raise ValueError("工作目录必须位于 UI 工作区或独立验收区")
        self.db=self.root/("workspace.sqlite3" if self.root==HOME else "test_ui_acceptance.db")

    def path(self,*parts):
        p=self.root.joinpath(*parts).resolve()
        if self.root not in p.parents or (p.is_file() and p.stat().st_nlink>1):
            raise ValueError("路径不属于独立工作区")
        return p

    @contextmanager
    def connect(self,write=False):
        path=self.path(self.db.name)
        if write:
            validate_write(path)
        conn=(sqlite3.connect(path.as_uri()+"?mode=rw",uri=True,timeout=30) if write else readonly(path))
        with closing(conn),conn:
            conn.row_factory=sqlite3.Row
            conn.execute("PRAGMA foreign_keys=ON")
            yield conn

    def _initialized(self):
        try:
            try:
                self.root.stat()
            except FileNotFoundError:
                return False
            for name in ("inventory.json",self.db.name):
                path=self.path(name)
                try:
                    if S_ISREG(path.stat().st_mode):
                        continue
                except FileNotFoundError:
                    pass
                raise ValueError(f"工作区缺少文件 {path}，请检查已有备份")
        except PermissionError as error:
            raise ValueError(f"当前 Windows 账户无法访问 {error.filename or self.root}，请检查 UI 工作区的访问权限") from error
        return True

    def upgrade(self):
        validate_write(self.db)
        if not self._initialized():
            return self.initialize(create=True) if self.root==HOME else self.initialize(Workspace())
        with self.connect(True) as db:
            contacts.migrate(db,upgrade_live=self.root==HOME)
        return self

    def initialize(self,source_workspace=None,*,create=False):
        if testing():
            validate_write(self.db)
        if self._initialized():
            with self.connect() as db:
                require_current(db)
            return self
        if self.root==HOME and not create:
            raise ValueError("请先运行 start_web_ui.bat --upgrade-workspace 创建正式工作区")
        validate_write(self.db)
        self.root.parent.mkdir(parents=True,exist_ok=True)
        with snapshot_stage(self.root.parent) as stage, publishing_stage(self.root,stage):
            if source_workspace:
                if self.root==HOME:
                    raise ValueError("正式 UI 工作区不能从测试库初始化")
                source=source_workspace
                backup(source.db,stage/self.db.name)
                with closing(readonly(stage/self.db.name)) as copied:
                    if copied.execute("SELECT 1 FROM ui_tasks WHERE state='running' LIMIT 1").fetchone():
                        raise ValueError("工作区有正在执行的任务，结束后可创建一致的验收副本")
                    searches=[r[0] for r in copied.execute("SELECT id FROM ui_tasks WHERE kind='search'")]
                for task in searches:
                    run=source.path("runs",task)
                    for item in run.rglob("*"):
                        if not item.is_file() or item.name.endswith(("-wal","-shm","-journal")):
                            continue
                        rel=item.relative_to(source.root)
                        checked=source.path(rel)
                        dest=stage/rel
                        if item.suffix.lower() in (".db",".sqlite",".sqlite3"):
                            backup(checked,dest)
                        else:
                            dest.parent.mkdir(parents=True,exist_ok=True)
                            shutil.copyfile(checked,dest)
                inventory=json.loads(source.path("inventory.json").read_text("utf8"))
                for item in inventory:
                    if item["source"]!=PRIMARY.as_posix():
                        backup(source.path("archives",item["source"]),stage/"archives"/item["source"])
                shutil.copytree(source.path("profiles"),stage/"profiles")
            else:
                if self.root!=HOME:
                    raise ValueError("验收库须从 UI 工作区快照初始化")
                inventory=[]
                for base in ("results","profiles","data"):
                    for p in sorted((ROOT/base).rglob("*")):
                        if (p.suffix.lower() not in (".db",".sqlite",".sqlite3") or not p.is_file()
                                or ACCEPT in p.parents or HOME in p.parents or any(n.startswith(".ui-init-") for n in p.parts)):
                            continue
                        rel=p.relative_to(ROOT)
                        info=backup(p,stage/self.db.name if rel==PRIMARY else stage/"archives"/rel)
                        inventory.append(dict(source=rel.as_posix(),**info))
                for p in (ROOT/"profiles").rglob("*.json"):
                    dest=stage/p.relative_to(ROOT)
                    dest.parent.mkdir(parents=True,exist_ok=True)
                    shutil.copyfile(p,dest)
            if not (stage/self.db.name).is_file():
                raise ValueError("缺少最新真实业务数据库")
            with closing(sqlite3.connect(stage/self.db.name,timeout=30)) as db:
                bootstrap=contacts.SCHEMA+mail_drafts.SCHEMA+UI_SCHEMA
                if not contacts.migrate(db,bootstrap=bootstrap):
                    db.executescript(bootstrap)
            (stage/"inventory.json").write_text(json.dumps(inventory,ensure_ascii=False,indent=2),"utf8")
            try:
                stage.rename(self.root)
            except FileExistsError:
                if not self._initialized():
                    raise
        return self
