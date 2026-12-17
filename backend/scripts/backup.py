"""Create verified local MathCraft snapshots on the Linux deployment host."""

import argparse
import fcntl
import gzip
import os
import re
import sqlite3
import tarfile
import time
from contextlib import closing
from datetime import datetime, timedelta, timezone
from pathlib import Path
from tempfile import TemporaryDirectory

BEIJING = timezone(timedelta(hours=8))
ROOT = Path("/srv/backend")
OUTPUT = Path("/backups")
DATABASES = ("mathcraft.db", "chroma/chroma.sqlite3")


def snapshot(source: Path, target: Path) -> None:
    """Include committed WAL transactions without copying SQLite sidecars."""
    deadline = time.monotonic() + 1800

    def progress(status: int, remaining: int, total: int) -> None:
        if time.monotonic() > deadline:
            raise TimeoutError("SQLite backup timed out")

    if source.stat().st_size == 0:
        raise ValueError("Empty database")
    with (
        closing(sqlite3.connect(source.as_uri() + "?mode=ro", uri=True)) as live,
        closing(sqlite3.connect(target)) as copy,
    ):
        live.backup(copy, pages=256, progress=progress)
        if copy.execute("PRAGMA integrity_check").fetchall() != [("ok",)]:
            raise ValueError("SQLite integrity check failed")


def archive(work: Path) -> Path:
    """Package data and the mounted backend configuration without following links."""
    data = ROOT / "data"
    package = work / "snapshot.tar.gz"
    excluded = {db + suffix for db in DATABASES for suffix in ("", "-wal", "-shm", "-journal")}
    with tarfile.open(package, "w:gz", compresslevel=3) as tar:
        tar.add(ROOT / ".env", "backend.env", recursive=False)
        for db in DATABASES:
            source = data / db
            if db != DATABASES[0] and not source.exists():
                continue
            target = work / source.name
            snapshot(source, target)
            tar.add(target, "data/" + db)
        for directory, folders, files in os.walk(data, onerror=raise_walk_error):
            base = Path(directory)
            if base == data and "tmp" in folders:
                folders.remove("tmp")
            for name in files:
                path = base / name
                relative = path.relative_to(data).as_posix()
                if relative not in excluded and not path.is_symlink() and path.is_file():
                    tar.add(path, "data/" + relative, recursive=False)
    with gzip.open(package) as stream:
        while stream.read(1024 * 1024):
            pass
    return package


def raise_walk_error(error: OSError) -> None:
    """Fail closed when part of the data tree cannot be read."""
    raise error


def backup(kind: str) -> None:
    """Publish atomically under an exclusive lock and prune only owned snapshots."""
    with (OUTPUT / ".lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        now = datetime.now(BEIJING)
        stamp = now.strftime("%Y%m%d-%H%M%S-%f")
        name = f"mathcraft-{kind}-{stamp}.tar.gz"
        with TemporaryDirectory(dir=OUTPUT) as tmp:
            package = archive(Path(tmp))
            with package.open("rb") as handle:
                os.fsync(handle.fileno())
            package.replace(OUTPUT / name)
        print(f"Backup complete: {name}", flush=True)
        for path in OUTPUT.glob("mathcraft-*.tar.gz"):
            if re.fullmatch(r"mathcraft-(daily|deploy)-\d{8}-\d{6}-\d{6}\.tar\.gz", path.name):
                if path.stat().st_mtime < now.timestamp() - 7 * 86400:
                    path.unlink()


def last_daily() -> float:
    """Return the modification time of the latest complete scheduled archive."""
    return max(
        (path.stat().st_mtime for path in OUTPUT.glob("mathcraft-daily-*.tar.gz")),
        default=0,
    )


def schedule() -> None:
    """Catch up after downtime and retry failed backups every ten minutes."""
    while True:
        now = datetime.now(BEIJING)
        due = now.replace(hour=3, minute=0, second=0, microsecond=0)
        if now < due:
            due -= timedelta(days=1)
        try:
            if last_daily() < due.timestamp():
                backup("daily")
        except (OSError, sqlite3.Error, tarfile.TarError, ValueError) as exc:
            print(f"Daily backup failed: {type(exc).__name__}", flush=True)
            time.sleep(600)
            continue
        time.sleep(60)


if __name__ == "__main__":
    os.umask(0o077)
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("mode", choices=("schedule", "deploy", "manual", "check"))
    mode = parser.parse_args().mode
    if mode == "schedule":
        schedule()
    elif mode == "check":
        raise SystemExit(0 if time.time() - last_daily() < 25 * 3600 else 1)
    else:
        backup(mode)
