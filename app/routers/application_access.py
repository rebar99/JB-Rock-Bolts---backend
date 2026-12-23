import json
from typing import Dict, List, Optional
from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel
from sqlalchemy.orm import Session
from app.database import Base, get_db
from app.models.models import User, Application, ApplicationAccess, UserSession, POApprovalLevelApprover, POApproverPermission, StorePurchaseOrderApproval, HREmployeeCategory
from app.utils.auth import get_current_user, require_super_admin, user_hr_category_access, user_hr_department_access

router = APIRouter(prefix="/api/application-access", tags=["Application Access"])
VALID_ROLES = {"user", "admin"}

class AccessUpdate(BaseModel):
    marketing: str
    store_purchase: str
    accounts: str = "none"
    hr: str = "none"
    production: str = "none"
    site_operation: str = "none"
    is_super_admin: bool = False


class UserNameUpdate(BaseModel):
    name: str


class HRDepartmentAccessUpdate(BaseModel):
    hr_department_access: str


class HRCategoryAccessUpdate(BaseModel):
    categories: List[str]
    hr_role: Optional[str] = None
    hr_can_manage_masters: Optional[bool] = None

def access_map(user: User) -> Dict[str, str]:
    # Super Admin always has admin access to all applications
    if user.is_super_admin:
        return {"marketing": "admin", "store_purchase": "admin", "accounts": "admin", "hr": "admin", "production": "admin", "site_operation": "admin"}
    # Default to "none" — access is only granted when an explicit row exists.
    result = {"marketing": "none", "store_purchase": "none", "accounts": "none", "hr": "none", "production": "none", "site_operation": "none"}
    for item in user.application_access:
        result[item.application.code] = item.role
    return result

def serialize_user(user: User) -> dict:
    is_super = bool(user.is_super_admin)
    access = access_map(user)
    return {"id": user.id, "name": user.name, "email": user.email,
            "is_active": user.is_active, "is_super_admin": is_super,
            "is_admin": is_super or access["marketing"] == "admin",
            "hr_department_access": "both" if is_super else user_hr_department_access(user),
            "hr_category_access": ["all"] if is_super else user_hr_category_access(user),
            "hr_can_manage_masters": bool(is_super or getattr(user, "hr_can_manage_masters", False)),
            "application_access": access, "created_at": user.created_at}

@router.get("/me")
def my_access(current_user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    return serialize_user(current_user)

def is_super_admin_local(user: User) -> bool:
    if not user:
        return False
    return bool(getattr(user, "is_super_admin", False))

@router.get("/users")
def users(current_user: User = Depends(get_current_user), db: Session = Depends(get_db)) -> List[dict]:
    is_super = is_super_admin_local(current_user)
    if not is_super:
        raise HTTPException(status_code=403, detail="Super Admin access required.")
    return [serialize_user(user) for user in db.query(User).order_by(User.name).all()]

@router.put("/users/{user_id}")
def update_access(user_id: int, payload: AccessUpdate, actor: User = Depends(require_super_admin), db: Session = Depends(get_db)):
    if payload.marketing not in VALID_ROLES or payload.store_purchase not in VALID_ROLES:
        raise HTTPException(status_code=422, detail="Role must be user or admin.")
    accounts_role = payload.accounts if payload.accounts in VALID_ROLES else None
    hr_role = payload.hr if payload.hr in VALID_ROLES else None
    production_role = payload.production if payload.production in VALID_ROLES else None
    site_op_role = payload.site_operation if payload.site_operation in VALID_ROLES else None
    user = db.get(User, user_id)
    if not user:
        raise HTTPException(status_code=404, detail="User not found.")
    apps = {app.code: app for app in db.query(Application).all()}
    for code, role in {"marketing": payload.marketing, "store_purchase": payload.store_purchase}.items():
        row = db.query(ApplicationAccess).filter_by(user_id=user.id, application_id=apps[code].id).first()
        if not row:
            row = ApplicationAccess(user_id=user.id, application_id=apps[code].id, role=role)
            db.add(row)
        else:
            row.role = role
    # Handle accounts access (optional — only if accounts Application exists)
    if accounts_role and "accounts" in apps:
        acc_row = db.query(ApplicationAccess).filter_by(user_id=user.id, application_id=apps["accounts"].id).first()
        if not acc_row:
            acc_row = ApplicationAccess(user_id=user.id, application_id=apps["accounts"].id, role=accounts_role)
            db.add(acc_row)
        else:
            acc_row.role = accounts_role
    elif not accounts_role and "accounts" in apps:
        # Remove accounts access if set to "none"
        db.query(ApplicationAccess).filter_by(user_id=user.id, application_id=apps["accounts"].id).delete()
    # Handle hr access
    if hr_role and "hr" in apps:
        hr_row = db.query(ApplicationAccess).filter_by(user_id=user.id, application_id=apps["hr"].id).first()
        if not hr_row:
            hr_row = ApplicationAccess(user_id=user.id, application_id=apps["hr"].id, role=hr_role)
            db.add(hr_row)
        else:
            hr_row.role = hr_role
    elif not hr_role and "hr" in apps:
        db.query(ApplicationAccess).filter_by(user_id=user.id, application_id=apps["hr"].id).delete()
    # Handle production access
    if production_role and "production" in apps:
        prod_row = db.query(ApplicationAccess).filter_by(user_id=user.id, application_id=apps["production"].id).first()
        if not prod_row:
            prod_row = ApplicationAccess(user_id=user.id, application_id=apps["production"].id, role=production_role)
            db.add(prod_row)
        else:
            prod_row.role = production_role
    elif not production_role and "production" in apps:
        db.query(ApplicationAccess).filter_by(user_id=user.id, application_id=apps["production"].id).delete()
    # Handle site_operation access
    if site_op_role and "site_operation" in apps:
        so_row = db.query(ApplicationAccess).filter_by(user_id=user.id, application_id=apps["site_operation"].id).first()
        if not so_row:
            so_row = ApplicationAccess(user_id=user.id, application_id=apps["site_operation"].id, role=site_op_role)
            db.add(so_row)
        else:
            so_row.role = site_op_role
    elif not site_op_role and "site_operation" in apps:
        db.query(ApplicationAccess).filter_by(user_id=user.id, application_id=apps["site_operation"].id).delete()
    user.is_super_admin = payload.is_super_admin
    db.commit(); db.refresh(user)
    return serialize_user(user)


@router.patch("/users/{user_id}/name")
def update_user_name(user_id: int, payload: UserNameUpdate, actor: User = Depends(require_super_admin), db: Session = Depends(get_db)):
    new_name = (payload.name or "").strip()
    if not new_name:
        raise HTTPException(status_code=422, detail="User name is required.")
    user = db.get(User, user_id)
    if not user:
        raise HTTPException(status_code=404, detail="User not found.")
    user.name = new_name
    db.query(StorePurchaseOrderApproval).filter(StorePurchaseOrderApproval.approver_id == user.id).update(
        {"approver_name": new_name}, synchronize_session=False
    )
    db.query(StorePurchaseOrderApproval).filter(StorePurchaseOrderApproval.next_approver_id == user.id).update(
        {"next_approver_name": new_name}, synchronize_session=False
    )
    db.commit()
    db.refresh(user)
    return serialize_user(user)


@router.put("/users/{user_id}/hr-department")
def update_hr_department_access(
    user_id: int,
    payload: HRDepartmentAccessUpdate,
    actor: User = Depends(require_super_admin),
    db: Session = Depends(get_db),
):
    val = (payload.hr_department_access or "").strip().lower()
    if val not in ("head_office", "site", "both"):
        raise HTTPException(
            status_code=422,
            detail="hr_department_access must be 'head_office', 'site', or 'both'.",
        )
    user = db.get(User, user_id)
    if not user:
        raise HTTPException(status_code=404, detail="User not found.")
    user.hr_department_access = "both" if user.is_super_admin else val
    user.hr_category_access = json.dumps(["all"] if (user.is_super_admin or val == "both") else [val])
    db.commit()
    db.refresh(user)
    return serialize_user(user)


@router.put("/users/{user_id}/hr-categories")
def update_hr_category_access(
    user_id: int,
    payload: HRCategoryAccessUpdate,
    actor: User = Depends(require_super_admin),
    db: Session = Depends(get_db),
):
    user = db.get(User, user_id)
    if not user:
        raise HTTPException(status_code=404, detail="User not found.")

    valid_codes = {
        r[0]
        for r in db.query(HREmployeeCategory.code).filter(HREmployeeCategory.is_active == True).all()
        if r[0]
    } or {"head_office", "site"}

    cleaned = [str(c).strip().lower() for c in (payload.categories or []) if str(c).strip()]
    if "all" in cleaned:
        final_cats = ["all"]
    else:
        final_cats = [c for c in dict.fromkeys(cleaned) if c in valid_codes]
        if not final_cats:
            raise HTTPException(status_code=422, detail="Select at least one HR category or 'all'.")

    if user.is_super_admin:
        user.hr_category_access = json.dumps(["all"])
        user.hr_department_access = "both"
    else:
        user.hr_category_access = json.dumps(final_cats)
        if "all" in final_cats or len(final_cats) > 1:
            user.hr_department_access = "both"
        elif final_cats == ["site"]:
            user.hr_department_access = "site"
        else:
            user.hr_department_access = "head_office"

        if payload.hr_role is not None:
            role_val = payload.hr_role.strip().lower()
            if role_val not in ("admin", "user", "none"):
                raise HTTPException(status_code=422, detail="hr_role must be 'admin', 'user', or 'none'.")
            hr_app = db.query(Application).filter(Application.code == "hr").first()
            if hr_app:
                existing_acc = db.query(ApplicationAccess).filter(
                    ApplicationAccess.user_id == user.id,
                    ApplicationAccess.application_id == hr_app.id,
                ).first()
                if role_val == "none":
                    if existing_acc:
                        db.delete(existing_acc)
                else:
                    if existing_acc:
                        existing_acc.role = role_val
                    else:
                        db.add(ApplicationAccess(user_id=user.id, application_id=hr_app.id, role=role_val))

        if payload.hr_can_manage_masters is not None:
            user.hr_can_manage_masters = bool(payload.hr_can_manage_masters)

    db.commit()
    db.refresh(user)
    return serialize_user(user)


@router.delete("/users/{user_id}")
def delete_user_access_account(user_id: int, actor: User = Depends(require_super_admin), db: Session = Depends(get_db)):
    """Delete a user selected by Super Admin, including their access records."""
    user = db.get(User, user_id)
    if not user:
        raise HTTPException(status_code=404, detail="User not found.")
    if user.id == actor.id:
        raise HTTPException(status_code=400, detail="You cannot delete your own account.")
    if user.is_super_admin and db.query(User).filter(User.is_super_admin.is_(True)).count() <= 1:
        raise HTTPException(status_code=400, detail="At least one Super Admin account must remain.")

    # Clean up every foreign key referencing users.id across all tables:
    # - Nullable audit/reference columns (e.g. created_by_user_id) are set to NULL
    #   to preserve historical PO / WO / verification records.
    # - Non-nullable user-owned rows (sessions, permissions, approvals, etc.) are deleted.
    try:
        for tbl in Base.metadata.tables.values():
            if tbl.name == "users":
                continue
            for col in tbl.columns:
                if any(fk.column.table.name == "users" for fk in col.foreign_keys):
                    if col.nullable:
                        db.execute(tbl.update().where(col == user.id).values({col.name: None}))
                    else:
                        db.execute(tbl.delete().where(col == user.id))

        name = user.name
        db.delete(user)
        db.commit()
    except Exception as exc:
        db.rollback()
        raise HTTPException(status_code=500, detail=f"Failed to delete user: {exc}")
    return {"message": f"User {name} was deleted."}
