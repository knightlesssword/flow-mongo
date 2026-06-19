import json
import re
import time
from pathlib import Path
from typing import Dict, List, Tuple, Optional


class TTLCache:
    """Simple in-process TTL cache — avoids reconnecting MongoDB on every keystroke."""

    def __init__(self, ttl: int = 30):
        self._store: dict = {}
        self._ttl = ttl

    def get(self, key: str):
        if key in self._store:
            val, exp = self._store[key]
            if time.monotonic() < exp:
                return val
            del self._store[key]
        return None

    def set(self, key: str, val):
        self._store[key] = (val, time.monotonic() + self._ttl)


class MongoManager:
    def __init__(self, settings_path: Path):
        self.settings_path = settings_path
        self._cache = TTLCache(ttl=30)
        self._ensure_settings()

    # ------------------------------------------------------------------
    # Settings I/O
    # ------------------------------------------------------------------

    def _ensure_settings(self):
        if not self.settings_path.exists():
            self.settings_path.write_text(
                json.dumps({"connections": {}}, indent=2), encoding="utf-8"
            )

    def _load(self) -> dict:
        try:
            return json.loads(self.settings_path.read_text(encoding="utf-8"))
        except Exception:
            return {"connections": {}}

    def _save(self, data: dict):
        self.settings_path.write_text(
            json.dumps(data, indent=2, ensure_ascii=False), encoding="utf-8"
        )

    # ------------------------------------------------------------------
    # Connection management
    # ------------------------------------------------------------------

    def get_connections(self) -> Dict[str, str]:
        return self._load().get("connections", {})

    def add_connection(self, name: str, uri: str):
        data = self._load()
        data.setdefault("connections", {})[name] = uri
        self._save(data)

    def remove_connection(self, name: str):
        data = self._load()
        data.get("connections", {}).pop(name, None)
        self._save(data)

    # ------------------------------------------------------------------
    # MongoDB operations (all with TTL cache)
    # ------------------------------------------------------------------

    def test_connection(self, uri: str, timeout_ms: int = 3000) -> Tuple[bool, str]:
        key = f"ping:{uri}"
        hit = self._cache.get(key)
        if hit is not None:
            return hit
        try:
            from pymongo import MongoClient
            from pymongo.errors import ConnectionFailure, ServerSelectionTimeoutError
            client = MongoClient(uri, serverSelectionTimeoutMS=timeout_ms)
            client.admin.command("ping")
            client.close()
            result: Tuple[bool, str] = (True, "Ping OK — server is reachable")
        except Exception as exc:
            result = (False, str(exc)[:160])
        self._cache.set(key, result)
        return result

    def list_databases(self, uri: str, timeout_ms: int = 5000) -> List[str]:
        key = f"dbs:{uri}"
        hit = self._cache.get(key)
        if hit is not None:
            return hit
        from pymongo import MongoClient
        client = MongoClient(uri, serverSelectionTimeoutMS=timeout_ms)
        try:
            dbs: List[str] = client.list_database_names()
            self._cache.set(key, dbs)
            return dbs
        finally:
            client.close()

    def list_collections(self, uri: str, db_name: str, timeout_ms: int = 5000) -> List[str]:
        key = f"cols:{uri}:{db_name}"
        hit = self._cache.get(key)
        if hit is not None:
            return hit
        from pymongo import MongoClient
        client = MongoClient(uri, serverSelectionTimeoutMS=timeout_ms)
        try:
            cols: List[str] = client[db_name].list_collection_names()
            self._cache.set(key, cols)
            return cols
        finally:
            client.close()

    def get_collection_count(self, uri: str, db_name: str, col_name: str,
                             timeout_ms: int = 5000) -> Optional[int]:
        key = f"count:{uri}:{db_name}:{col_name}"
        hit = self._cache.get(key)
        if hit is not None:
            return hit
        try:
            from pymongo import MongoClient
            client = MongoClient(uri, serverSelectionTimeoutMS=timeout_ms)
            try:
                count: int = client[db_name][col_name].estimated_document_count()
                self._cache.set(key, count)
                return count
            finally:
                client.close()
        except Exception:
            return None

    # ------------------------------------------------------------------
    # Helpers
    # ------------------------------------------------------------------

    @staticmethod
    def mask_uri(uri: str) -> str:
        """Hide password in URI for display. mongodb://user:PASS@host → user:***@host"""
        return re.sub(r"(://[^:@/]+):([^@/]+)(@)", r"\1:***\3", uri)
