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
        pinned = data.get("pinned")
        if pinned and name in pinned:
            pinned.remove(name)
        data.get("tags", {}).pop(name, None)
        recent = data.get("recent")
        if recent:
            data["recent"] = [e for e in recent if not (e and e[0] == name)]
        queries = data.get("queries")
        if queries:
            data["queries"] = [q for q in queries if q.get("conn") != name]
        self._save(data)

    # ------------------------------------------------------------------
    # Pinned (favorite) connections
    # ------------------------------------------------------------------

    def get_pinned(self) -> List[str]:
        """Names of connections the user pinned to the top, in pin order."""
        return self._load().get("pinned", [])

    def is_pinned(self, name: str) -> bool:
        return name in self._load().get("pinned", [])

    def set_pinned(self, name: str, pinned: bool):
        data = self._load()
        lst = data.setdefault("pinned", [])
        if pinned and name not in lst:
            lst.append(name)
        elif not pinned and name in lst:
            lst.remove(name)
        self._save(data)

    # ------------------------------------------------------------------
    # Per-connection color / emoji tags
    # ------------------------------------------------------------------

    def get_tags(self) -> Dict[str, str]:
        """Map of connection name → tag (emoji/short text); missing = untagged."""
        return self._load().get("tags", {})

    def get_tag(self, name: str) -> str:
        return self._load().get("tags", {}).get(name, "")

    def set_tag(self, name: str, tag: str):
        """Set a connection's tag; an empty/blank tag clears it."""
        data = self._load()
        tags = data.setdefault("tags", {})
        tag = (tag or "").strip()
        if tag:
            tags[name] = tag
        else:
            tags.pop(name, None)
        self._save(data)

    # ------------------------------------------------------------------
    # Recently opened namespaces (connection / db / collection)
    # ------------------------------------------------------------------

    def get_recent(self) -> List[List[str]]:
        """Recently opened [name, db, col] namespaces, most-recent first."""
        return self._load().get("recent", [])

    def record_recent(self, name: str, db: str, col: str, limit: int = 10):
        """Move a namespace to the front of the recent list (deduped, capped).

        Skips the write when the namespace is already most-recent, so re-querying
        the same document view on each keystroke doesn't rewrite settings.json.
        """
        entry = [name, db, col]
        data = self._load()
        lst = data.get("recent", [])
        if lst and lst[0] == entry:
            return
        lst = [e for e in lst if e != entry]
        lst.insert(0, entry)
        data["recent"] = lst[:limit]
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

    def list_collections_info(self, uri: str, db_name: str,
                              timeout_ms: int = 5000) -> Dict[str, dict]:
        """Map each non-system collection to {'type', 'count'}, using one client.

        'type' is 'collection', 'view', or 'timeseries'. 'count' is the estimated
        document count, or None for views / when counting fails.
        """
        key = f"colinfo:{uri}:{db_name}"
        hit = self._cache.get(key)
        if hit is not None:
            return hit
        from pymongo import MongoClient
        client = MongoClient(uri, serverSelectionTimeoutMS=timeout_ms)
        try:
            db = client[db_name]
            info: Dict[str, dict] = {}
            for spec in db.list_collections():
                name = spec.get("name", "")
                if name.startswith("system."):
                    continue
                ctype = spec.get("type", "collection")
                count: Optional[int] = None
                if ctype != "view":
                    try:
                        count = db[name].estimated_document_count()
                    except Exception:
                        count = None
                info[name] = {"type": ctype, "count": count}
            self._cache.set(key, info)
            return info
        finally:
            client.close()

    # ------------------------------------------------------------------
    # Saved queries
    # ------------------------------------------------------------------

    def get_queries(self) -> List[dict]:
        """List of saved queries, most-recently saved first."""
        return self._load().get("queries", [])

    def save_query(self, qname: str, conn: str, db: str, col: str, filter_str: str):
        """Upsert a saved query by name (replaces existing with the same name)."""
        data = self._load()
        queries = [q for q in data.get("queries", []) if q.get("name") != qname]
        queries.insert(0, {"name": qname, "conn": conn, "db": db, "col": col,
                           "filter": filter_str})
        data["queries"] = queries
        self._save(data)

    def remove_query(self, qname: str):
        data = self._load()
        data["queries"] = [q for q in data.get("queries", []) if q.get("name") != qname]
        self._save(data)

    def find_document_by_id(self, uri: str, db_name: str, col_name: str,
                            id_value, timeout_ms: int = 5000) -> Optional[dict]:
        """Fetch exactly one document by its _id value. Returns None if not found."""
        from pymongo import MongoClient
        client = MongoClient(uri, serverSelectionTimeoutMS=timeout_ms)
        try:
            return client[db_name][col_name].find_one({"_id": id_value})
        finally:
            client.close()

    def list_documents(self, uri: str, db_name: str, col_name: str,
                       limit: int = 50, timeout_ms: int = 5000,
                       query: dict = None, sort_dir: int = None,
                       skip: int = 0) -> List[dict]:
        """Fetch up to `limit` documents from a collection (cached for the TTL).

        `query` is a MongoDB filter dict; None / {} means fetch all documents.
        `sort_dir` is -1 (desc) or 1 (asc) on _id; None = natural order.
        `skip` is the number of documents to skip (for pagination).
        """
        q = query or {}
        import json as _json
        key = f"docs:{uri}:{db_name}:{col_name}:{limit}:{sort_dir}:{skip}:{_json.dumps(q, sort_keys=True)}"
        hit = self._cache.get(key)
        if hit is not None:
            return hit
        from pymongo import MongoClient
        client = MongoClient(uri, serverSelectionTimeoutMS=timeout_ms)
        try:
            cursor = client[db_name][col_name].find(q)
            if sort_dir is not None:
                cursor = cursor.sort("_id", sort_dir)
            if skip:
                cursor = cursor.skip(skip)
            docs: List[dict] = list(cursor.limit(limit))
            self._cache.set(key, docs)
            return docs
        finally:
            client.close()

    # ------------------------------------------------------------------
    # Document rendering helpers
    # ------------------------------------------------------------------

    @staticmethod
    def parse_id_candidate(text: str):
        """Try to parse `text` as a typed _id value.

        Returns (parsed_value, True) on success, (None, False) if not recognized.
        Recognized forms:
          - 24 hex chars          → ObjectId
          - "quoted string"       → str (inner value)
          - bare integer          → int
        """
        text = text.strip()
        if len(text) == 24 and all(c in "0123456789abcdefABCDEF" for c in text):
            try:
                from bson import ObjectId
                return ObjectId(text), True
            except Exception:
                pass
        if len(text) >= 2 and text[0] == '"' and text[-1] == '"':
            return text[1:-1], True
        if text.lstrip("-").isdigit():
            return int(text), True
        return None, False

    @staticmethod
    def doc_id_str(doc: dict) -> str:
        """The _id rendered as the headline value for a document row."""
        if "_id" not in doc:
            return "(no _id)"
        return MongoManager._fmt_value(doc["_id"])

    @staticmethod
    def doc_to_json(doc: dict) -> str:
        """Full document as Extended-JSON string (BSON-safe) for copying."""
        try:
            from bson import json_util
            return json_util.dumps(doc, indent=2)
        except Exception:
            return str(doc)

    @staticmethod
    def mongosh_find_snippet(db_name: str, col_name: str, doc: dict) -> str:
        """Paste-ready mongosh one-liner that fetches this document by _id."""
        id_literal = MongoManager._mongosh_literal(doc.get("_id"))
        return (f'db.getSiblingDB("{db_name}").{col_name}'
                f'.findOne({{ _id: {id_literal} }})')

    @staticmethod
    def _mongosh_literal(v) -> str:
        """Render an _id value as a mongosh literal (ObjectId/string/number/etc.)."""
        try:
            from bson import ObjectId
        except Exception:
            ObjectId = None  # type: ignore
        if ObjectId is not None and isinstance(v, ObjectId):
            return f'ObjectId("{v}")'
        if isinstance(v, bool):
            return "true" if v else "false"
        if isinstance(v, (int, float)):
            return str(v)
        if isinstance(v, str):
            return '"' + v.replace("\\", "\\\\").replace('"', '\\"') + '"'
        # Fallback for other BSON types — Extended JSON is at least unambiguous
        try:
            from bson import json_util
            return json_util.dumps(v)
        except Exception:
            return f'"{v}"'

    @staticmethod
    def summarize_document(doc: dict, max_fields: int = 8, max_len: int = 160) -> str:
        """Compact 'key: value • key: value' preview of a document's other fields."""
        parts: List[str] = []
        for k, v in doc.items():
            if k == "_id":
                continue
            parts.append(f"{k}: {MongoManager._fmt_value(v)}")
            if len(parts) >= max_fields:
                break
        s = "   •   ".join(parts)
        if len(s) > max_len:
            s = s[: max_len - 1] + "…"
        return s or "(only _id)"

    @staticmethod
    def _fmt_value(v, max_str: int = 48) -> str:
        """Stringify a single BSON/JSON value compactly for previews."""
        from datetime import datetime
        try:
            from bson import ObjectId
        except Exception:
            ObjectId = None  # type: ignore

        if v is None:
            return "null"
        if isinstance(v, bool):
            return "true" if v else "false"
        if ObjectId is not None and isinstance(v, ObjectId):
            return str(v)
        if isinstance(v, (int, float)):
            return str(v)
        if isinstance(v, datetime):
            return v.isoformat(sep=" ", timespec="seconds")
        if isinstance(v, str):
            return v if len(v) <= max_str else v[: max_str - 1] + "…"
        if isinstance(v, dict):
            keys = list(v.keys())
            inner = ", ".join(keys[:4]) + ("…" if len(keys) > 4 else "")
            return "{" + inner + "}"
        if isinstance(v, (list, tuple)):
            return f"[{len(v)} items]"
        s = str(v)
        return s if len(s) <= max_str else s[: max_str - 1] + "…"

    # ------------------------------------------------------------------
    # Helpers
    # ------------------------------------------------------------------

    @staticmethod
    def mask_uri(uri: str) -> str:
        """Hide password in URI for display. mongodb://user:PASS@host → user:***@host"""
        return re.sub(r"(://[^:@/]+):([^@/]+)(@)", r"\1:***\3", uri)

    @staticmethod
    def host_from_uri(uri: str) -> str:
        """Extract host[:port] (or comma-separated hosts) from a Mongo URI."""
        rest = re.sub(r"^mongodb(\+srv)?://", "", uri)
        if "@" in rest:
            rest = rest.split("@", 1)[1]
        return rest.split("/", 1)[0].split("?", 1)[0]

    @staticmethod
    def uri_with_db(uri: str, db_name: str) -> str:
        """Return `uri` with `db_name` as the default-database path segment.

        Compass opens connected to whatever database the URI path names, so this
        lets us launch it at a chosen namespace. Any existing path/db is replaced
        and the `?options` query string is preserved. Returns `uri` unchanged if
        it isn't a recognizable mongodb:// URI.
        """
        from urllib.parse import quote
        base, sep, query = uri.partition("?")
        m = re.match(r"^(mongodb(?:\+srv)?://)(.*)$", base)
        if not m:
            return uri
        prefix, rest = m.group(1), m.group(2)
        if "@" in rest:
            creds, _, hostpath = rest.partition("@")
            creds += "@"
        else:
            creds, hostpath = "", rest
        hosts = hostpath.split("/", 1)[0]
        base = f"{prefix}{creds}{hosts}/{quote(db_name, safe='')}"
        return base + (sep + query if sep else "")
