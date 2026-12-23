"""Persistent index of Google 3D cache files and compatible descriptor content."""
from __future__ import annotations

import hashlib
import json
import logging
import os
import sqlite3
import threading
import zlib
from pathlib import Path
from typing import Any
from urllib.parse import parse_qsl, urlencode, urljoin, urlsplit, urlunsplit

logger = logging.getLogger(__name__)
VOLATILE_PARAMS = {"session", "key", "access_token", "token"}


def descriptor_mapping(data: dict[str, Any], host_dir: Path, path: Path) -> tuple[str, bytes] | None:
    root = data.get("root")
    if not isinstance(root, dict) or not isinstance(root.get("boundingVolume"), dict):
        return None
    document = json.loads(json.dumps(data))
    base = f"https://tile.googleapis.com/{path.relative_to(host_dir)}"
    references: dict[str, str] = {}

    def visit(node: dict[str, Any], indices: tuple[int, ...]) -> None:
        content = node.get("content")
        if isinstance(content, dict) and isinstance(content.get("uri"), str):
            parsed = urlsplit(urljoin(base, content["uri"]))
            if parsed.username or parsed.password:
                raise ValueError("Descriptor URI contains user credentials")
            stable = sorted((k, v) for k, v in parse_qsl(parsed.query, keep_blank_values=True)
                            if k not in VOLATILE_PARAMS)
            references[".".join(map(str, indices))] = urlunsplit(
                (parsed.scheme, parsed.netloc, parsed.path, urlencode(stable), "")
            )
            content["uri"] = [parsed.scheme, parsed.hostname, Path(parsed.path).suffix, stable]
        for position, child in enumerate(node.get("children", [])):
            if isinstance(child, dict):
                visit(child, (*indices, position))

    visit(document["root"], ())
    shape = json.dumps(document, sort_keys=True, separators=(",", ":")).encode()
    payload = json.dumps(references, separators=(",", ":")).encode()
    return hashlib.sha256(shape).hexdigest(), zlib.compress(payload, level=1)


class Google3DIndex:
    def __init__(self, cache_dir: Path):
        self.root = (cache_dir / "3d" / "tile.googleapis.com").resolve()
        cache_dir.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        self._scan_lock = threading.Lock()
        self._connection = sqlite3.connect(cache_dir / "google-3d-index.sqlite3", check_same_thread=False)
        self._connection.execute("PRAGMA journal_mode=WAL")
        self._connection.execute("PRAGMA synchronous=NORMAL")
        version = self._connection.execute("PRAGMA user_version").fetchone()[0]
        if version not in (0, 1, 2):
            self._connection.close()
            raise RuntimeError(f"Unsupported 3D cache index version: {version}")
        self._connection.executescript("""
            CREATE TABLE IF NOT EXISTS metadata (key TEXT PRIMARY KEY, value TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS files (
                path TEXT PRIMARY KEY, mtime_ns INTEGER NOT NULL, size INTEGER NOT NULL,
                ctime_ns INTEGER NOT NULL DEFAULT 0
            );
            CREATE TABLE IF NOT EXISTS descriptors (
                path TEXT PRIMARY KEY, shape TEXT NOT NULL, references_blob BLOB NOT NULL
            );
            CREATE INDEX IF NOT EXISTS descriptor_shape ON descriptors(shape);
        """)
        columns = {row[1] for row in self._connection.execute("PRAGMA table_info(files)")}
        if "ctime_ns" not in columns:
            self._connection.execute("ALTER TABLE files ADD COLUMN ctime_ns INTEGER NOT NULL DEFAULT 0")
        self._connection.execute("PRAGMA user_version=2")
        self._connection.commit()

    def close(self) -> None:
        with self._lock:
            self._connection.close()

    def complete(self) -> bool:
        with self._lock:
            return self._connection.execute(
                "SELECT value FROM metadata WHERE key='complete'"
            ).fetchone() == ("1",)

    def status(self) -> dict[str, int | bool]:
        with self._lock:
            ready = self._connection.execute(
                "SELECT value FROM metadata WHERE key='complete'"
            ).fetchone() == ("1",)
            files = self._connection.execute("SELECT COUNT(*) FROM files").fetchone()[0]
            descriptors = self._connection.execute("SELECT COUNT(*) FROM descriptors").fetchone()[0]
        return {"ready": ready, "reconciling": self._scan_lock.locked(),
                "files": files, "descriptors": descriptors}

    @staticmethod
    def _is_descriptor(name: str) -> bool:
        return name.endswith(".json") or ".json__q_" in name

    def _read_entry(self, path: Path) -> tuple[str, int, int, int, tuple[str, bytes] | None]:
        before = path.stat()
        mapping = None
        if self._is_descriptor(path.name):
            try:
                data = json.loads(path.read_bytes())
                if isinstance(data, dict):
                    mapping = descriptor_mapping(data, self.root, path)
            except (ValueError, TypeError, AttributeError) as error:
                logger.warning("Cannot index cached 3D descriptor %s: %s", path, error)
        after = path.stat()
        if (before.st_mtime_ns, before.st_size, before.st_ctime_ns) != (
            after.st_mtime_ns, after.st_size, after.st_ctime_ns
        ):
            raise OSError(f"3D cache file changed while indexing: {path}")
        return str(path.relative_to(self.root)), after.st_mtime_ns, after.st_size, after.st_ctime_ns, mapping

    def _save_entries(self, entries: list[tuple[str, int, int, int, tuple[str, bytes] | None]]) -> set[str]:
        changed: set[str] = set()
        with self._lock, self._connection:
            for path, mtime, size, ctime, mapping in entries:
                try:
                    stat = (self.root / path).stat()
                except FileNotFoundError:
                    changed.add(path)
                    continue
                if (stat.st_mtime_ns, stat.st_size, stat.st_ctime_ns) != (mtime, size, ctime):
                    changed.add(path)
                    continue
                self._connection.execute(
                    "INSERT OR REPLACE INTO files(path, mtime_ns, size, ctime_ns) VALUES (?, ?, ?, ?)",
                    (path, mtime, size, ctime),
                )
                self._connection.execute("DELETE FROM descriptors WHERE path=?", (path,))
                if mapping:
                    self._connection.execute(
                        "INSERT INTO descriptors(path, shape, references_blob) VALUES (?, ?, ?)",
                        (path, mapping[0], mapping[1]),
                    )
        return changed

    def record(self, path: Path) -> None:
        last_error: OSError | None = None
        for _ in range(3):
            try:
                if not self._save_entries([self._read_entry(path)]):
                    return
            except FileNotFoundError:
                raise
            except OSError as error:
                last_error = error
                continue
        raise OSError(f"Cannot index changing 3D cache file: {path}") from last_error

    def snapshot(self) -> tuple[dict[str, tuple[Path, ...]], set[str]]:
        with self._lock:
            files = {row[0] for row in self._connection.execute("SELECT path FROM files")}
            groups: dict[str, list[Path]] = {}
            for path, shape in self._connection.execute("SELECT path, shape FROM descriptors"):
                groups.setdefault(shape, []).append(self.root / path)
        return {key: tuple(paths) for key, paths in groups.items()}, files

    def candidates(self, shape: str) -> list[tuple[Path, int, int, int, bytes]]:
        with self._lock:
            rows = self._connection.execute(
                "SELECT d.path, f.mtime_ns, f.size, f.ctime_ns, d.references_blob "
                "FROM descriptors d JOIN files f ON f.path=d.path "
                "WHERE d.shape=? ORDER BY f.mtime_ns DESC", (shape,),
            ).fetchall()
        return [(self.root / path, mtime, size, ctime, payload) for path, mtime, size, ctime, payload in rows]

    def shape_for(self, path: Path) -> str | None:
        with self._lock:
            row = self._connection.execute(
                "SELECT shape FROM descriptors WHERE path=?", (str(path.relative_to(self.root)),)
            ).fetchone()
        return row[0] if row else None

    def reconcile(self, stop: threading.Event, only_if_incomplete: bool = False) -> bool:
        with self._scan_lock:
            if stop.is_set():
                return False
            if only_if_incomplete and self.complete():
                return True
            with self._lock:
                old = {path: (mtime, size, ctime) for path, mtime, size, ctime in self._connection.execute(
                    "SELECT path, mtime_ns, size, ctime_ns FROM files"
                )}
            seen: set[str] = set()
            changed: set[str] = set()
            entries = []
            ctimes: list[tuple[int, str, int, int]] = []
            errors: list[OSError] = []
            for directory, _, filenames in os.walk(self.root, onerror=errors.append):
                for name in filenames:
                    if stop.is_set():
                        return False
                    if name.endswith((".meta.json", ".tmp")):
                        continue
                    path = Path(directory) / name
                    relative = str(path.relative_to(self.root))
                    seen.add(relative)
                    try:
                        stat = path.stat()
                        previous = old.get(relative)
                        if previous == (stat.st_mtime_ns, stat.st_size, 0):
                            ctimes.append((stat.st_ctime_ns, relative, stat.st_mtime_ns, stat.st_size))
                        elif previous != (stat.st_mtime_ns, stat.st_size, stat.st_ctime_ns):
                            entries.append(self._read_entry(path))
                    except FileNotFoundError:
                        seen.discard(relative)
                    except (OSError, ValueError, TypeError) as error:
                        logger.warning("Cannot index cached 3D file %s: %s", path, error)
                        errors.append(OSError(str(error)))
                    if len(entries) >= 128:
                        changed.update(self._save_entries(entries))
                        entries.clear()
                    if len(ctimes) >= 512:
                        self._save_ctimes(ctimes)
                        ctimes.clear()
            if entries:
                changed.update(self._save_entries(entries))
            if ctimes:
                self._save_ctimes(ctimes)
            if stop.is_set():
                return False
            for relative in changed:
                path = self.root / relative
                try:
                    self.record(path)
                except FileNotFoundError:
                    seen.discard(relative)
                except OSError as error:
                    logger.warning("Cannot index cached 3D file %s: %s", path, error)
                    errors.append(error)
            if errors:
                raise RuntimeError(f"3D cache index reconciliation encountered {len(errors)} errors")
            with self._lock, self._connection:
                for relative in old.keys() - seen:
                    if not (self.root / relative).is_file():
                        self._connection.execute("DELETE FROM descriptors WHERE path=?", (relative,))
                        self._connection.execute("DELETE FROM files WHERE path=?", (relative,))
                self._connection.execute(
                    "INSERT OR REPLACE INTO metadata(key, value) VALUES ('complete', '1')"
                )
            return True

    def _save_ctimes(self, entries: list[tuple[int, str, int, int]]) -> None:
        with self._lock, self._connection:
            self._connection.executemany(
                "UPDATE files SET ctime_ns=? WHERE path=? AND mtime_ns=? AND size=? AND ctime_ns=0",
                entries,
            )
