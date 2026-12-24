from fastapi import APIRouter, Depends, HTTPException, status, Header
from sqlalchemy.orm import Session
from jose import jwt
from datetime import datetime, timedelta
from typing import List, Optional
from app.database import get_db
from app.models.models import User, UserSession, ApplicationAccess, Application
from app.schemas.user import UserCreate, UserUpdate, UserOut, UserLogin, Token, UserSessionOut, PasswordResetRequest, PasswordResetConfirm, PasswordChange
from app.config import settings
from app.utils.helpers import log_activity
from app.utils.auth import get_user_id_from_token, require_admin, require_super_admin, get_current_user
from app.routers.application_access import serialize_user

import uuid
import asyncio
import secrets
import smtplib
from email.message import EmailMessage
from fastapi import WebSocket, WebSocketDisconnect
from app.services.session_manager import manager


router = APIRouter(prefix="/api/users", tags=["Users"])

# One-time codes stay only in server memory and expire quickly. They are not
# passwords and are removed immediately after successful use.
password_reset_codes: dict[str, dict] = {}

import bcrypt

def hash_password(password: str) -> str:
    salt = bcrypt.gensalt()
    hashed = bcrypt.hashpw(password.encode("utf-8"), salt)
    return hashed.decode("utf-8")


def verify_password(plain: str, hashed: str) -> bool:
    return bcrypt.checkpw(plain.encode("utf-8"), hashed.encode("utf-8"))


def create_access_token(user_id: int) -> str:
    expire = datetime.utcnow() + timedelta(minutes=settings.ACCESS_TOKEN_EXPIRE_MINUTES)
    return jwt.encode(
        {"sub": str(user_id), "exp": expire},
        settings.SECRET_KEY,
        algorithm="HS256",
    )


@router.post("/register", response_model=UserOut, status_code=status.HTTP_201_CREATED)
def register(payload: UserCreate, db: Session = Depends(get_db)):
    if db.query(User).filter(User.email == payload.email).first():
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Email already registered.",
        )
    user = User(
        name=payload.name,
        email=payload.email,
        hashed_password=hash_password(payload.password),
        is_active=False,  # Pending admin approval
    )
    db.add(user)
    db.commit()
    db.refresh(user)

    log_activity(
        db, "User Registered", "User",
        f"New user {user.name} registered and is awaiting admin approval.",
        user.name, user.id,
        entity_name=user.name,
    )
    return user


@router.get("/pending", response_model=List[UserOut])
def list_pending_users(
    db: Session = Depends(get_db),
    _: User = Depends(require_super_admin),
):
    """Super Admin only: users who registered but have not yet been approved."""
    return (
        db.query(User)
        .filter(User.is_active == False)
        .order_by(User.created_at.desc())
        .all()
    )


from pydantic import BaseModel as _BaseModel
class WorkspaceApproval(_BaseModel):
    workspace: str  # "marketing" | "store" | "both"

@router.post("/{user_id}/approve", response_model=UserOut)
def approve_user(
    user_id: int,
    payload: WorkspaceApproval,
    db: Session = Depends(get_db),
    admin: User = Depends(require_super_admin),
):
    """Super Admin only: approve a pending registration with workspace access."""
    user = db.get(User, user_id)
    if not user:
        raise HTTPException(status_code=404, detail="User not found.")
    user.is_active = True

    # Grant access based on workspace selection
    ws_raw = (payload.workspace or "all").strip().lower()
    ws_parts = set(p.strip() for p in ws_raw.replace("+", ",").split(","))
    grant_marketing = "all" in ws_parts or "both" in ws_parts or "marketing" in ws_parts
    grant_store = "all" in ws_parts or "both" in ws_parts or "store" in ws_parts
    grant_accounts = "all" in ws_parts or "accounts" in ws_parts
    grant_hr = "all" in ws_parts or "hr" in ws_parts
    grant_production = "all" in ws_parts or "production" in ws_parts
    grant_site_operation = "all" in ws_parts or "site_operation" in ws_parts

    apps = {app.code: app for app in db.query(Application).all()}
    for code, should_grant in [("marketing", grant_marketing), ("store_purchase", grant_store), ("accounts", grant_accounts), ("hr", grant_hr), ("production", grant_production), ("site_operation", grant_site_operation)]:
        if code not in apps:
            continue
        row = db.query(ApplicationAccess).filter_by(user_id=user.id, application_id=apps[code].id).first()
        if should_grant:
            if not row:
                db.add(ApplicationAccess(user_id=user.id, application_id=apps[code].id, role="user"))
            elif row.role == "none":
                row.role = "user"
        else:
            # Set role to "none" rather than deleting — access_map returns "none"
            # which correctly restricts access in both frontend route guards and API.
            if row:
                row.role = "none"
            else:
                db.add(ApplicationAccess(user_id=user.id, application_id=apps[code].id, role="none"))

    db.commit()
    db.refresh(user)

    log_activity(
        db, "User Approved", "User",
        f"User {user.name} approved by {admin.name} with workspace: {payload.workspace}.",
        admin.name, user.id,
        entity_name=user.name,
    )
    return user


@router.put("/{user_id}/workspace", response_model=UserOut)
def update_user_workspace(
    user_id: int,
    payload: WorkspaceApproval,
    db: Session = Depends(get_db),
    admin: User = Depends(require_super_admin),
):
    """Super Admin only: change an approved user's workspace access."""
    user = db.get(User, user_id)
    if not user:
        raise HTTPException(status_code=404, detail="User not found.")
    if not user.is_active:
        raise HTTPException(status_code=400, detail="User has not been approved yet.")

    ws_raw = (payload.workspace or "all").strip().lower()
    ws_parts = set(p.strip() for p in ws_raw.replace("+", ",").split(","))
    grant_marketing = "all" in ws_parts or "both" in ws_parts or "marketing" in ws_parts
    grant_store = "all" in ws_parts or "both" in ws_parts or "store" in ws_parts
    grant_accounts = "all" in ws_parts or "accounts" in ws_parts
    grant_hr = "all" in ws_parts or "hr" in ws_parts
    grant_production = "all" in ws_parts or "production" in ws_parts
    grant_site_operation = "all" in ws_parts or "site_operation" in ws_parts

    apps = {app.code: app for app in db.query(Application).all()}
    for code, should_grant in [("marketing", grant_marketing), ("store_purchase", grant_store), ("accounts", grant_accounts), ("hr", grant_hr), ("production", grant_production), ("site_operation", grant_site_operation)]:
        if code not in apps:
            continue
        row = db.query(ApplicationAccess).filter_by(user_id=user.id, application_id=apps[code].id).first()
        if should_grant:
            if not row:
                db.add(ApplicationAccess(user_id=user.id, application_id=apps[code].id, role="user"))
            elif row.role == "none":
                row.role = "user"
        else:
            # Set role to "none" rather than deleting — access_map returns "none"
            # which correctly restricts access in both frontend route guards and API.
            if row:
                row.role = "none"
            else:
                db.add(ApplicationAccess(user_id=user.id, application_id=apps[code].id, role="none"))

    db.commit()
    db.refresh(user)

    log_activity(
        db, "Workspace Access Changed", "User",
        f"User {user.name} workspace changed to {payload.workspace} by {admin.name}.",
        admin.name, user.id,
        entity_name=user.name,
    )
    return user


@router.post("/{user_id}/reject")
def reject_user(
    user_id: int,
    db: Session = Depends(get_db),
    admin: User = Depends(require_super_admin),
):
    """Super Admin only: reject a pending registration, removing it entirely."""
    user = db.get(User, user_id)
    if not user:
        raise HTTPException(status_code=404, detail="User not found.")
    if user.is_active:
        raise HTTPException(status_code=400, detail="User is already approved.")

    name = user.name
    db.delete(user)
    db.commit()

    log_activity(
        db, "User Rejected", "User",
        f"Registration request from {name} was rejected by {admin.name}.",
        admin.name, entity_name=name,
    )
    return {"message": "Registration request rejected."}


@router.post("/login", response_model=Token)
async def login(payload: UserLogin, db: Session = Depends(get_db)):
    user = db.query(User).filter(User.email == payload.email).first()
    if not user or not verify_password(payload.password, user.hashed_password):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid email or password.",
        )
    if not user.is_active:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Admin has not approved your request yet.",
        )

    # Only bootstrap initial super admin if no super admin exists in system
    has_any_super = db.query(User).filter(User.is_super_admin.is_(True)).first() is not None
    if not has_any_super:
        from app.config import settings
        super_admins = [e.strip().lower() for e in settings.SUPER_ADMIN_EMAIL.split(",") if e.strip()]
        if user.email.lower() in super_admins:
            user.is_super_admin = True
            db.commit()
        
    # Check if user is active on another session
    if manager.is_user_active(user.id):
        request_id = str(uuid.uuid4())
        event = asyncio.Event()
        manager.pending_login_events[request_id] = event
        manager.pending_login_users[request_id] = user.id

        # Notify the active session
        await manager.notify_user(user.id, {
            "type": "LOGIN_ATTEMPT",
            "request_id": request_id,
            "message": "Someone is trying to log in to your account. Is this you?"
        })

        # Explicit confirmation is mandatory. A timeout or a rejected prompt
        # must never silently grant access to a second browser/device.
        try:
            await asyncio.wait_for(event.wait(), timeout=15.0)
            approved = manager.pending_login_results.get(request_id, False)
        except asyncio.TimeoutError:
            approved = False
        finally:
            manager.pending_login_events.pop(request_id, None)
            manager.pending_login_results.pop(request_id, None)
            manager.pending_login_users.pop(request_id, None)

        if not approved:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Login requires approval from the active session. Please click YES, IT'S ME there and try again.",
            )

    token = create_access_token(user.id)

    # Create session record
    session = UserSession(
        user_id=user.id,
        user_name=user.name,
        user_email=user.email,
        is_active=True,
    )
    db.add(session)
    db.commit()

    # Determine workspace for login log
    from app.routers.application_access import access_map
    from app.notifications import _normalize_workspace

    access = access_map(user)
    has_marketing = access.get("marketing") not in (None, "none")
    has_store = access.get("store_purchase") not in (None, "none")
    has_accounts = access.get("accounts") not in (None, "none")
    has_hr = access.get("hr") not in (None, "none")
    has_site_operation = access.get("site_operation") not in (None, "none")

    ws = payload.workspace
    if not ws:
        single_ws = [name for name, has in [("Store", has_store), ("Marketing", has_marketing), ("Accounts", has_accounts), ("HR", has_hr), ("Site Operation", has_site_operation)] if has]
        if len(single_ws) == 1:
            ws = single_ws[0]
        else:
            ws = "Software Selection"
    else:
        ws = _normalize_workspace(ws)

    user_workspaces = []
    if has_marketing or user.is_super_admin: user_workspaces.append("Marketing")
    if has_store or user.is_super_admin: user_workspaces.append("Store")
    if has_accounts or user.is_super_admin: user_workspaces.append("Accounts")
    if has_hr or user.is_super_admin: user_workspaces.append("HR")
    if has_site_operation or user.is_super_admin: user_workspaces.append("Site Operation")

    target_workspaces = [ws] if ws in ("Store", "Marketing", "Accounts", "HR", "Site Operation") else (user_workspaces or ["Marketing"])
    for target_ws in target_workspaces:
        log_activity(
            db, "User Logged In", "User",
            f"User {user.name} logged in.",
            user.name, user.id,
            entity_name=user.name,
            workspace=target_ws,
        )
    return Token(access_token=token, user=serialize_user(user))

from pydantic import BaseModel
class LoginApproval(BaseModel):
    request_id: str
    action: str # "approve" or "reject"

@router.post("/approve-login")
async def approve_login(payload: LoginApproval, authorization: str = Header(default=None)):
    if not authorization:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Missing token.")
    user_id = get_user_id_from_token(authorization)
    if not user_id:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid token.")
    request_id = payload.request_id
    if request_id in manager.pending_login_events:
        if manager.pending_login_users.get(request_id) != user_id:
            raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="This login request belongs to another account.")
        manager.pending_login_results[request_id] = (payload.action == "approve")
        manager.pending_login_events[request_id].set()
        return {"message": "Action processed."}
    return {"message": "Invalid or expired request."}

@router.websocket("/ws/auth")
async def websocket_endpoint(websocket: WebSocket):
    await websocket.accept()
    # Get token from query param (WebSocket doesn't support auth headers easily from browser API)
    token = websocket.query_params.get("token")
    if not token:
        await websocket.close(code=status.WS_1008_POLICY_VIOLATION)
        return
        
    try:
        payload = jwt.decode(token, settings.SECRET_KEY, algorithms=["HS256"])
        user_id_str = payload.get("sub")
        if not user_id_str:
            await websocket.close(code=status.WS_1008_POLICY_VIOLATION)
            return
        user_id = int(user_id_str)
    except Exception:
        await websocket.close(code=status.WS_1008_POLICY_VIOLATION)
        return
        
    if user_id not in manager.active_connections:
        manager.active_connections[user_id] = []
    manager.active_connections[user_id].append(websocket)
    
    try:
        while True:
            # Keep connection alive, wait for client messages if any
            data = await websocket.receive_text()
    except WebSocketDisconnect:
        manager.disconnect(websocket, user_id)
    except Exception as e:
        print("WebSocket Error:", e)
        manager.disconnect(websocket, user_id)



@router.post("/logout")
def logout(
    workspace: Optional[str] = None,
    authorization: str = Header(default=None),
    db: Session = Depends(get_db),
):
    if not authorization:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Missing token.")

    user_id = get_user_id_from_token(authorization)
    if not user_id:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid token.")

    user = db.get(User, user_id)
    if not user:
        raise HTTPException(status_code=404, detail="User not found.")

    # Mark the most recent active session as logged out
    session = (
        db.query(UserSession)
        .filter(UserSession.user_id == user_id, UserSession.is_active == True)
        .order_by(UserSession.login_at.desc())
        .first()
    )
    if session:
        session.is_active = False
        session.logout_at = datetime.utcnow()
        db.commit()

    from app import notifications
    from app.routers.application_access import access_map

    ws = workspace
    if not ws:
        ws = notifications._online_users.get(user_id, {}).get("workspace")
    if not ws:
        access = access_map(user)
        has_marketing = access.get("marketing") not in (None, "none")
        has_store = access.get("store_purchase") not in (None, "none")
        has_accounts = access.get("accounts") not in (None, "none")
        has_hr = access.get("hr") not in (None, "none")
        single_ws = [name for name, has in [("Store", has_store), ("Marketing", has_marketing), ("Accounts", has_accounts), ("HR", has_hr)] if has]
        if len(single_ws) == 1:
            ws = single_ws[0]
        else:
            ws = "Software Selection"
    ws = notifications._normalize_workspace(ws or "Marketing")

    notifications.remove_user(user_id)

    user_workspaces = []
    if user.is_super_admin:
        user_workspaces = ["Marketing", "Store", "Accounts", "HR"]
    else:
        access = access_map(user)
        if access.get("marketing") not in (None, "none"): user_workspaces.append("Marketing")
        if access.get("store_purchase") not in (None, "none"): user_workspaces.append("Store")
        if access.get("accounts") not in (None, "none"): user_workspaces.append("Accounts")
        if access.get("hr") not in (None, "none"): user_workspaces.append("HR")

    target_workspaces = [ws] if ws in ("Store", "Marketing", "Accounts", "HR") else (user_workspaces or ["Marketing"])
    for target_ws in target_workspaces:
        log_activity(
            db, "User Logged Out", "User",
            f"User {user.name} logged out.",
            user.name, user.id,
            entity_name=user.name,
            workspace=target_ws,
        )
    return {"message": "Logged out successfully."}


@router.post("/{user_id}/force-logout")
async def force_logout_user(
    user_id: int,
    workspace: Optional[str] = None,
    db: Session = Depends(get_db),
    admin: User = Depends(require_super_admin),
):
    """Super Admin only: forcefully log out any user session."""
    user = db.get(User, user_id)
    if not user:
        raise HTTPException(status_code=404, detail="User not found.")

    # Mark all active sessions as logged out
    sessions = (
        db.query(UserSession)
        .filter(UserSession.user_id == user_id, UserSession.is_active == True)
        .all()
    )
    for session in sessions:
        session.is_active = False
        session.logout_at = datetime.utcnow()
    db.commit()

    from app import notifications
    from app.routers.application_access import access_map

    ws = workspace
    if not ws:
        ws = notifications._online_users.get(user_id, {}).get("workspace")
    if not ws:
        access = access_map(user)
        has_marketing = access.get("marketing") not in (None, "none")
        has_store = access.get("store_purchase") not in (None, "none")
        has_accounts = access.get("accounts") not in (None, "none")
        single_ws = [name for name, has in [("Store", has_store), ("Marketing", has_marketing), ("Accounts", has_accounts)] if has]
        if len(single_ws) == 1:
            ws = single_ws[0]
        else:
            ws = "Software Selection"
    ws = notifications._normalize_workspace(ws or "Marketing")

    notifications.remove_user(user_id)

    # Terminate active websocket connections for this user
    await manager.force_disconnect_user(
        user_id,
        {"type": "FORCE_LOGOUT", "message": "Your session has been terminated by the administrator."}
    )

    log_activity(
        db, "Force Logout", "User",
        f"User {user.name} was forcefully logged out by {admin.name}.",
        admin.name, user.id,
        entity_name=user.name,
        workspace=ws,
    )
    return {"message": f"User {user.name} has been logged out."}


@router.post("/heartbeat", response_model=UserSessionOut)
def heartbeat(authorization: str = Header(default=None), db: Session = Depends(get_db)):
    """Called by the frontend on app load.

    Ensures that a user who has a valid JWT token (but no session record,
    e.g. they logged in before session tracking was added) is registered
    as online immediately — without needing to log out and back in.
    """
    if not authorization:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Missing token.")

    user_id = get_user_id_from_token(authorization)
    if not user_id:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid or expired token.")

    user = db.get(User, user_id)
    if not user:
        raise HTTPException(status_code=404, detail="User not found.")

    # Check if there is already an active session for this user
    existing = (
        db.query(UserSession)
        .filter(UserSession.user_id == user_id, UserSession.is_active == True)
        .order_by(UserSession.login_at.desc())
        .first()
    )
    if existing:
        return existing

    # No active session — create one now (covers users who logged in before
    # session tracking was deployed)
    session = UserSession(
        user_id=user.id,
        user_name=user.name,
        user_email=user.email,
        is_active=True,
    )
    db.add(session)
    db.commit()
    db.refresh(session)
    return session


@router.get("/active-sessions", response_model=List[UserSessionOut])
def active_sessions(db: Session = Depends(get_db), _: User = Depends(require_super_admin)):
    return (
        db.query(UserSession)
        .filter(UserSession.is_active == True)
        .order_by(UserSession.login_at.desc())
        .all()
    )


@router.get("/recent-logins", response_model=List[UserSessionOut])
def recent_logins(
    workspace: Optional[str] = None,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Returns the most recent login per user (up to 20 users), newest first.

    When `workspace` is supplied the list is filtered to users who have access to
    that workspace. Users who have access to multiple workspaces appear in each
    workspace's History list.
    """
    from app import notifications as notif
    from app.notifications import _normalize_workspace, _is_hr_workspace
    from app.utils.auth import is_super_admin_user, user_hr_department_access, user_hr_category_access, format_hr_access_label
    from app.models.models import HREmployeeCategory
    from app.routers.application_access import access_map

    is_admin = is_super_admin_user(current_user) or getattr(current_user, "is_admin", False) or any(r == "admin" for r in access_map(current_user).values())
    if not is_admin:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Admin access required.")

    # Normalise the requested workspace filter
    filter_ws = _normalize_workspace(workspace) if workspace else None

    # Which users are currently live in this workspace via SSE?
    live_user_ws: dict[int, str] = {}
    for u_online in notif.get_online_users():
        ws_list = [_normalize_workspace(w) for w in (u_online.get("workspaces") or [u_online.get("workspace")])]
        if not filter_ws:
            live_user_ws[u_online["user_id"]] = ws_list[0] if ws_list else "Marketing"
        elif filter_ws == "HR":
            hr_matches = [w for w in ws_list if _is_hr_workspace(w)]
            if hr_matches:
                live_user_ws[u_online["user_id"]] = hr_matches[-1]
        elif filter_ws in ws_list:
            live_user_ws[u_online["user_id"]] = filter_ws

    # Fetch all users and HR categories to inspect permissions & labels
    all_users = {u.id: u for u in db.query(User).all()}
    hr_cat_map = {c.code: c.name for c in db.query(HREmployeeCategory).all() if c.code and c.name}

    all_sessions = (
        db.query(UserSession)
        .order_by(UserSession.login_at.desc())
        .limit(200)
        .all()
    )

    # Keep only the most recent session per user, filtered by workspace
    seen_users: set[int] = set()
    deduped = []
    for s in all_sessions:
        if s.user_id in seen_users:
            continue

        u = all_users.get(s.user_id)
        if not u:
            continue

        # Check user's application permissions
        acc = access_map(u)
        has_marketing = bool(u.is_super_admin or acc.get("marketing") not in (None, "none"))
        has_store = bool(u.is_super_admin or acc.get("store_purchase") not in (None, "none"))
        has_accounts = bool(u.is_super_admin or acc.get("accounts") not in (None, "none"))
        has_hr = bool(u.is_super_admin or acc.get("hr") not in (None, "none"))
        has_production = bool(u.is_super_admin or acc.get("production") not in (None, "none"))
        has_site_operation = bool(u.is_super_admin or acc.get("site_operation") not in (None, "none"))
        hr_dept_access = "both" if u.is_super_admin else user_hr_department_access(u)
        hr_cats = ["all"] if u.is_super_admin else user_hr_category_access(u)

        # Filter by requested workspace:
        if filter_ws == "Store":
            if not has_store:
                continue
        elif filter_ws == "Marketing":
            if not has_marketing:
                continue
        elif filter_ws == "Accounts":
            if not has_accounts:
                continue
        elif filter_ws == "Production":
            if not has_production:
                continue
        elif filter_ws == "Site Operation":
            if not has_site_operation:
                continue
        elif filter_ws == "HR - Site":
            if not (has_hr and ("all" in hr_cats or "site" in hr_cats or hr_dept_access in ("site", "both"))):
                continue
        elif filter_ws == "HR - Head Office":
            if not (has_hr and ("all" in hr_cats or "head_office" in hr_cats or hr_dept_access in ("head_office", "both"))):
                continue
        elif filter_ws == "HR":
            if not has_hr:
                continue
        elif filter_ws:
            continue

        seen_users.add(s.user_id)

        # Use live SSE status in this workspace as the definitive online indicator
        s.is_active = s.user_id in live_user_ws
        if filter_ws and _is_hr_workspace(filter_ws):
            setattr(s, "workspace", format_hr_access_label(u, db, hr_cat_map))
        else:
            setattr(s, "workspace", live_user_ws.get(s.user_id) or filter_ws or "Marketing")

        deduped.append(s)
        if len(deduped) >= 20:
            break

    return deduped


@router.get("", response_model=list[UserOut])
def list_users(db: Session = Depends(get_db), _: User = Depends(require_super_admin)):
    return db.query(User).filter(User.is_active == True).all()


@router.put("/{user_id}", response_model=UserOut)
def update_user(user_id: int, payload: UserUpdate, db: Session = Depends(get_db), _: User = Depends(require_super_admin)):
    user = db.get(User, user_id)
    if not user:
        raise HTTPException(status_code=404, detail="User not found.")
    if payload.name:
        user.name = payload.name
    if payload.email:
        user.email = payload.email
    if payload.password:
        user.hashed_password = hash_password(payload.password)
    db.commit()
    db.refresh(user)
    log_activity(
        db, "User Updated", "User",
        f"User {user.name} was updated.",
        "System/Admin", user.id,
        entity_name=user.name,
    )
    return user


def send_password_reset_otp(recipient: str, otp: str) -> None:
    if not all([settings.SMTP_HOST, settings.SMTP_USERNAME, settings.SMTP_PASSWORD, settings.SMTP_FROM_EMAIL]):
        raise HTTPException(status_code=503, detail="Password-reset email is not configured. Ask the system administrator to configure SMTP.")
    message = EmailMessage()
    message["Subject"] = "JB Engineering password reset code"
    message["From"] = settings.SMTP_FROM_EMAIL
    message["To"] = recipient
    message.set_content(f"Your JB Engineering password reset code is: {otp}\n\nThis code expires in {settings.PASSWORD_RESET_OTP_EXPIRE_MINUTES} minutes. Do not share it with anyone.")
    try:
        with smtplib.SMTP(settings.SMTP_HOST, settings.SMTP_PORT, timeout=15) as smtp:
            if settings.SMTP_USE_TLS:
                smtp.starttls()
            smtp.login(settings.SMTP_USERNAME, settings.SMTP_PASSWORD)
            smtp.send_message(message)
    except Exception:
        raise HTTPException(status_code=503, detail="Could not send reset email. Please try again later.")


@router.post("/password-reset/request")
def request_password_reset(payload: PasswordResetRequest, db: Session = Depends(get_db)):
    email = payload.email.strip().lower()
    user = db.query(User).filter(User.email == email, User.is_active == True).first()
    # Same response prevents an attacker from discovering which emails exist.
    if not user:
        return {"message": "If this email is registered, an OTP has been sent."}
    otp = f"{secrets.randbelow(1_000_000):06d}"
    send_password_reset_otp(user.email, otp)
    password_reset_codes[email] = {"otp": otp, "expires_at": datetime.utcnow() + timedelta(minutes=settings.PASSWORD_RESET_OTP_EXPIRE_MINUTES), "attempts": 0}
    return {"message": "If this email is registered, an OTP has been sent."}


@router.post("/password-reset/confirm")
def confirm_password_reset(payload: PasswordResetConfirm, db: Session = Depends(get_db)):
    email = payload.email.strip().lower()
    stored = password_reset_codes.get(email)
    if not stored or datetime.utcnow() > stored["expires_at"]:
        password_reset_codes.pop(email, None)
        raise HTTPException(status_code=400, detail="OTP expired or invalid. Request a new code.")
    if stored["attempts"] >= 5:
        password_reset_codes.pop(email, None)
        raise HTTPException(status_code=429, detail="Too many incorrect OTP attempts. Request a new code.")
    if not secrets.compare_digest(stored["otp"], payload.otp.strip()):
        stored["attempts"] += 1
        raise HTTPException(status_code=400, detail="Incorrect OTP.")
    if len(payload.password) < 8:
        raise HTTPException(status_code=422, detail="Password must contain at least 8 characters.")
    user = db.query(User).filter(User.email == email).first()
    if not user:
        raise HTTPException(status_code=400, detail="OTP expired or invalid. Request a new code.")
    user.hashed_password = hash_password(payload.password)
    password_reset_codes.pop(email, None)
    db.commit()
    log_activity(
        db, "Password Reset", "User",
        f"User {user.name} reset their password.",
        user.name, user.id,
        entity_name=user.name,
    )
    return {"message": "Password updated successfully."}


@router.post("/password/change")
def change_password(payload: PasswordChange, db: Session = Depends(get_db)):
    """Simple no-email password change: knowledge of the current password is
    required, so an email address alone cannot be used to take over an account."""
    user = db.query(User).filter(User.email == payload.email.strip().lower(), User.is_active == True).first()
    if not user or not verify_password(payload.current_password, user.hashed_password):
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Email or current password is incorrect.")
    user.hashed_password = hash_password(payload.password)
    db.commit()
    log_activity(db, "Password Changed", "User", f"User {user.name} changed their password.", user.name, user.id, entity_name=user.name)
    return {"message": "Password updated successfully."}
