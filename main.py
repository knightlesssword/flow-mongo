"""
FlowMongo — Flow Launcher plugin for MongoDB connection management.

Usage (default action keyword "mg"; the real keyword is read from Flow's
settings, so all examples below follow whatever you renamed it to):
  mg                       List saved connections
  mg <filter>              Filter connections by name
  mg add <name> <uri>      Save a new connection  (names must not contain spaces)
  mg remove <name>         Remove a saved connection
  mg test <name>           Ping a connection and show result inline
  mg tag <name> <emoji>    Tag a connection (omit emoji to clear)
  mg recent                Jump back to a recently opened namespace

Navigation (set automatically when you select a result):
  mg :db <name>                  Browse databases for a connection
  mg :db <name> <filter>         Filter databases
  mg :col <name> <db>            Browse collections for a database
  mg :col <name> <db> <f>        Filter collections
  mg :doc <name> <db> <col>      Browse documents in a collection (_id + preview)
  mg :doc <name> <db> <col> <f>  Filter documents by id/field text

Selecting a document copies its full Extended-JSON to the clipboard.
Right-click any connection result for: copy URI, open Compass, test, remove.
"""

import sys
import json
import traceback
import os
import subprocess
from pathlib import Path

PLUGIN_DIR = Path(__file__).parent

# Our own plugin ID, used to find the user's action keyword in Flow's main
# Settings.json. Read from plugin.json so it can't drift out of sync.
try:
    PLUGIN_ID = json.loads(
        (PLUGIN_DIR / "plugin.json").read_text(encoding="utf-8")
    ).get("ID", "")
except Exception:
    PLUGIN_ID = ""

# Bundled dependencies (pip install pymongo --target lib/)
_lib = PLUGIN_DIR / "lib"
if _lib.exists():
    sys.path.insert(0, str(_lib))

sys.path.insert(0, str(PLUGIN_DIR))

from mongo_manager import MongoManager

# Map icon keys → relative paths (relative to plugin root for Flow Launcher)
_ICO = {
    "app":        "Images/app.png",
    "mongo":      "Images/mongo.png",
    "database":   "Images/database.png",
    "collection": "Images/collection.png",
    "add":        "Images/add.png",
    "remove":     "Images/remove.png",
    "error":      "Images/error.png",
    "test":       "Images/test.png",
    "copy":       "Images/copy.png",
    "back":       "Images/back.png",
}

# Methods that must not be dispatched as plugin action callbacks
_RESERVED = {"query", "context_menu", "initialize"}

# Preset color tags offered in the right-click palette: (label, emoji).
# The `mg tag` command can set any emoji/text; this is just the quick-pick set.
_TAG_PRESETS = [("Red", "🔴"), ("Green", "🟢"), ("Yellow", "🟡"), ("Blue", "🔵")]


def _result(title: str, subtitle: str = "", icon: str = "app",
            method: str = None, params: list = None,
            context=None, score: int = 50, no_hide: bool = False) -> dict:
    r: dict = {
        "Title": title,
        "SubTitle": subtitle,
        "IcoPath": _ICO.get(icon, _ICO["app"]),
        "Score": score,
    }
    if method:
        r["JsonRPCAction"] = {
            "method": method,
            "parameters": params or [],
            "dontHideAfterAction": no_hide,
        }
    if context is not None:
        r["ContextData"] = context
    return r


class MongoPlugin:
    def __init__(self):
        self.manager = MongoManager(PLUGIN_DIR / "settings.json")
        self._settings = {}   # populated per-request from the JSON-RPC envelope
        self._keyword = None  # cached action keyword (lazy, per-process)
        self._run()

    # ------------------------------------------------------------------
    # JSON-RPC loop
    # ------------------------------------------------------------------

    def _run(self):
        # Classic Flow Launcher "python" runtime: the script is invoked once
        # per request with the JSON-RPC request passed as a command-line
        # argument (NOT over a persistent stdin loop — that's python_v2).
        if len(sys.argv) > 1:
            self._handle_once(sys.argv[1])
            return

        # Fallback: newline-delimited stdin loop (manual testing only).
        # pythonw.exe may have sys.stdin == None, so guard carefully.
        stdin = sys.stdin
        if stdin is None:
            return
        try:
            import io
            # utf-8-sig strips BOM that some launchers (PowerShell) prepend
            stdin = io.TextIOWrapper(stdin.buffer, encoding="utf-8-sig")
        except (AttributeError, ValueError):
            pass
        for line in stdin:
            line = line.strip()
            if line:
                self._handle_once(line)

    def _handle_once(self, raw: str):
        raw = raw.lstrip("﻿").strip()
        if not raw:
            return
        try:
            req = json.loads(raw)
        except json.JSONDecodeError:
            return
        try:
            self._dispatch(req)
        except Exception:
            sys.stderr.write(traceback.format_exc())
        sys.stdout.flush()

    def _dispatch(self, req: dict):
        method = req.get("method", "")
        params = req.get("parameters") or req.get("params") or []
        rpc_id = req.get("id", 0)
        # Flow sends the user's plugin settings (from SettingsTemplate.yaml) in
        # every request envelope; keep them for the handlers that need them.
        self._settings = req.get("settings") or {}

        if method == "query":
            results = self.query(params[0] if params else "")
            self._send(rpc_id, results)

        elif method == "context_menu":
            results = self.context_menu(params[0] if params else [])
            self._send(rpc_id, results)

        elif method == "initialize":
            self._send(rpc_id, [])

        elif method not in _RESERVED and hasattr(self, method) and not method.startswith("_"):
            getattr(self, method)(*params)
            self._send(rpc_id, [])

        else:
            self._send(rpc_id, [])

    def _send(self, rpc_id, results):
        print(json.dumps({"id": rpc_id, "result": results}))
        sys.stdout.flush()

    def _doc_limit(self) -> int:
        """How many documents to fetch when browsing (Flow setting, default 50)."""
        try:
            n = int(self._settings.get("doc_limit", 50))
        except (TypeError, ValueError):
            return 50
        return max(1, min(n, 1000))

    def _action_keyword(self) -> str:
        """The user's current action keyword (default 'mg').

        Flow omits the keyword from the query envelope, so read it from Flow's
        main Settings.json — the user may have renamed it in the UI. Breadcrumb
        ChangeQuery actions must use the real keyword or navigation breaks.
        Cached per-process; any failure falls back to 'mg'.
        """
        if self._keyword is not None:
            return self._keyword
        kw = "mg"
        try:
            path = PLUGIN_DIR.parent.parent / "Settings" / "Settings.json"
            plugins = json.loads(path.read_text(encoding="utf-8"))["PluginSettings"]["Plugins"]
            words = plugins[PLUGIN_ID].get("ActionKeywords") or []
            first = (words[0] if words else "").strip()
            if first and first != "*":
                kw = first
        except Exception:
            pass
        self._keyword = kw
        return kw

    # ------------------------------------------------------------------
    # Query handler — called on every keystroke
    # ------------------------------------------------------------------

    def query(self, text: str) -> list:
        text = text.strip()

        # Sub-navigation injected by ChangeQuery actions
        if text.startswith(":db "):
            rest = text[4:].strip()
            parts = rest.split(" ", 1)
            name = parts[0]
            filt = parts[1] if len(parts) > 1 else ""
            return self._show_databases(name, filt)

        if text.startswith(":col "):
            rest = text[5:].strip()
            parts = rest.split(" ", 2)
            name = parts[0] if len(parts) > 0 else ""
            db   = parts[1] if len(parts) > 1 else ""
            filt = parts[2] if len(parts) > 2 else ""
            return self._show_collections(name, db, filt)

        if text.startswith(":doc "):
            rest = text[5:].strip()
            parts = rest.split(" ", 3)
            name = parts[0] if len(parts) > 0 else ""
            db   = parts[1] if len(parts) > 1 else ""
            col  = parts[2] if len(parts) > 2 else ""
            filt = parts[3] if len(parts) > 3 else ""
            return self._show_documents(name, db, col, filt, self._doc_limit())

        if text.startswith(":copyuri "):
            return self._confirm_copy_uri(text[9:].strip())

        # User-typed commands
        lower = text.lower()
        if lower.startswith("add "):
            return self._cmd_add(text[4:])
        if lower.startswith("remove "):
            return self._cmd_remove(text[7:].strip())
        if lower.startswith("test "):
            return self._cmd_test(text[5:].strip())
        if lower.startswith("tag "):
            return self._cmd_tag(text[4:].strip())
        if lower == "recent" or lower.startswith("recent "):
            return self._show_recent(text[6:].strip())

        if lower == "q" or lower.startswith("q "):
            return self._show_queries(text[2:].strip() if lower.startswith("q ") else "")

        # Default: filter & list saved connections
        return self._show_connections(text)

    # ------------------------------------------------------------------
    # Context menu (right-click a connection result)
    # ------------------------------------------------------------------

    def context_menu(self, data: list) -> list:
        if not data or len(data) < 2:
            return []

        # Saved query row: ["q", qname]
        if data[0] == "q":
            qname = data[1]
            return [
                _result(
                    f"Remove query '{qname}'", "Delete this saved query permanently",
                    icon="remove",
                    method="remove_query",
                    params=[qname],
                    score=100,
                ),
            ]

        # Document row context: [name, db, col, id_str]
        if len(data) >= 4:
            name, db, col, id_str = data[0], data[1], data[2], data[3]
            return [
                _result(
                    "Copy Document JSON", f"_id: {id_str}",
                    icon="copy",
                    method="copy_document",
                    params=[name, db, col, id_str],
                    score=100,
                ),
                _result(
                    "Copy _id", id_str,
                    icon="copy",
                    method="copy_to_clipboard",
                    params=[id_str],
                    score=90,
                ),
                _result(
                    "Copy mongosh snippet", f"db.getSiblingDB(\"{db}\").{col}.findOne(…)",
                    icon="copy",
                    method="copy_mongosh",
                    params=[name, db, col, id_str],
                    score=80,
                ),
                _result(
                    "Back to collection", f"{name}  ›  {db}  ›  {col}",
                    icon="back",
                    method="Flow.Launcher.ChangeQuery",
                    params=[f"{self._action_keyword()} :doc {name} {db} {col} ", True],
                    score=50, no_hide=True,
                ),
            ]

        # Database row context: [name, uri, db]
        if len(data) == 3:
            name, uri, db = data[0], data[1], data[2]
            return [
                _result(
                    "Open in Compass here", f"Launch Compass at '{name}'  ›  {db}",
                    icon="mongo",
                    method="open_compass_at",
                    params=[uri, db],
                    score=100,
                ),
            ]

        name, uri = data[0], data[1]
        masked = self.manager.mask_uri(uri)
        host = self.manager.host_from_uri(uri)
        pinned = self.manager.is_pinned(name)
        cur_tag = self.manager.get_tag(name)
        # Quick-pick color palette; clicking the active color (✓) clears it.
        palette = [
            _result(
                f"{emoji}  {label}" + ("  ✓" if emoji == cur_tag else ""),
                f"Clear tag from '{name}'" if emoji == cur_tag
                else f"Tag '{name}' {label.lower()}",
                icon="mongo",
                method="set_tag",
                params=[name, "" if emoji == cur_tag else emoji],
                score=score,
            )
            for (label, emoji), score in zip(_TAG_PRESETS, (109, 108, 107, 106))
        ]
        return [
            _result(
                "Unpin from top" if pinned else "Pin to top",
                f"'{name}' is pinned — Enter to unpin" if pinned
                else f"Keep '{name}' at the top of the connection list",
                icon="mongo",
                method="toggle_pin",
                params=[name],
                score=110,
            ),
            *palette,
            _result(
                "Copy Connection String", f"{masked}  —  includes password, asks to confirm",
                icon="copy",
                method="Flow.Launcher.ChangeQuery",
                params=[f"{self._action_keyword()} :copyuri {name} ", True],
                score=100, no_hide=True,
            ),
            _result(
                "Copy connection name", name,
                icon="copy",
                method="copy_to_clipboard",
                params=[name],
                score=95,
            ),
            _result(
                "Copy host", host,
                icon="copy",
                method="copy_to_clipboard",
                params=[host],
                score=92,
            ),
            _result(
                "Open in MongoDB Compass", f"Launch Compass with '{name}'",
                icon="mongo",
                method="open_compass",
                params=[uri],
                score=90,
            ),
            _result(
                "Test Connection", f"Ping '{name}'",
                icon="test",
                method="test_connection_notify",
                params=[name, uri],
                score=80,
            ),
            _result(
                f"Remove '{name}'", "Delete this saved connection permanently",
                icon="remove",
                method="remove_connection",
                params=[name],
                score=70,
            ),
        ]

    # ------------------------------------------------------------------
    # View helpers
    # ------------------------------------------------------------------

    def _command_hints(self) -> list:
        """Ordered list of (cmd_keyword, display_title, subtitle, icon) for discovery rows."""
        kw = self._action_keyword()
        return [
            ("add",    f"{kw} add <name> <uri>",   "Save a new connection",               "add"),
            ("remove", f"{kw} remove <name>",       "Remove a saved connection",           "remove"),
            ("test",   f"{kw} test <name>",         "Ping a connection",                   "test"),
            ("tag",    f"{kw} tag <name> <emoji>",  "Set a color/emoji tag on a connection","mongo"),
            ("recent", f"{kw} recent",              "Jump to recently opened namespaces",  "back"),
            ("q",      f"{kw} q",                   "List / run saved queries",            "collection"),
        ]

    def _show_connections(self, filt: str = "") -> list:
        kw = self._action_keyword()
        conns = self.manager.get_connections()
        hints = self._command_hints()

        if not conns:
            results = [_result(
                "No connections saved",
                f"Type:  {kw} add <name> <connection-uri>",
                icon="add", score=10,
            )]
            for i, (cmd, title, sub, icon) in enumerate(hints):
                results.append(_result(title, sub, icon=icon,
                    method="Flow.Launcher.ChangeQuery",
                    params=[f"{kw} {cmd} ", True],
                    score=5 - i, no_hide=True,
                ))
            return results

        filt_l = filt.lower()
        pinned = set(self.manager.get_pinned())
        tags = self.manager.get_tags()
        ordered = sorted(conns.items(), key=lambda kv: (kv[0] not in pinned, kv[0].lower()))
        results = []
        for name, uri in ordered:
            if filt_l and filt_l not in name.lower():
                continue
            masked = self.manager.mask_uri(uri)
            is_pin = name in pinned
            prefix = ("📌 " if is_pin else "") + (f"{tags[name]} " if tags.get(name) else "")
            results.append(_result(
                f"{prefix}{name}", masked,
                icon="mongo",
                method="Flow.Launcher.ChangeQuery",
                params=[f"{kw} :db {name} ", True],
                context=[name, uri],
                score=200 if is_pin else 100,
                no_hide=True,
            ))

        if not results:
            # filt matches no connection -- check if it's a command prefix
            cmd_matches = [(cmd, title, sub, icon) for cmd, title, sub, icon in hints
                           if cmd.startswith(filt_l)]
            if cmd_matches:
                return [
                    _result(title, sub, icon=icon,
                        method="Flow.Launcher.ChangeQuery",
                        params=[f"{kw} {cmd} ", True],
                        score=100 - i, no_hide=True)
                    for i, (cmd, title, sub, icon) in enumerate(cmd_matches)
                ]
            return [_result(f"No connections match '{filt}'", "", icon="error", score=0)]

        # Append command hints at the bottom of the connection list
        for i, (cmd, title, sub, icon) in enumerate(hints):
            results.append(_result(title, sub, icon=icon,
                method="Flow.Launcher.ChangeQuery",
                params=[f"{kw} {cmd} ", True],
                score=5 - i, no_hide=True,
            ))
        return results

    def _confirm_copy_uri(self, name: str) -> list:
        conns = self.manager.get_connections()
        if name not in conns:
            return [_result(f"Unknown connection '{name}'", "", icon="error")]
        return [
            _result(
                f"⚠  Copy URI for '{name}' WITH credentials",
                "Press Enter to copy the full connection string (includes password)  ›  Esc to cancel",
                icon="copy",
                method="copy_to_clipboard",
                params=[conns[name]],
                score=100,
            ),
        ]

    def _show_recent(self, filt: str = "") -> list:
        back = _result(
            "← All connections", "Return to connection list",
            icon="back",
            method="Flow.Launcher.ChangeQuery",
            params=[f"{self._action_keyword()} ", True],
            score=120, no_hide=True,
        )
        conns = self.manager.get_connections()
        filt_l = filt.lower()
        results = [back]
        score = 100
        for entry in self.manager.get_recent():
            if len(entry) != 3:
                continue
            name, db, col = entry
            if name not in conns:
                continue  # connection was removed — skip the dead link
            crumb = f"{name}  ›  {db}  ›  {col}"
            if filt_l and filt_l not in crumb.lower():
                continue
            results.append(_result(
                crumb, "Jump to these documents",
                icon="collection",
                method="Flow.Launcher.ChangeQuery",
                params=[f"{self._action_keyword()} :doc {name} {db} {col} ", True],
                score=score, no_hide=True,
            ))
            score -= 1

        if len(results) == 1:
            if filt:
                results.append(_result(f"No recent namespaces match '{filt}'", "", icon="error", score=0))
            else:
                results.append(_result(
                    "No recent namespaces yet",
                    "Browse a collection's documents and it'll appear here",
                    icon="collection", score=0,
                ))
        return results

    def _show_queries(self, rest: str = "") -> list:
        """Handle all 'q ...' sub-commands and the query list view."""
        kw = self._action_keyword()
        rest_l = rest.lower()

        if rest_l.startswith("save "):
            return self._cmd_q_save(rest[5:])
        if rest_l.startswith("remove "):
            return self._cmd_q_remove(rest[7:].strip())

        # List / filter saved queries
        back = _result(
            "<- All connections", "Return to connection list",
            icon="back",
            method="Flow.Launcher.ChangeQuery",
            params=[f"{kw} ", True],
            score=120, no_hide=True,
        )
        queries = self.manager.get_queries()
        conns = self.manager.get_connections()
        filt_l = rest.lower()
        results = [back]
        score = 100
        for q in queries:
            qname = q.get("name", "")
            conn = q.get("conn", "")
            db = q.get("db", "")
            col = q.get("col", "")
            fstr = q.get("filter", "")
            if conn not in conns:
                continue  # orphaned -- connection was removed
            if filt_l and filt_l not in qname.lower():
                continue
            subtitle = f"{conn}  /  {db}  /  {col}  --  {fstr}"
            results.append(_result(
                qname, subtitle,
                icon="collection",
                method="Flow.Launcher.ChangeQuery",
                params=[f"{kw} :doc {conn} {db} {col} {fstr} ", True],
                context=["q", qname],
                score=score, no_hide=True,
            ))
            score -= 1

        if len(results) == 1:
            if filt_l:
                results.append(_result(f"No saved queries match '{rest}'", "", icon="error", score=0))
            else:
                results.append(_result(
                    "No saved queries yet",
                    f"Browse a collection with a filter, then click 'Save as query...' at the bottom",
                    icon="add", score=0,
                ))
        else:
            results.append(_result(
                f"{kw} q remove <name>", "Remove a saved query",
                icon="remove", score=0,
            ))
        return results

    def _cmd_q_save(self, text: str) -> list:
        """Handle 'mg q save <name> <conn> <db> <col> <filter>'."""
        kw = self._action_keyword()
        parts = text.strip().split(" ", 4)
        if len(parts) < 4 or not parts[0].strip():
            return [_result(
                f"{kw} q save <name> <conn> <db> <col> <filter>",
                "Type a name for this query",
                icon="add", score=100,
            )]
        qname, conn, db, col = parts[0], parts[1], parts[2], parts[3]
        fstr = parts[4].strip() if len(parts) > 4 else ""
        if not fstr:
            return [_result(
                "No filter specified", "A saved query needs a filter expression",
                icon="error", score=100,
            )]
        conns = self.manager.get_connections()
        if conn not in conns:
            return [_result(f"Unknown connection '{conn}'", "", icon="error", score=100)]
        return [_result(
            f"Save query '{qname}'",
            f"{conn}  /  {db}  /  {col}  --  {fstr}",
            icon="add",
            method="save_query",
            params=[qname, conn, db, col, fstr],
            score=100,
        )]

    def _cmd_q_remove(self, name: str) -> list:
        kw = self._action_keyword()
        if not name:
            return [_result(f"{kw} q remove <name>", "Type the query name to remove",
                            icon="remove", score=100)]
        queries = self.manager.get_queries()
        matches = [q["name"] for q in queries if name.lower() in q["name"].lower()]
        if not matches:
            return [_result(f"No saved query matching '{name}'", "", icon="error", score=0)]
        return [
            _result(
                f"Remove query '{m}'", "Press Enter to permanently delete",
                icon="remove",
                method="remove_query",
                params=[m],
                score=100,
            )
            for m in matches
        ]

    def _show_databases(self, name: str, filt: str = "") -> list:
        conns = self.manager.get_connections()
        if name not in conns:
            return [_result(f"Unknown connection '{name}'", "", icon="error")]

        uri = conns[name]
        back = _result(
            "← All connections", "Return to connection list",
            icon="back",
            method="Flow.Launcher.ChangeQuery",
            params=[f"{self._action_keyword()} ", True],
            score=110, no_hide=True,
        )

        try:
            dbs = self.manager.list_databases(uri)
        except Exception as exc:
            return [back, _result("Connection failed", str(exc)[:100], icon="error", score=0)]

        filt_l = filt.lower()
        results = [back]
        for db in sorted(dbs):
            if filt_l and filt_l not in db.lower():
                continue
            results.append(_result(
                db, f"{name}  ›  database",
                icon="database",
                method="Flow.Launcher.ChangeQuery",
                params=[f"{self._action_keyword()} :col {name} {db} ", True],
                context=[name, uri, db],
                score=100, no_hide=True,
            ))

        if len(results) == 1:
            results.append(_result("No databases found", "", icon="error", score=0))
        return results

    def _show_collections(self, name: str, db: str, filt: str = "") -> list:
        conns = self.manager.get_connections()
        if name not in conns:
            return [_result(f"Unknown connection '{name}'", "", icon="error")]

        uri = conns[name]
        back = _result(
            f"← {name} / databases", "Return to database list",
            icon="back",
            method="Flow.Launcher.ChangeQuery",
            params=[f"{self._action_keyword()} :db {name} ", True],
            score=110, no_hide=True,
        )

        try:
            info = self.manager.list_collections_info(uri, db)
        except Exception as exc:
            return [back, _result("Failed to list collections", str(exc)[:100], icon="error", score=0)]

        filt_l = filt.lower()
        results = [back]
        for col in sorted(info):
            if filt_l and filt_l not in col.lower():
                continue

            ctype = info[col]["type"]
            count = info[col]["count"]
            if ctype == "view":
                detail = "view"
            else:
                docs = f"{count:,} docs" if count is not None else "collection"
                detail = f"{docs}  ·  {ctype}" if ctype != "collection" else docs
            subtitle = f"{name}  ›  {db}  ›  {detail}"

            results.append(_result(
                col, subtitle,
                icon="collection",
                method="Flow.Launcher.ChangeQuery",
                params=[f"{self._action_keyword()} :doc {name} {db} {col} ", True],
                context=[name, uri, db, col],
                score=100, no_hide=True,
            ))

        if len(results) == 1:
            results.append(_result(f"No collections in '{db}'", "", icon="error", score=0))
        return results

    def _show_documents(self, name: str, db: str, col: str, filt: str = "",
                        limit: int = 50) -> list:
        conns = self.manager.get_connections()
        if name not in conns:
            return [_result(f"Unknown connection '{name}'", "", icon="error")]

        uri = conns[name]
        back = _result(
            f"← {name} / {db} / collections", "Return to collection list",
            icon="back",
            method="Flow.Launcher.ChangeQuery",
            params=[f"{self._action_keyword()} :col {name} {db} ", True],
            score=110, no_hide=True,
        )

        # Parse |skip=N and |sort=N suffixes (order matters: sort last, skip first)
        skip = 0
        if "|skip=" in filt:
            filt, _, skip_tok = filt.rpartition("|skip=")
            filt = filt.rstrip()
            # sort suffix may be tucked inside skip_tok if both present
            if "|sort=" in skip_tok:
                skip_tok, _, sort_remainder = skip_tok.partition("|sort=")
            else:
                sort_remainder = None
            try:
                skip = max(0, int(skip_tok.strip()))
            except ValueError:
                skip = 0
            # re-attach sort suffix if it was after skip
            if sort_remainder is not None:
                filt = filt + "|sort=" + sort_remainder

        sort_dir = None
        if "|sort=" in filt:
            filt, _, sort_tok = filt.rpartition("|sort=")
            filt = filt.rstrip()
            try:
                sort_dir = int(sort_tok.strip())
                if sort_dir not in (-1, 1):
                    sort_dir = None
            except ValueError:
                sort_dir = None

        # Detect a direct _id lookup: 24-hex ObjectId, "quoted string", or integer
        id_value, is_id = self.manager.parse_id_candidate(filt)
        if is_id:
            try:
                doc = self.manager.find_document_by_id(uri, db, col, id_value)
            except Exception as exc:
                return [back, _result("_id lookup failed", str(exc)[:100], icon="error", score=0)]
            self.manager.record_recent(name, db, col)
            if doc is None:
                return [back, _result(f"No document with _id {filt.strip()}", "",
                                      icon="error", score=0)]
            id_str = self.manager.doc_id_str(doc)
            preview = self.manager.summarize_document(doc)
            return [
                back,
                _result(id_str, preview, icon="collection",
                        method="copy_document",
                        params=[name, db, col, id_str],
                        context=[name, db, col, id_str],
                        score=100),
            ]

        # Detect a server-side MongoDB query: filter starts with '{'
        mongo_query = None
        text_filter = filt
        if filt.lstrip().startswith("{"):
            try:
                mongo_query = json.loads(filt.strip())
                if not isinstance(mongo_query, dict):
                    raise ValueError("filter must be a JSON object")
                text_filter = ""   # server-side query — no further text match needed
            except (json.JSONDecodeError, ValueError) as exc:
                return [back, _result(
                    "Invalid filter JSON", str(exc)[:120],
                    icon="error", score=100,
                )]

        try:
            docs = self.manager.list_documents(uri, db, col, limit=limit,
                                               query=mongo_query, sort_dir=sort_dir,
                                               skip=skip)
        except Exception as exc:
            return [back, _result("Failed to load documents", str(exc)[:100], icon="error", score=0)]

        # Reaching a valid document view = "opened this namespace" (even if empty).
        self.manager.record_recent(name, db, col)

        if not docs:
            empty_msg = (f"No documents match {filt}" if mongo_query is not None
                         else f"'{col}' is empty")
            return [back, _result(empty_msg, "No documents to show", icon="error", score=0)]

        filt_l = text_filter.lower()
        results = [back]
        for doc in docs:
            id_str = self.manager.doc_id_str(doc)
            preview = self.manager.summarize_document(doc)
            if filt_l and filt_l not in id_str.lower() and filt_l not in preview.lower():
                continue
            # Pass only a small reference, NOT the full JSON — action parameters
            # are serialized onto the command line, which has a ~32KB limit.
            results.append(_result(
                id_str, preview,
                icon="collection",
                method="copy_document",   # Enter re-fetches this doc and copies its JSON
                params=[name, db, col, id_str],
                context=[name, db, col, id_str],
                score=100,
            ))

        if len(results) == 1:
            results.append(_result(f"No documents match '{filt}'", "", icon="error", score=0))
        elif len(docs) >= limit:
            results.append(_result(
                f"Showing {skip + 1}-{skip + len(docs)}",
                f"{name}  ›  {db}  ›  {col}  —  type {{…}} for a server-side filter",
                icon="collection", score=3,
            ))

        kw = self._action_keyword()
        base = filt.rstrip()  # plain filter text, no suffixes

        def _build_filt(new_skip: int) -> str:
            parts = base
            if new_skip:
                parts = f"{parts}|skip={new_skip}".lstrip("|")
            if sort_dir is not None:
                parts = f"{parts}|sort={sort_dir}".lstrip("|")
            return parts.strip()

        # Pagination rows
        if skip > 0:
            prev_skip = max(0, skip - limit)
            results.append(_result(
                f"<- Page back  (rows {prev_skip + 1}-{prev_skip + limit})",
                f"{name}  ›  {db}  ›  {col}",
                icon="back",
                method="Flow.Launcher.ChangeQuery",
                params=[f"{kw} :doc {name} {db} {col} {_build_filt(prev_skip)} ", True],
                score=2, no_hide=True,
            ))
        if len(docs) >= limit:
            next_skip = skip + limit
            results.append(_result(
                f"-> Next page  (rows {next_skip + 1}-{next_skip + limit})",
                f"{name}  ›  {db}  ›  {col}",
                icon="collection",
                method="Flow.Launcher.ChangeQuery",
                params=[f"{kw} :doc {name} {db} {col} {_build_filt(next_skip)} ", True],
                score=2, no_hide=True,
            ))

        # Sort toggle
        if sort_dir == -1:
            toggle_label = "Sort: newest first (active)"
            toggle_subtitle = "Click to restore natural order"
            new_filt = _build_filt(skip).replace(f"|sort={sort_dir}", "").strip()
        else:
            toggle_label = "Sort: natural order"
            toggle_subtitle = "Click to sort by _id descending (newest first)"
            new_filt = f"{_build_filt(skip)}|sort=-1".lstrip("|")
        results.append(_result(
            toggle_label, toggle_subtitle,
            icon="collection",
            method="Flow.Launcher.ChangeQuery",
            params=[f"{kw} :doc {name} {db} {col} {new_filt} ", True],
            score=1, no_hide=True,
        ))

        # Save-as-query shortcut -- only when there's a real filter in play
        if base.strip():
            results.append(_result(
                "Save as query...",
                f"Saves '{base.strip()}' on {name}/{db}/{col} -- type a name after saving",
                icon="add",
                method="Flow.Launcher.ChangeQuery",
                params=[f"{kw} q save  {name} {db} {col} {base.strip()} ", True],
                score=0, no_hide=True,
            ))

        return results

    # ------------------------------------------------------------------
    # Command handlers (called from query)
    # ------------------------------------------------------------------

    def _cmd_add(self, text: str) -> list:
        text = text.strip()
        parts = text.split(" ", 1)
        if len(parts) < 2 or not parts[1].strip():
            return [_result(
                f"{self._action_keyword()} add <name> <connection-uri>",
                f"Example:  {self._action_keyword()} add local mongodb://localhost:27017",
                icon="add", score=100,
            )]
        name, uri = parts[0], parts[1].strip()
        if not uri.startswith(("mongodb://", "mongodb+srv://")):
            return [_result(
                "Invalid URI — must start with mongodb:// or mongodb+srv://",
                uri[:80],
                icon="error", score=100,
            )]
        return [_result(
            f"Save connection '{name}'",
            uri[:80],
            icon="add",
            method="add_connection",
            params=[name, uri],
            score=100,
        )]

    def _cmd_remove(self, name: str) -> list:
        conns = self.manager.get_connections()
        if not name:
            return [_result(f"{self._action_keyword()} remove <name>", "Type the connection name to remove",
                            icon="remove", score=100)]
        matches = [n for n in conns if name.lower() in n.lower()]
        if not matches:
            return [_result(f"No connection matching '{name}'", "", icon="error", score=0)]
        return [
            _result(
                f"Remove '{m}'", "Press Enter to permanently delete",
                icon="remove",
                method="remove_connection",
                params=[m],
                score=100,
            )
            for m in sorted(matches)
        ]

    def _cmd_test(self, name: str) -> list:
        conns = self.manager.get_connections()
        if not name:
            return [_result(f"{self._action_keyword()} test <name>", "Test a saved connection", icon="test")]
        if name not in conns:
            matches = [n for n in conns if name.lower() in n.lower()]
            if not matches:
                return [_result(f"No connection matching '{name}'", "", icon="error")]
            # Partial match: test them all
            results = []
            for m in sorted(matches):
                ok, msg = self.manager.test_connection(conns[m])
                icon = "mongo" if ok else "error"
                status = "✓" if ok else "✗"
                results.append(_result(f"{status}  {m}", msg, icon=icon, score=100))
            return results
        ok, msg = self.manager.test_connection(conns[name])
        icon = "mongo" if ok else "error"
        status = "✓  Connected" if ok else "✗  Failed"
        return [_result(f"{status}  —  {name}", msg, icon=icon, score=100)]

    def _cmd_tag(self, text: str) -> list:
        parts = text.split(" ", 1)
        name = parts[0].strip() if parts else ""
        tag = parts[1].strip() if len(parts) > 1 else ""
        if not name:
            return [_result(
                f"{self._action_keyword()} tag <name> <emoji>",
                "Set a color/emoji tag for a connection; omit the emoji to clear it",
                icon="mongo", score=100,
            )]
        conns = self.manager.get_connections()
        # Resolve the name: exact, else a single partial match.
        if name not in conns:
            matches = [n for n in conns if name.lower() in n.lower()]
            if not matches:
                return [_result(f"No connection matching '{name}'", "", icon="error", score=0)]
            if len(matches) > 1:
                return [
                    _result(
                        f"Tag '{m}'  {tag}".rstrip(),
                        "Press Enter to apply" if tag else "Press Enter to clear its tag",
                        icon="mongo",
                        method="set_tag",
                        params=[m, tag],
                        score=100,
                    )
                    for m in sorted(matches)
                ]
            name = matches[0]
        if tag:
            return [_result(
                f"Tag '{name}'  {tag}", "Press Enter to apply this tag",
                icon="mongo", method="set_tag", params=[name, tag], score=100,
            )]

        # Name resolved, no emoji typed -- show preset palette + custom emoji hint
        kw = self._action_keyword()
        cur_tag = self.manager.get_tag(name)
        preset_emojis = {e for _, e in _TAG_PRESETS}
        results = []

        # If there's a non-preset active tag, show a clear row first
        if cur_tag and cur_tag not in preset_emojis:
            results.append(_result(
                f"Clear custom tag  '{cur_tag}'",
                f"Remove tag from '{name}'",
                icon="mongo", method="set_tag", params=[name, ""], score=105,
            ))

        for i, (label, emoji) in enumerate(_TAG_PRESETS):
            active = emoji == cur_tag
            results.append(_result(
                f"{emoji}  {label}" + ("  (active)" if active else ""),
                f"Remove tag from '{name}'" if active else f"Tag '{name}' as {label.lower()}",
                icon="mongo",
                method="set_tag",
                params=[name, "" if active else emoji],
                score=100 - i,
            ))

        results.append(_result(
            f"Custom:  {kw} tag {name} <emoji>",
            "Type any emoji or text after the connection name",
            icon="mongo",
            method="Flow.Launcher.ChangeQuery",
            params=[f"{kw} tag {name} ", True],
            score=90, no_hide=True,
        ))
        return results

    # ------------------------------------------------------------------
    # Action callbacks — invoked by Flow when user selects a result
    # ------------------------------------------------------------------

    def add_connection(self, name: str, uri: str):
        self.manager.add_connection(name, uri)

    def remove_connection(self, name: str):
        self.manager.remove_connection(name)

    def toggle_pin(self, name: str):
        """Flip a connection's pinned state; reorders on the next query."""
        self.manager.set_pinned(name, not self.manager.is_pinned(name))

    def set_tag(self, name: str, tag: str = ""):
        """Set or clear a connection's color/emoji tag; shows on the next query."""
        self.manager.set_tag(name, tag)

    def save_query(self, qname: str, conn: str, db: str, col: str, filter_str: str):
        self.manager.save_query(qname, conn, db, col, filter_str)

    def remove_query(self, qname: str):
        self.manager.remove_query(qname)

    def copy_to_clipboard(self, text: str):
        """Copy text to Windows clipboard via PowerShell (stdin-safe, no injection risk)."""
        try:
            proc = subprocess.Popen(
                ["powershell", "-NonInteractive", "-NoProfile", "-Command",
                 "$t = [Console]::In.ReadToEnd(); Set-Clipboard -Value $t"],
                stdin=subprocess.PIPE,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                # Suppress the flashing console window when launched from pythonw.exe
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
            proc.communicate(input=text.encode("utf-8"))
        except Exception as exc:
            sys.stderr.write(f"[FlowMongo] clipboard error: {exc}\n")

    def _find_doc(self, name: str, db: str, col: str, id_str: str):
        """Re-fetch a document by its _id string. Returns the doc or None.

        The full document can't be passed through action parameters (command line
        has a ~32KB limit), so we pass the small _id string and look it up here.
        """
        uri = self.manager.get_connections().get(name)
        if not uri:
            sys.stderr.write(f"[FlowMongo] unknown connection '{name}'\n")
            return None
        limit = self._doc_limit()
        try:
            docs = self.manager.list_documents(uri, db, col, limit=limit)
        except Exception as exc:
            sys.stderr.write(f"[FlowMongo] document fetch failed: {exc}\n")
            return None
        for doc in docs:
            if self.manager.doc_id_str(doc) == id_str:
                return doc
        sys.stderr.write(f"[FlowMongo] _id '{id_str}' not found in first {limit}\n")
        return None

    def copy_document(self, name: str, db: str, col: str, id_str: str):
        """Copy the full document JSON to the clipboard."""
        doc = self._find_doc(name, db, col, id_str)
        if doc is not None:
            self.copy_to_clipboard(self.manager.doc_to_json(doc))

    def copy_mongosh(self, name: str, db: str, col: str, id_str: str):
        """Copy a mongosh findOne snippet for this document to the clipboard."""
        doc = self._find_doc(name, db, col, id_str)
        if doc is not None:
            self.copy_to_clipboard(self.manager.mongosh_find_snippet(db, col, doc))

    def open_compass(self, uri: str):
        """Launch MongoDB Compass with the given URI."""
        username = os.environ.get("USERNAME", "")
        candidates = [
            r"C:\Program Files\MongoDB Compass\MongoDBCompass.exe",
            rf"C:\Users\{username}\AppData\Local\MongoDBCompass\MongoDBCompass.exe",
        ]
        for path in candidates:
            if os.path.exists(path):
                subprocess.Popen([path, uri])
                return
        # Fall back to the mongodb:// URI scheme (registered by Compass installer)
        os.startfile(uri)

    def open_compass_at(self, uri: str, db: str):
        """Launch Compass connected with `db` pre-selected as the default database."""
        self.open_compass(self.manager.uri_with_db(uri, db))

    def test_connection_notify(self, name: str, uri: str):
        """Test a connection from context menu — result goes to stderr (Flow log)."""
        ok, msg = self.manager.test_connection(uri)
        status = "SUCCESS" if ok else "FAILED"
        sys.stderr.write(f"[FlowMongo] test '{name}': {status} — {msg}\n")


if __name__ == "__main__":
    MongoPlugin()
