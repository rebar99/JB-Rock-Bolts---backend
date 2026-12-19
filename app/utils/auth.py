from typing import Optional
from fastapi import Depends, Header, HTTPException, status
from jose import jwt, JWTError
from sqlalchemy.orm import Session
from app.config import settings
from app.database import get_db
from app.models.models import User, Application, ApplicationAccess


def application_role(user: User, db: Session, application_code: str) -> str:
    if user.is_super_admin:
        return "admin"
    row = (db.query(ApplicationAccess.role)
        .join(Application)
        .filter(ApplicationAccess.user_id == user.id, Application.code == application_code)
        .first())
    # Both applications are available to every approved user.  A missing row
    # is deliberately treated as read-only user access, never as a denial.
    return row[0] if row and row[0] == "admin" else "user"


def require_application_access(user: User, db: Session, application_code: str, admin: bool = False) -> User:
    role = application_role(user, db, application_code)
    if role == "none":
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=f"No access to {application_code}.")
    if admin and role != "admin":
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=f"{application_code} admin access required.")
    return user


def get_user_id_from_token(authorization: str) -> Optional[int]:
    try:
        scheme, token = authorization.split(" ", 1)
        if scheme.lower() != "bearer":
            return None
        payload = jwt.decode(token, settings.SECRET_KEY, algorithms=["HS256"])
        user_id = int(payload.get("sub"))
        return user_id
    except (JWTError, ValueError, AttributeError):
        return None


def _decode_raw_token(token: str) -> Optional[int]:
    """Decode a raw JWT string (without 'Bearer ' prefix) and return user_id."""
    try:
        payload = jwt.decode(token, settings.SECRET_KEY, algorithms=["HS256"])
        return int(payload.get("sub"))
    except (JWTError, ValueError, AttributeError):
        return None


def get_current_user(
    authorization: str = Header(..., alias="Authorization"),
    db: Session = Depends(get_db),
) -> User:
    """FastAPI dependency: extracts Bearer token, validates JWT, returns User.

    Usage:  current_user: User = Depends(get_current_user)
    """
    user_id = get_user_id_from_token(authorization)
    if not user_id:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid or expired token.",
        )
    user = db.get(User, user_id)
    if not user or not user.is_active:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="User not found or inactive.",
        )
    return user


def is_super_admin_user(user: Optional[User]) -> bool:
    if not user:
        return False
    return bool(getattr(user, "is_super_admin", False))

def require_super_admin(
    current_user: User = Depends(get_current_user),
) -> User:
    if not is_super_admin_user(current_user):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Super Admin access required.")
    return current_user


def get_current_user_from_token(
    token: Optional[str] = None,
    authorization: Optional[str] = Header(None, alias="Authorization"),
    db: Session = Depends(get_db),
) -> User:
    """Like get_current_user but also accepts a ?token= query param.

    Useful for document routes opened via window.open() in a new tab.
    Priority: Authorization header > query param.
    """
    user_id = None
    if authorization:
        user_id = get_user_id_from_token(authorization)
    if not user_id and token:
        user_id = _decode_raw_token(token)
    if not user_id:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid or expired token.",
        )
    user = db.get(User, user_id)
    if not user or not user.is_active:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="User not found or inactive.",
        )
    return user


def require_admin(authorization: str, db: Session, detail: str = "Admin access required.", app_code: str = "marketing") -> User:
    if not authorization:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Missing token.")
    user_id = get_user_id_from_token(authorization)
    if not user_id:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid or expired token.")
    user = db.get(User, user_id)
    if not user or not user.is_active:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=detail)
    if app_code == "any":
        is_adm = (
            is_super_admin_user(user)
            or application_role(user, db, "marketing") == "admin"
            or application_role(user, db, "store_purchase") == "admin"
            or application_role(user, db, "accounts") == "admin"
            or application_role(user, db, "hr") == "admin"
        )
        if not is_adm:
            raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=detail)
        return user
    if application_role(user, db, app_code) != "admin":
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=detail)
    return user


def require_admin_for_write(
    authorization: str = Header(..., alias="Authorization"),
    db: Session = Depends(get_db),
) -> User:
    """FastAPI dependency for all mutating (POST/PUT/DELETE) endpoints.

    Allows admin users to proceed; raises HTTP 403 for regular (non-admin) users.
    Regular users have read-only access — they can call GET endpoints freely but
    cannot create, update, delete, or upload any data.

    Usage:  current_user: User = Depends(require_admin_for_write)
    """
    user_id = get_user_id_from_token(authorization)
    if not user_id:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid or expired token.",
        )
    user = db.get(User, user_id)
    if not user or not user.is_active:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="User not found or inactive.",
        )
    if application_role(user, db, "marketing") != "admin":
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="You do not have permission to perform this action. Read-only access only.",
        )
    return user

VALID_HR_DEPARTMENTS = ("head_office", "site")


def user_hr_category_access(user: Optional[User]) -> list[str]:
    """Return list of allowed HR category codes for user (or ['all'] for full access)."""
    import json
    if not user:
        return ["head_office"]
    if getattr(user, "is_super_admin", False):
        return ["all"]
    raw_json = getattr(user, "hr_category_access", None)
    if raw_json and str(raw_json).strip():
        try:
            parsed = json.loads(raw_json)
            if isinstance(parsed, list):
                cleaned = [str(x).strip().lower() for x in parsed if str(x).strip()]
                if cleaned:
                    return ["all"] if "all" in cleaned else list(dict.fromkeys(cleaned))
        except Exception:
            pass
    val = (getattr(user, "hr_department_access", None) or "head_office").strip().lower()
    if val == "both":
        return ["all"]
    if val == "site":
        return ["site"]
    return ["head_office"]


def user_hr_department_access(user: Optional[User]) -> str:
    cats = user_hr_category_access(user)
    if "all" in cats or len(cats) > 1:
        return "both"
    if cats == ["site"]:
        return "site"
    return "head_office"


def user_hr_allowed_depts(user: Optional[User], db: Optional[Session] = None) -> tuple[bool, list[str]]:
    """Return (has_all_access, allowed_active_category_codes)."""
    all_codes = list(VALID_HR_DEPARTMENTS)
    if db is not None:
        from app.models.models import HREmployeeCategory
        rows = (
            db.query(HREmployeeCategory.code)
            .filter(HREmployeeCategory.is_active == True)
            .order_by(HREmployeeCategory.display_order.asc(), HREmployeeCategory.id.asc())
            .all()
        )
        if rows:
            all_codes = [r[0] for r in rows if r[0]]
    cats = user_hr_category_access(user)
    if getattr(user, "is_super_admin", False) or "all" in cats:
        return True, all_codes
    allowed = [c for c in all_codes if c in set(cats)]
    if not allowed:
        allowed = [all_codes[0]] if all_codes else ["head_office"]
    return False, allowed


def resolve_hr_department(
    user: User,
    requested_dept: Optional[str] = None,
    db: Optional[Session] = None,
) -> str:
    has_all, allowed_codes = user_hr_allowed_depts(user, db)
    all_codes = list(VALID_HR_DEPARTMENTS)
    if db is not None:
        from app.models.models import HREmployeeCategory
        rows = db.query(HREmployeeCategory.code).filter(HREmployeeCategory.is_active == True).all()
        if rows:
            all_codes = [r[0] for r in rows if r[0]]

    if requested_dept is not None and str(requested_dept).strip() != "":
        dept = str(requested_dept).strip().lower()
        if dept == "all":
            if not (has_all or len(allowed_codes) > 1):
                raise HTTPException(
                    status_code=status.HTTP_403_FORBIDDEN,
                    detail="You do not have access to all employee categories.",
                )
            return "all"
        if dept not in set(all_codes):
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=f"Invalid HR employee category: '{dept}'.",
            )
        if not has_all and dept not in set(allowed_codes):
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="You do not have access to this HR employee category.",
            )
        return dept
    return allowed_codes[0] if allowed_codes else "head_office"


def get_hr_department(
    x_hr_department: Optional[str] = Header(None, alias="X-HR-Department"),
    department: Optional[str] = None,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> str:
    return resolve_hr_department(current_user, x_hr_department or department, db=db)


def format_hr_access_label(
    user: User,
    db: Optional[Session] = None,
    cat_map: Optional[dict[str, str]] = None,
) -> str:
    """Return a display label for a user's HR access ('Admin' or category names)."""
    cats = user_hr_category_access(user)
    if is_super_admin_user(user) or "all" in cats:
        return "Admin"
    if cat_map is None and db is not None:
        from app.models.models import HREmployeeCategory
        rows = db.query(HREmployeeCategory.code, HREmployeeCategory.name).all()
        cat_map = {c: n for c, n in rows if c and n}
    cat_map = cat_map or {}
    fallback = {"head_office": "Rebar Plant", "site": "Rebar Site"}
    labels = [cat_map.get(c) or fallback.get(c) or c.replace("_", " ").title() for c in cats]
    return ", ".join(labels) if labels else "Rebar Plant"

