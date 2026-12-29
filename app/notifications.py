"""
SSE broadcast bus + in-memory online-user tracking.

Online presence
───────────────
When a browser opens /api/logs/stream it passes ?user_id=&user_name=&user_email=&workspace=
as query params. We track a connection-count per user_id so that multiple tabs
from the same user don't drop the user from the online list when one tab closes.

Log broadcasting
────────────────
Each connected SSE client registers an asyncio.Queue here.
When log_activity() commits a new SystemLog (from a sync route handler running
in uvicorn's thread-pool) it calls broadcast(), which uses call_soon_threadsafe()
to safely hand the payload into the asyncio event loop.

Workspace filtering
───────────────────
Each client queue is tagged with the workspace the browser is connected to
(e.g. "Marketing" or "Store").  broadcast() only pushes to clients whose
workspace matches the log entry's workspace, so Marketing users never see
Store notifications and vice versa.
"""
import asyncio
import json
from datetime import datetime, timezone
from typing import Optional

_loop: Optional[asyncio.AbstractEventLoop] = None

# Maps each queue to the workspace it belongs to
_clients: dict[asyncio.Queue, str] = {}
_client_user_ids: dict[asyncio.Queue, int | None] = {}
_client_hr_all: dict[asyncio.Queue, bool] = {}

# user_id -> {user_id, user_name, user_email, workspace, connected_at}
_online_users: dict[int, dict] = {}
# user_id -> number of open SSE connections (multiple tabs)
_user_conn_count: dict[int, int] = {}
# user_id -> {normalized_workspace: open_conn_count}
_user_workspaces: dict[int, dict[str, int]] = {}


def init_loop(loop: asyncio.AbstractEventLoop) -> None:
    global _loop
    _loop = loop


def _normalize_workspace(ws: str) -> str:
    """Normalize workspace label so frontend and backend names always match.

    Frontend sends: "Marketing" | "Store Purchase" | "Accounts" | "HR" | "HR - Head Office" | "HR - Site"
    Backend sends:  "Marketing" | "Store" | "Accounts" | "HR" | "HR - Head Office" | "HR - Site"
    """
    if not ws:
        return "Marketing"
    ws = ws.strip()
    ws_low = ws.lower()
    if ws_low.startswith("store"):
        return "Store"
    if ws_low == "marketing":
        return "Marketing"
    if ws_low.startswith("account"):
        return "Accounts"
    if ws_low.startswith("production"):
        return "Production"
    if ws_low in ("site operation", "site_operation", "site-operation"):
        return "Site Operation"
    if ws_low in ("hr - site", "hr_site", "site department", "hr (site)"):
        return "HR - Site"
    if ws_low in ("hr - head office", "hr_head_office", "head office", "head office department", "hr (head office)"):
        return "HR - Head Office"
    if ws_low in ("hr", "hr - all", "hr_all"):
        return "HR"
    return ws  # Other workspaces (e.g. "Software Selection") pass through


def _is_hr_workspace(ws: str) -> bool:
    return ws in ("HR", "HR - Head Office", "HR - Site")


def add_client(q: asyncio.Queue, user_id: Optional[int] = None,
               user_name: str = "", user_email: str = "",
               workspace: str = "", hr_all: bool = False,
               hr_label: Optional[str] = None) -> None:
    norm_ws = _normalize_workspace(workspace)
    _clients[q] = norm_ws
    _client_user_ids[q] = user_id
    _client_hr_all[q] = bool(hr_all)
    if user_id:
        _user_conn_count[user_id] = _user_conn_count.get(user_id, 0) + 1
        ws_counts = _user_workspaces.setdefault(user_id, {})
        ws_counts[norm_ws] = ws_counts.get(norm_ws, 0) + 1
        prev_connected = _online_users.get(user_id, {}).get("connected_at")
        prev_hr_label = _online_users.get(user_id, {}).get("hr_label")
        _online_users[user_id] = {
            "user_id": user_id,
            "user_name": user_name,
            "user_email": user_email,
            "workspace": norm_ws,
            "workspaces": list(ws_counts.keys()),
            "hr_label": hr_label if hr_label is not None else prev_hr_label,
            "connected_at": prev_connected or datetime.now(timezone.utc).isoformat(),
            "is_active": True,
        }


def remove_client(q: asyncio.Queue, user_id: Optional[int] = None) -> None:
    norm_ws = _clients.pop(q, None)
    _client_user_ids.pop(q, None)
    _client_hr_all.pop(q, None)
    if user_id:
        if norm_ws and user_id in _user_workspaces:
            ws_counts = _user_workspaces[user_id]
            new_cnt = max(0, ws_counts.get(norm_ws, 0) - 1)
            if new_cnt == 0:
                ws_counts.pop(norm_ws, None)
            else:
                ws_counts[norm_ws] = new_cnt
            if user_id in _online_users:
                _online_users[user_id]["workspaces"] = list(ws_counts.keys())
                if ws_counts and _online_users[user_id].get("workspace") not in ws_counts:
                    _online_users[user_id]["workspace"] = next(iter(ws_counts.keys()))

        _user_conn_count[user_id] = max(0, _user_conn_count.get(user_id, 0) - 1)
        if _user_conn_count[user_id] == 0:
            _online_users.pop(user_id, None)
            _user_conn_count.pop(user_id, None)
            _user_workspaces.pop(user_id, None)


def remove_user(user_id: int) -> None:
    """Explicitly remove a user from the in-memory online users list (used on logout/force-logout)."""
    _online_users.pop(user_id, None)
    _user_conn_count.pop(user_id, None)
    _user_workspaces.pop(user_id, None)


def get_online_users() -> list:
    return list(_online_users.values())


def notify_user(user_id: int, title: str, message: str, *, order_id: int | None = None) -> None:
    """Send a private real-time popup over the user's authenticated SSE session(s)."""
    if not _loop:
        return
    payload = json.dumps({"type": "PO_NOTIFICATION", "title": title, "message": message, "order_id": order_id})
    for q, connected_user_id in list(_client_user_ids.items()):
        if connected_user_id == user_id:
            try:
                _loop.call_soon_threadsafe(q.put_nowait, payload)
            except Exception:
                pass


def notify_gate_pass_user(user_id: int, title: str, message: str, *, gate_pass_id: int | None = None) -> None:
    """Send a private real-time Gate Pass approval notification over the user's SSE session(s)."""
    if not _loop:
        return
    payload = json.dumps({"type": "GP_NOTIFICATION", "title": title, "message": message, "gate_pass_id": gate_pass_id})
    for q, connected_user_id in list(_client_user_ids.items()):
        if connected_user_id == user_id:
            try:
                _loop.call_soon_threadsafe(q.put_nowait, payload)
            except Exception:
                pass


def broadcast(log_entry) -> None:
    """Push a serialised log entry only to SSE clients in the same workspace."""
    if not _loop or not _clients:
        return

    dt = log_entry.created_at
    if dt is not None and dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)

    # Workspace the log came from (defaults to "Marketing" for legacy entries)
    log_workspace = _normalize_workspace(getattr(log_entry, "workspace", None) or "Marketing")

    payload = json.dumps({
        "id":             log_entry.id,
        "action":         log_entry.action,
        "entity_type":    log_entry.entity_type,
        "entity_id":      log_entry.entity_id,
        "entity_name":    getattr(log_entry, "entity_name", None),
        "details":        log_entry.details,
        "changed_fields": getattr(log_entry, "changed_fields", None),
        "status":         getattr(log_entry, "status", "Success"),
        "user":           log_entry.user,
        "workspace":      log_workspace,
        "created_at":     dt.isoformat() if dt else None,
    })

    for q, client_workspace in list(_clients.items()):
        # Match exact workspace, or HR scope rules
        matches = (
            client_workspace == log_workspace
            or ((client_workspace == "HR" or _client_hr_all.get(q)) and _is_hr_workspace(log_workspace))
            or (client_workspace in ("HR - Head Office", "HR - Site") and log_workspace == "HR")
        )
        if matches:
            try:
                _loop.call_soon_threadsafe(q.put_nowait, payload)
            except Exception:
                pass
