import asyncio
from typing import List, Optional

from fastapi import APIRouter, Depends, Request
from fastapi.responses import StreamingResponse
from sqlalchemy.orm import Session

from app.database import get_db
from app.models.models import SystemLog, User
from app.schemas.log import SystemLogOut
from app import notifications
from app.utils.auth import get_current_user, get_current_user_from_token, is_super_admin_user, user_hr_department_access, format_hr_access_label

router = APIRouter(prefix="/api/logs", tags=["Logs"])


@router.get("", response_model=List[SystemLogOut])
def list_logs(limit: int = 100, workspace: Optional[str] = None, user_name: Optional[str] = None, db: Session = Depends(get_db)):
    from app.notifications import _normalize_workspace
    q = db.query(SystemLog)
    try:
        if workspace:
            ws = _normalize_workspace(workspace)
            # Also match legacy rows that have NULL or empty workspace (treat them as Marketing)
            if ws == "Marketing":
                q = q.filter((SystemLog.workspace == ws) | (SystemLog.workspace == None) | (SystemLog.workspace == ""))
            elif ws == "HR":
                q = q.filter(SystemLog.workspace.in_(["HR", "HR - Head Office", "HR - Site"]))
            elif ws in ("HR - Head Office", "HR - Site"):
                q = q.filter(SystemLog.workspace.in_([ws, "HR"]))
            else:
                q = q.filter(SystemLog.workspace == ws)
        if user_name:
            q = q.filter(SystemLog.user == user_name)
        return q.order_by(SystemLog.created_at.desc()).limit(limit).all()
    except Exception as e:
        print(f"Error fetching logs: {e}")
        return []


@router.get("/online-users")
def get_online_users(current_user: User = Depends(get_current_user)):
    """Return users who currently have an active SSE connection."""
    return notifications.get_online_users()


@router.get("/stream")
async def stream_logs(
    request: Request,
    user_id: Optional[int] = None,
    user_name: Optional[str] = None,
    user_email: Optional[str] = None,
    workspace: Optional[str] = None,
    hr_all: bool = False,
    db: Session = Depends(get_db),
    authenticated_user: User = Depends(get_current_user_from_token),
):
    """SSE endpoint — pushes new SystemLog entries to the browser in real time.

    Accepts optional user_id / user_name / user_email / workspace query params so the server
    can track which users currently have the app open and where they are logged in.
    """
    queue: asyncio.Queue = asyncio.Queue()
    # EventSource cannot set an Authorization header; trust the validated token,
    # never the caller-supplied user_id used by older presence clients.
    user_id = authenticated_user.id
    user_name = authenticated_user.name
    user_email = authenticated_user.email
    can_all_hr = is_super_admin_user(authenticated_user) or user_hr_department_access(authenticated_user) == "both"
    norm_ws = notifications._normalize_workspace(workspace or "")
    hr_label = format_hr_access_label(authenticated_user, db) if notifications._is_hr_workspace(norm_ws) else None
    notifications.add_client(
        queue,
        user_id,
        user_name or "",
        user_email or "",
        workspace or "",
        hr_all=bool(hr_all and can_all_hr),
        hr_label=hr_label,
    )

    async def event_gen():
        try:
            while True:
                if await request.is_disconnected():
                    break
                try:
                    payload = await asyncio.wait_for(queue.get(), timeout=25.0)
                    yield f"data: {payload}\n\n"
                except asyncio.TimeoutError:
                    yield ": heartbeat\n\n"
        finally:
            notifications.remove_client(queue, user_id)

    return StreamingResponse(
        event_gen(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "X-Accel-Buffering": "no",
            "Connection": "keep-alive",
        },
    )
