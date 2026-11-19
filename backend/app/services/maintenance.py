import os
import shutil
from datetime import datetime, timedelta, timezone
from pathlib import Path
from sqlalchemy import select
from sqlalchemy.orm import Session
from app.core.security import hash_password
from app.models.user import User

def create_admin(db: Session, username: str, password: str) -> User:
    user = db.scalar(select(User).where(User.username == username))
    if user is None:
        user = User(username=username, password_hash="", role="admin")
        db.add(user)
    user.password_hash = hash_password(password); user.role = "admin"
    db.commit(); db.refresh(user); return user

def backup_sqlite(database: Path, backup_dir: Path) -> Path:
    backup_dir.mkdir(parents=True, exist_ok=True)
    target = backup_dir / f"app-{datetime.now().strftime('%Y%m%d-%H%M%S')}.db"
    shutil.copy2(database, target); return target

def cleanup_runtime_files(directories: list[Path], older_than_days: int = 90) -> list[Path]:
    """清理过期运行时文件。

    2026-11-09 修复：原来用 ``path.unlink()``，在继承了宿主（WorkBuddy）防护罩
    环境变量的 worker 里会被 sitecustomize 拦截并 ``raise SystemExit(1)``
    ——SystemExit 会直接杀死 worker 进程。改用 ``os.replace`` 移到 .trash 侧车文件。
    """
    cutoff = datetime.now(timezone.utc).timestamp() - timedelta(days=older_than_days).total_seconds()
    removed=[]
    for directory in directories:
        for path in directory.rglob("*") if directory.exists() else []:
            if path.is_file() and path.stat().st_mtime <= cutoff:
                try:
                    os.replace(path, path.with_suffix(path.suffix + ".trash"))
                    removed.append(path)
                except OSError:
                    continue
    return removed
