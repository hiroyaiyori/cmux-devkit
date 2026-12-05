"""Private preview cache. Only UUID directories created by this cache are removed."""
import contextlib
import fcntl
import hashlib
import json
import os
import shutil
import sqlite3
import time
import uuid
from pathlib import Path

GB = 1_000_000_000
WEEK = 7 * 24 * 60 * 60


@contextlib.contextmanager
def locked(path):
    with open(path, "a+b") as handle:
        fcntl.flock(handle, fcntl.LOCK_EX)
        yield


class Cache:
    def __init__(self, root, limit=5 * GB, goal=4 * GB, ttl=WEEK, clock=time.time):
        self.root = Path(root)
        self.limit, self.goal, self.ttl, self.clock = limit, goal, ttl, clock
        self.objects = self.root / "objects"
        self.objects.mkdir(parents=True, exist_ok=True, mode=0o700)
        (self.root / "locks").mkdir(exist_ok=True, mode=0o700)
        self.db = sqlite3.connect(self.root / "index.sqlite", timeout=30)
        self.db.row_factory = sqlite3.Row
        self.db.executescript("""
            CREATE TABLE IF NOT EXISTS entry(
                id TEXT PRIMARY KEY, source TEXT, version TEXT, name TEXT, size INTEGER, used REAL);
            CREATE INDEX IF NOT EXISTS lookup ON entry(source, version, used);
            CREATE TABLE IF NOT EXISTS pin(id TEXT, tab TEXT, PRIMARY KEY(id,tab));
        """)

    def close(self):
        self.db.close()

    def global_lock(self):
        return locked(self.root / "index.lock")

    def preview(self, source, transfer, viewer, progress, force=False):
        # Lock stripes also bound the number of tiny lock files as paths accumulate.
        key = hashlib.sha256(json.dumps(source, ensure_ascii=True).encode()).hexdigest()
        with locked(self.root / "locks" / key[:2]):
            progress("確認中…")
            meta = transfer.stat()
            version = json.dumps(meta["version"])
            name = Path(meta["name"]).name
            if name in ("", ".", ".."):
                raise ValueError("invalid file name")
            with self.global_lock(), self.db:
                row = self.db.execute(
                    "SELECT * FROM entry WHERE source=? AND version=? ORDER BY used DESC LIMIT 1",
                    (key, version)).fetchone()
                existing = self.objects / row["id"] / row["name"] if row else None
                if (not force and existing and existing.is_file()
                        and existing.stat().st_size == meta["size"]):
                    self._open(row["id"], row["name"], viewer)
                    progress("キャッシュから表示")
                    return "hit"
            ident = uuid.uuid4().hex
            # A staging directory is visible to other cleaners. A held lock
            # lets them distinguish a live download from an interrupted one.
            directory = self.objects / ident
            with self.global_lock():
                directory.mkdir(mode=0o700)
                guard = open(directory / ".transfer", "xb")
                fcntl.flock(guard, fcntl.LOCK_EX)
            try:
                payload = directory / "file"
                payload.mkdir()
                dest = payload / name
                transfer.download(meta, dest, progress)
                if dest.stat().st_size != meta["size"]:
                    raise RuntimeError("転送サイズが一致しません。再度開いてください")
                relative = str(Path("file") / name)
                with self.global_lock(), self.db:
                    self.db.execute("INSERT INTO entry VALUES (?,?,?,?,?,?)",
                                    (ident, key, version, relative, meta["size"], self.clock()))
                    # Keep completed bytes on viewer failure so retry is a cache hit.
                    self.db.commit()
                    self._open(ident, relative, viewer)
                progress("転送完了・プレビューを開きました")
                return "download"
            finally:
                with self.global_lock():
                    if not self.db.execute("SELECT 1 FROM entry WHERE id=?", (ident,)).fetchone():
                        shutil.rmtree(directory)
                    guard.close()

    def _open(self, ident, name, viewer):
        pins = [r[0] for r in self.db.execute("SELECT tab FROM pin WHERE id=?", (ident,))]
        tab = viewer.open(self.objects / ident / name, pins)
        self.db.execute("INSERT OR IGNORE INTO pin VALUES (?,?)", (ident, tab))
        self.db.execute("UPDATE entry SET used=? WHERE id=?", (self.clock(), ident))

    def clean(self, live_tabs):
        """Query live tabs under the lock. None means cmux could not be inspected."""
        with self.global_lock(), self.db:
            live = live_tabs() if self.db.execute("SELECT 1 FROM pin LIMIT 1").fetchone() else set()
            if live is not None:
                self.db.executemany("DELETE FROM pin WHERE tab=?", [
                    (r[0],) for r in self.db.execute("SELECT DISTINCT tab FROM pin") if r[0] not in live])
            entries = list(self.db.execute("""SELECT e.*, EXISTS(SELECT 1 FROM pin WHERE pin.id=e.id)
                                          AS pinned FROM entry e ORDER BY used"""))
            known = {e["id"] for e in entries}
            for directory in self.objects.iterdir():
                if directory.name in known or not self.owned(directory):
                    continue
                lock = directory / ".transfer"
                if lock.is_file():
                    with open(lock, "rb") as handle:
                        try:
                            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
                        except BlockingIOError:
                            continue
                        shutil.rmtree(directory)
                elif not any(directory.iterdir()):
                    directory.rmdir()
            size = sum(e["size"] for e in entries)
            trim = size > self.limit
            for e in entries:
                if e["pinned"]:
                    continue
                expired = self.clock() - e["used"] >= self.ttl
                if expired or e["size"] > self.limit or (trim and size > self.goal):
                    directory = self.objects / e["id"]
                    if self.owned(directory):
                        shutil.rmtree(directory)
                    self.db.execute("DELETE FROM entry WHERE id=?", (e["id"],))
                    size -= e["size"]
            return size

    @staticmethod
    def owned(directory):
        try:
            return (uuid.UUID(hex=directory.name).hex == directory.name
                    and not directory.is_symlink() and directory.is_dir())
        except ValueError:
            return False
