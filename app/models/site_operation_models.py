from sqlalchemy import (
    Boolean,
    Column,
    Date,
    DateTime,
    Float,
    ForeignKey,
    Integer,
    String,
    Text,
    func,
)
from sqlalchemy.orm import relationship
from app.database import Base


class SiteStation(Base):
    __tablename__ = "site_stations"

    id = Column(Integer, primary_key=True, index=True)
    project_id = Column(Integer, ForeignKey("projects.id"), nullable=False, index=True)
    name = Column(String(200), nullable=False, index=True)
    code = Column(String(80), nullable=True)
    location = Column(String(200), nullable=True)
    status = Column(String(30), nullable=False, default="Active")
    is_deleted = Column(Boolean, nullable=False, default=False, index=True)
    created_by = Column(String(150), nullable=True)
    created_at = Column(DateTime, server_default=func.now())
    updated_by = Column(String(150), nullable=True)
    updated_at = Column(DateTime, server_default=func.now(), onupdate=func.now())

    project_rel = relationship("Project")


class SiteEquipment(Base):
    __tablename__ = "site_equipment"

    id = Column(Integer, primary_key=True, index=True)
    project_id = Column(Integer, ForeignKey("projects.id"), nullable=True, index=True)
    station_id = Column(Integer, ForeignKey("site_stations.id"), nullable=True, index=True)
    name = Column(String(200), nullable=False, index=True)
    code = Column(String(80), nullable=True)
    equipment_type = Column(String(100), nullable=True)
    status = Column(String(30), nullable=False, default="Active")
    is_deleted = Column(Boolean, nullable=False, default=False, index=True)
    created_by = Column(String(150), nullable=True)
    created_at = Column(DateTime, server_default=func.now())
    updated_by = Column(String(150), nullable=True)
    updated_at = Column(DateTime, server_default=func.now(), onupdate=func.now())

    project_rel = relationship("Project")
    station_rel = relationship("SiteStation")


class SiteUserAssignment(Base):
    __tablename__ = "site_user_assignments"

    id = Column(Integer, primary_key=True, index=True)
    user_id = Column(Integer, ForeignKey("users.id"), nullable=False, index=True)
    project_id = Column(Integer, ForeignKey("projects.id"), nullable=False, index=True)
    station_id = Column(Integer, ForeignKey("site_stations.id"), nullable=True, index=True)
    can_edit_dpr = Column(Boolean, nullable=False, default=True)
    can_delete = Column(Boolean, nullable=False, default=False)
    created_by = Column(String(150), nullable=True)
    created_at = Column(DateTime, server_default=func.now())

    user_rel = relationship("User")
    project_rel = relationship("Project")
    station_rel = relationship("SiteStation")


class SiteDPREntry(Base):
    __tablename__ = "site_dpr_entries"

    id = Column(Integer, primary_key=True, index=True)
    client_id = Column(Integer, ForeignKey("clients.id"), nullable=False, index=True)
    project_id = Column(Integer, ForeignKey("projects.id"), nullable=False, index=True)
    station_id = Column(Integer, ForeignKey("site_stations.id"), nullable=False, index=True)
    dpr_date = Column(Date, nullable=False, index=True)
    dpr_month = Column(Integer, nullable=True, index=True)
    dpr_year = Column(Integer, nullable=True, index=True)
    equipment_id = Column(Integer, ForeignKey("site_equipment.id"), nullable=True, index=True)
    remarks = Column(Text, nullable=True)
    is_deleted = Column(Boolean, nullable=False, default=False, index=True)
    created_by = Column(String(150), nullable=True)
    created_at = Column(DateTime, server_default=func.now())
    updated_by = Column(String(150), nullable=True)
    updated_at = Column(DateTime, server_default=func.now(), onupdate=func.now())

    client_rel = relationship("Client")
    project_rel = relationship("Project")
    station_rel = relationship("SiteStation")
    equipment_rel = relationship("SiteEquipment")
    lines = relationship("SiteDPRLine", back_populates="dpr_rel", cascade="all, delete-orphan")


class SiteDPRLine(Base):
    __tablename__ = "site_dpr_lines"

    id = Column(Integer, primary_key=True, index=True)
    dpr_id = Column(Integer, ForeignKey("site_dpr_entries.id", ondelete="CASCADE"), nullable=False, index=True)
    line_date = Column(Date, nullable=True, index=True)
    size = Column(String(20), nullable=False, index=True)  # 16mm, 20mm, 25mm, 32mm, 40mm
    shift = Column(String(20), nullable=False, index=True)  # Day, Night
    a_type_qty = Column(Float, nullable=False, default=0.0)
    b_type_qty = Column(Float, nullable=False, default=0.0)
    total_qty = Column(Float, nullable=False, default=0.0)

    dpr_rel = relationship("SiteDPREntry", back_populates="lines")


class SiteMaterialMaster(Base):
    __tablename__ = "site_materials"

    id = Column(Integer, primary_key=True, index=True)
    material_name = Column(String(200), nullable=False, index=True)
    material_code = Column(String(80), nullable=False, unique=True, index=True)
    category = Column(String(100), nullable=False, default="General")
    unit = Column(String(50), nullable=False, default="Nos")
    min_stock_level = Column(Float, nullable=False, default=0.0)
    description = Column(Text, nullable=True)
    status = Column(String(30), nullable=False, default="Active")
    is_deleted = Column(Boolean, nullable=False, default=False, index=True)
    created_by = Column(String(150), nullable=True)
    created_at = Column(DateTime, server_default=func.now())
    updated_by = Column(String(150), nullable=True)
    updated_at = Column(DateTime, server_default=func.now(), onupdate=func.now())


class SiteMaterialInward(Base):
    __tablename__ = "site_material_inwards"

    id = Column(Integer, primary_key=True, index=True)
    client_id = Column(Integer, ForeignKey("clients.id"), nullable=False, index=True)
    project_id = Column(Integer, ForeignKey("projects.id"), nullable=False, index=True)
    station_id = Column(Integer, ForeignKey("site_stations.id"), nullable=False, index=True)
    inward_date = Column(Date, nullable=False, index=True)
    material_id = Column(Integer, ForeignKey("site_materials.id"), nullable=False, index=True)
    quantity_received = Column(Float, nullable=False, default=0.0)
    unit = Column(String(50), nullable=False)
    supplier_name = Column(String(200), nullable=True)
    invoice_challan_no = Column(String(120), nullable=True)
    bill_file_url = Column(String(500), nullable=True)
    remarks = Column(Text, nullable=True)
    is_deleted = Column(Boolean, nullable=False, default=False, index=True)
    created_by = Column(String(150), nullable=True)
    created_at = Column(DateTime, server_default=func.now())
    updated_by = Column(String(150), nullable=True)
    updated_at = Column(DateTime, server_default=func.now(), onupdate=func.now())

    client_rel = relationship("Client")
    project_rel = relationship("Project")
    station_rel = relationship("SiteStation")
    material_rel = relationship("SiteMaterialMaster")


class SiteMaterialIssue(Base):
    __tablename__ = "site_material_issues"

    id = Column(Integer, primary_key=True, index=True)
    issue_date = Column(Date, nullable=False, index=True)
    project_id = Column(Integer, ForeignKey("projects.id"), nullable=False, index=True)
    station_id = Column(Integer, ForeignKey("site_stations.id"), nullable=False, index=True)
    material_id = Column(Integer, ForeignKey("site_materials.id"), nullable=False, index=True)
    issue_quantity = Column(Float, nullable=False, default=0.0)
    unit = Column(String(50), nullable=False)
    issued_to = Column(String(200), nullable=False)
    purpose = Column(String(300), nullable=True)
    shift = Column(String(20), nullable=False, default="Day")
    remarks = Column(Text, nullable=True)
    is_deleted = Column(Boolean, nullable=False, default=False, index=True)
    created_by = Column(String(150), nullable=True)
    created_at = Column(DateTime, server_default=func.now())
    updated_by = Column(String(150), nullable=True)
    updated_at = Column(DateTime, server_default=func.now(), onupdate=func.now())

    project_rel = relationship("Project")
    station_rel = relationship("SiteStation")
    material_rel = relationship("SiteMaterialMaster")


class SiteMaterialConsumption(Base):
    __tablename__ = "site_material_consumptions"

    id = Column(Integer, primary_key=True, index=True)
    consumption_date = Column(Date, nullable=False, index=True)
    client_id = Column(Integer, ForeignKey("clients.id"), nullable=False, index=True)
    project_id = Column(Integer, ForeignKey("projects.id"), nullable=False, index=True)
    station_id = Column(Integer, ForeignKey("site_stations.id"), nullable=False, index=True)
    equipment_id = Column(Integer, ForeignKey("site_equipment.id"), nullable=True, index=True)
    shift = Column(String(20), nullable=False, default="Day")
    material_id = Column(Integer, ForeignKey("site_materials.id"), nullable=False, index=True)
    issue_id = Column(Integer, ForeignKey("site_material_issues.id"), nullable=True, index=True)
    issued_quantity = Column(Float, nullable=False, default=0.0)
    actual_consumed_quantity = Column(Float, nullable=False, default=0.0)
    returned_quantity = Column(Float, nullable=False, default=0.0)
    wastage_quantity = Column(Float, nullable=False, default=0.0)
    remarks = Column(Text, nullable=True)
    is_deleted = Column(Boolean, nullable=False, default=False, index=True)
    created_by = Column(String(150), nullable=True)
    created_at = Column(DateTime, server_default=func.now())
    updated_by = Column(String(150), nullable=True)
    updated_at = Column(DateTime, server_default=func.now(), onupdate=func.now())

    client_rel = relationship("Client")
    project_rel = relationship("Project")
    station_rel = relationship("SiteStation")
    equipment_rel = relationship("SiteEquipment")
    material_rel = relationship("SiteMaterialMaster")
    issue_rel = relationship("SiteMaterialIssue")


class SiteAuditLog(Base):
    __tablename__ = "site_audit_logs"

    id = Column(Integer, primary_key=True, index=True)
    entity_type = Column(String(60), nullable=False, index=True)
    entity_id = Column(Integer, nullable=False, index=True)
    action = Column(String(30), nullable=False)  # CREATE, UPDATE, DELETE
    details = Column(Text, nullable=True)
    performed_by = Column(String(150), nullable=True)
    performed_at = Column(DateTime, server_default=func.now(), index=True)


class SiteDPRSize(Base):
    __tablename__ = "site_dpr_sizes"

    id = Column(Integer, primary_key=True, index=True)
    name = Column(String(40), nullable=False, unique=True, index=True)
    sort_order = Column(Integer, nullable=False, default=100)
    created_by = Column(String(150), nullable=True)
    created_at = Column(DateTime, server_default=func.now())


class ChaserSize(Base):
    __tablename__ = "site_chaser_sizes"

    id = Column(Integer, primary_key=True, index=True)
    key = Column(String(40), nullable=False, unique=True, index=True)
    received_label = Column(String(60), nullable=False)
    dispatch_label = Column(String(60), nullable=False)
    sort_order = Column(Integer, nullable=False, default=100)
    created_by = Column(String(150), nullable=True)
    created_at = Column(DateTime, server_default=func.now())


class ChaserCategory(Base):
    __tablename__ = "site_chaser_categories"

    id = Column(Integer, primary_key=True, index=True)
    name = Column(String(150), nullable=False, unique=True, index=True)
    default_makes = Column(Text, nullable=True)  # comma-separated configurable Make options
    has_transfer = Column(Boolean, nullable=False, default=True)
    sort_order = Column(Integer, nullable=False, default=100)
    status = Column(String(30), nullable=False, default="Active")
    is_deleted = Column(Boolean, nullable=False, default=False, index=True)
    created_by = Column(String(150), nullable=True)
    created_at = Column(DateTime, server_default=func.now())
    updated_by = Column(String(150), nullable=True)
    updated_at = Column(DateTime, server_default=func.now(), onupdate=func.now())


class ChaserDeliverySite(Base):
    __tablename__ = "site_chaser_delivery_sites"

    id = Column(Integer, primary_key=True, index=True)
    name = Column(String(200), nullable=False, unique=True, index=True)
    status = Column(String(30), nullable=False, default="Active")
    created_by = Column(String(150), nullable=True)
    created_at = Column(DateTime, server_default=func.now())


class ChaserReceived(Base):
    __tablename__ = "site_chaser_received"

    id = Column(Integer, primary_key=True, index=True)
    category_id = Column(Integer, ForeignKey("site_chaser_categories.id"), nullable=False, index=True)
    received_date = Column(Date, nullable=False, index=True)
    received_from = Column(String(200), nullable=False)
    qty_16mm = Column(Float, nullable=False, default=0.0)   # 2.5/16mm
    qty_20mm = Column(Float, nullable=False, default=0.0)   # 3.0/20mm
    qty_25mm = Column(Float, nullable=False, default=0.0)   # 3.5/25mm
    qty_32mm = Column(Float, nullable=False, default=0.0)   # 4.0/32mm
    qty_40mm = Column(Float, nullable=False, default=0.0)   # 4.5/36,40mm
    extra_qtys_json = Column(Text, nullable=True)
    total_qty = Column(Float, nullable=False, default=0.0)
    remarks = Column(Text, nullable=True)
    is_deleted = Column(Boolean, nullable=False, default=False, index=True)
    created_by = Column(String(150), nullable=True)
    created_at = Column(DateTime, server_default=func.now())
    updated_by = Column(String(150), nullable=True)
    updated_at = Column(DateTime, server_default=func.now(), onupdate=func.now())

    category_rel = relationship("ChaserCategory")


class ChaserDispatch(Base):
    __tablename__ = "site_chaser_dispatch"

    id = Column(Integer, primary_key=True, index=True)
    category_id = Column(Integer, ForeignKey("site_chaser_categories.id"), nullable=False, index=True)
    dispatch_date = Column(Date, nullable=False, index=True)
    make = Column(String(150), nullable=False)
    qty_16mm = Column(Float, nullable=False, default=0.0)   # 2.5mm
    qty_20mm = Column(Float, nullable=False, default=0.0)   # 3.0mm
    qty_25mm = Column(Float, nullable=False, default=0.0)   # 3.5mm
    qty_32mm = Column(Float, nullable=False, default=0.0)   # 4.0mm
    qty_40mm = Column(Float, nullable=False, default=0.0)   # 4.5mm
    extra_qtys_json = Column(Text, nullable=True)
    total_qty = Column(Float, nullable=False, default=0.0)
    delivery_site = Column(String(200), nullable=False)
    remarks = Column(Text, nullable=True)
    is_deleted = Column(Boolean, nullable=False, default=False, index=True)
    created_by = Column(String(150), nullable=True)
    created_at = Column(DateTime, server_default=func.now())
    updated_by = Column(String(150), nullable=True)
    updated_at = Column(DateTime, server_default=func.now(), onupdate=func.now())

    category_rel = relationship("ChaserCategory")


class ChaserTransfer(Base):
    __tablename__ = "site_chaser_transfer"

    id = Column(Integer, primary_key=True, index=True)
    category_id = Column(Integer, ForeignKey("site_chaser_categories.id"), nullable=False, index=True)
    transfer_date = Column(Date, nullable=False, index=True)
    transfer_type = Column(String(20), nullable=False, default="OUT")  # OUT (Send) or IN (Receive)
    from_location = Column(String(200), nullable=False)
    to_location = Column(String(200), nullable=False)
    qty_16mm = Column(Float, nullable=False, default=0.0)
    qty_20mm = Column(Float, nullable=False, default=0.0)
    qty_25mm = Column(Float, nullable=False, default=0.0)
    qty_32mm = Column(Float, nullable=False, default=0.0)
    qty_40mm = Column(Float, nullable=False, default=0.0)
    extra_qtys_json = Column(Text, nullable=True)
    total_qty = Column(Float, nullable=False, default=0.0)
    remarks = Column(Text, nullable=True)
    is_deleted = Column(Boolean, nullable=False, default=False, index=True)
    created_by = Column(String(150), nullable=True)
    created_at = Column(DateTime, server_default=func.now())
    updated_by = Column(String(150), nullable=True)
    updated_at = Column(DateTime, server_default=func.now(), onupdate=func.now())

    category_rel = relationship("ChaserCategory")
