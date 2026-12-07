from fastapi import APIRouter, Depends, HTTPException, status
from sqlalchemy.orm import Session
from typing import List, Optional
from app.database import get_db
from app.models.models import Project, Client, WorkOrder
from app.schemas.project import ProjectCreate, ProjectUpdate, ProjectOut
from app.utils.helpers import log_activity, normalize_client_name, normalize_project_name
from app.utils.auth import require_admin_for_write
from app.models.models import User

router = APIRouter(prefix="/api/projects", tags=["Projects"])

@router.get("", response_model=List[ProjectOut])
def list_projects(client_id: int = None, client_name: str = None, source: Optional[str] = None, db: Session = Depends(get_db)):
    q = db.query(Project)
    if client_id:
        q = q.filter(Project.client_id == client_id)
    if client_name:
        # Matched by normalized name, not exact string, so selecting any
        # spelling variant of a client ("M/s. Afcons" vs "M/s. Afcons
        # Infrastructure Limited") still surfaces every project tied to
        # that client, regardless of which duplicate Client row it's on.
        target_key = normalize_client_name(client_name)
        matching_client_ids = [
            c.id for c in db.query(Client.id, Client.name).all()
            if normalize_client_name(c.name) == target_key
        ]
        if not matching_client_ids:
            return []
        q = q.filter(Project.client_id.in_(matching_client_ids))

    projects = q.order_by(Project.name).all()

    # Collapse near-duplicate project names (case/spacing variants) to one
    # representative row per normalized name — the same rationale as the
    # client-name dedup above, since duplicate Client rows can each carry
    # their own copy of "the same" project under a slightly different
    # spelling.
    seen = set()
    deduped = []
    for p in projects:
        key = normalize_project_name(p.name)
        if key in seen:
            continue
        seen.add(key)
        deduped.append(p)

    # Work Orders draw their "Name of Project" dropdown from projects that
    # actually have a Work Order on record — not every project tied to the
    # client, which also includes ones only ever used on a Purchase Order.
    # Matched via WorkOrder.project (free-typed text field) rather than the
    # project_id FK, since older Work Orders may not have that FK set.
    if source == "wo":
        wo_project_keys = {
            normalize_project_name(p) for (p,) in db.query(WorkOrder.project).filter(WorkOrder.project.isnot(None)).all()
            if normalize_project_name(p)
        }
        deduped = [p for p in deduped if normalize_project_name(p.name) in wo_project_keys]

    return deduped

@router.post("", response_model=ProjectOut, status_code=status.HTTP_201_CREATED)
def create_project(payload: ProjectCreate, db: Session = Depends(get_db), current_user: User = Depends(require_admin_for_write)):
    client = db.query(Client).filter(Client.name == payload.client_name).first()
    if not client:
        client = Client(name=payload.client_name, location="Unknown")
        db.add(client)
        db.commit()
        db.refresh(client)
        
    project = Project(name=payload.name, client_id=client.id)
    db.add(project)
    db.commit()
    db.refresh(project)
    log_activity(db, "Project Created", "Project", f"Created project {project.name} for client {client.name}.", payload.created_by or "System", project.id, entity_name=project.name)
    return project


@router.put("/{project_id}", response_model=ProjectOut)
def update_project(project_id: int, payload: ProjectUpdate, db: Session = Depends(get_db), current_user: User = Depends(require_admin_for_write)):
    from sqlalchemy import func
    from app.models.models import PurchaseOrder, Sale, WorkOrderSale, CreditNote

    project = db.get(Project, project_id)
    if not project:
        raise HTTPException(status_code=404, detail="Project not found.")

    old_name = project.name
    new_name = payload.name.strip()
    if not new_name:
        raise HTTPException(status_code=400, detail="Project name cannot be empty.")

    if new_name.lower() != old_name.strip().lower():
        conflict = db.query(Project).filter(
            Project.id != project.id,
            Project.client_id == project.client_id,
            func.lower(func.trim(Project.name)) == new_name.lower()
        ).first()
        if conflict:
            raise HTTPException(
                status_code=400,
                detail=f"Another project with the name '{conflict.name}' already exists for this client. Use Merge instead."
            )

    project.name = new_name

    if new_name != old_name:
        old_key = old_name.strip().lower()
        db.query(PurchaseOrder).filter(
            (PurchaseOrder.project_id == project.id) | (func.lower(func.trim(PurchaseOrder.project)) == old_key)
        ).update({"project_id": project.id, "project": new_name}, synchronize_session=False)

        db.query(Sale).filter(func.lower(func.trim(Sale.project)) == old_key).update(
            {"project": new_name}, synchronize_session=False
        )

        db.query(WorkOrder).filter(
            (WorkOrder.project_id == project.id) | (func.lower(func.trim(WorkOrder.project)) == old_key)
        ).update({"project_id": project.id, "project": new_name}, synchronize_session=False)

        db.query(WorkOrderSale).filter(func.lower(func.trim(WorkOrderSale.project)) == old_key).update(
            {"project": new_name}, synchronize_session=False
        )

        db.query(CreditNote).filter(func.lower(func.trim(CreditNote.project)) == old_key).update(
            {"project": new_name}, synchronize_session=False
        )

    db.commit()
    db.refresh(project)

    if new_name != old_name:
        log_activity(
            db,
            "Project Updated",
            "Project",
            f"Renamed project '{old_name}' -> '{new_name}'.",
            payload.updated_by or "System",
            project.id,
            entity_name=project.name,
        )

    return project

@router.delete("/{project_id}", status_code=status.HTTP_204_NO_CONTENT)
def delete_project(project_id: int, deleted_by: Optional[str] = None, db: Session = Depends(get_db), current_user: User = Depends(require_admin_for_write)):
    project = db.get(Project, project_id)
    if not project:
        raise HTTPException(status_code=404, detail="Project not found.")
    name = project.name
    db.delete(project)
    db.commit()
    log_activity(db, "Project Deleted", "Project", f"Deleted project {name}.", deleted_by or "System", project_id, entity_name=name)


from app.schemas.project import MergeProjectsRequest

@router.post("/merge", status_code=status.HTTP_200_OK)
def merge_projects(payload: MergeProjectsRequest, db: Session = Depends(get_db), current_user: User = Depends(require_admin_for_write)):
    from app.models.models import PurchaseOrder, Sale, WorkOrder, WorkOrderSale
    from sqlalchemy import func
    
    master = db.get(Project, payload.master_id)
    if not master:
        raise HTTPException(status_code=404, detail="Master project not found.")

    duplicates = db.query(Project).filter(Project.id.in_(payload.duplicate_ids)).all()
    if not duplicates:
        raise HTTPException(status_code=404, detail="No duplicate projects found.")

    for duplicate in duplicates:
        if duplicate.id == master.id:
            continue

        # Update PurchaseOrders
        db.query(PurchaseOrder).filter(
            (PurchaseOrder.project_id == duplicate.id) | (func.lower(func.trim(PurchaseOrder.project)) == func.lower(duplicate.name.strip()))
        ).update(
            {"project_id": master.id, "project": master.name}, synchronize_session=False
        )

        # Update Sales
        db.query(Sale).filter(func.lower(func.trim(Sale.project)) == func.lower(duplicate.name.strip())).update(
            {"project": master.name}, synchronize_session=False
        )

        # Update WorkOrders
        db.query(WorkOrder).filter(
            (WorkOrder.project_id == duplicate.id) | (func.lower(func.trim(WorkOrder.project)) == func.lower(duplicate.name.strip()))
        ).update(
            {"project_id": master.id, "project": master.name}, synchronize_session=False
        )

        # Update WorkOrderSales
        db.query(WorkOrderSale).filter(func.lower(func.trim(WorkOrderSale.project)) == func.lower(duplicate.name.strip())).update(
            {"project": master.name}, synchronize_session=False
        )

        # Delete duplicate
        db.delete(duplicate)

        log_activity(
            db, 
            "Project Merged", 
            "Project", 
            f"Merged duplicate project '{duplicate.name}' into '{master.name}'.", 
            payload.merged_by or "System",
            master.id,
            entity_name=master.name
        )
    
    db.commit()
    return {"message": f"Successfully merged into {master.name}"}
