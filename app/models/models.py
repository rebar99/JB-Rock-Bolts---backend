from sqlalchemy import (
    Column, Integer, String, Float, Numeric, Text, DateTime, Date, Boolean,
    ForeignKey, Enum, func, UniqueConstraint,
)
from sqlalchemy.orm import relationship
from app.database import Base
from typing import List
import enum


class PaymentStatus(str, enum.Enum):
    PENDING = "Pending"
    PARTIAL = "Partial"
    PAID = "Paid"


class DeliveryStatus(str, enum.Enum):
    NOT_DELIVERED = "Not Delivered"
    DELIVERED = "Delivered"
    PARTIAL = "Partial"


class InventoryStatus(str, enum.Enum):
    IN_STOCK = "In Stock"
    LOW_STOCK = "Low Stock"
    OUT_OF_STOCK = "Out of Stock"


class User(Base):
    __tablename__ = "users"

    id = Column(Integer, primary_key=True, index=True)
    name = Column(String(100), nullable=False)
    email = Column(String(150), unique=True, nullable=False, index=True)
    hashed_password = Column(String(255), nullable=False)
    is_active = Column(Boolean, default=True)
    # This is intentionally a system-wide capability only.  Application admin
    # rights live in application_access and must never be inferred globally.
    is_super_admin = Column(Boolean, default=False, nullable=False)
    hr_department_access = Column(String(30), nullable=False, default="head_office", server_default="head_office")
    hr_category_access = Column(Text, nullable=True)
    hr_can_manage_masters = Column(Boolean, default=False, nullable=False, server_default="0")
    created_at = Column(DateTime, server_default=func.now())
    updated_at = Column(DateTime, server_default=func.now(), onupdate=func.now())

    application_access = relationship("ApplicationAccess", back_populates="user", cascade="all, delete-orphan")

    @property
    def is_admin(self) -> bool:
        if getattr(self, "is_super_admin", False):
            return True
        if hasattr(self, "application_access") and self.application_access:
            for acc in self.application_access:
                if getattr(acc, "role", None) == "admin":
                    return True
        return False


class Application(Base):
    __tablename__ = "applications"

    id = Column(Integer, primary_key=True)
    name = Column(String(100), nullable=False, unique=True)
    code = Column(String(50), nullable=False, unique=True, index=True)
    access = relationship("ApplicationAccess", back_populates="application", cascade="all, delete-orphan")


class ApplicationAccess(Base):
    __tablename__ = "application_access"
    __table_args__ = (UniqueConstraint("user_id", "application_id", name="uq_application_access_user_app"),)

    id = Column(Integer, primary_key=True)
    user_id = Column(Integer, ForeignKey("users.id"), nullable=False, index=True)
    application_id = Column(Integer, ForeignKey("applications.id"), nullable=False, index=True)
    # no_access rows are retained so the administrator can manage a complete matrix
    role = Column(String(20), nullable=False, default="none")  # none | user | admin

    user = relationship("User", back_populates="application_access")
    application = relationship("Application", back_populates="access")


class StorePurchaseItem(Base):
    """Inventory belongs to Store Purchase only; it is deliberately separate
    from the legacy Marketing inventory table."""
    __tablename__ = "store_purchase_items"
    id = Column(Integer, primary_key=True)
    # A group is not a unique material by itself: one group can contain many
    # different item names (for example, Round Black / 42mm and / 63mm).
    name = Column(String(300), nullable=False, index=True)
    quantity = Column(Float, nullable=False, default=0)
    reorder_level = Column(Float, nullable=False, default=0)
    vendor_name = Column(String(200), nullable=True)
    reference_no = Column(String(100), nullable=True)
    receipt_date = Column(Date, nullable=True)
    stock_item = Column(Text, nullable=True)
    uom = Column(String(50), nullable=False, default="Nos")
    location = Column(String(150), nullable=True)
    required_for = Column(String(200), nullable=True)
    rate = Column(Float, nullable=False, default=0)
    previous_quantity = Column(Float, nullable=False, default=0)
    current_month_quantity = Column(Float, nullable=False, default=0)
    total_received_quantity = Column(Float, nullable=False, default=0)
    issued_quantity = Column(Float, nullable=False, default=0)
    status = Column(String(30), nullable=False, default="In Stock")
    out_of_stock_limit = Column(Float, nullable=False, default=0.0)
    month_key = Column(String(7), nullable=True)
    created_at = Column(DateTime, server_default=func.now())
    updated_at = Column(DateTime, server_default=func.now(), onupdate=func.now())
    transactions = relationship("StorePurchaseStockTransaction", back_populates="item", cascade="all, delete-orphan", order_by="StorePurchaseStockTransaction.transaction_date.desc()")
    stock_items = relationship("StorePurchaseStockItem", back_populates="material", cascade="all, delete-orphan", order_by="StorePurchaseStockItem.name")


class StorePurchaseStockItem(Base):
    """Named stock variants belonging to one material master (one material
    can therefore carry any number of stock items)."""
    __tablename__ = "store_purchase_stock_items"
    __table_args__ = (UniqueConstraint("material_id", "name", name="uq_store_material_stock_item"),)
    id = Column(Integer, primary_key=True)
    material_id = Column(Integer, ForeignKey("store_purchase_items.id"), nullable=False, index=True)
    name = Column(String(150), nullable=False)
    uom = Column(String(50), nullable=False, default="Nos")
    location = Column(String(150), nullable=True)
    vendor_name = Column(String(200), nullable=True)
    rate = Column(Float, nullable=False, default=0)
    total_received_quantity = Column(Float, nullable=False, default=0)
    issued_quantity = Column(Float, nullable=False, default=0)
    available_quantity = Column(Float, nullable=False, default=0)
    created_at = Column(DateTime, server_default=func.now())
    updated_at = Column(DateTime, server_default=func.now(), onupdate=func.now())
    material = relationship("StorePurchaseItem", back_populates="stock_items")


class StorePurchaseStockTransaction(Base):
    """Immutable receipt/issue ledger: item quantity is the current balance."""
    __tablename__ = "store_purchase_stock_transactions"
    id = Column(Integer, primary_key=True)
    item_id = Column(Integer, ForeignKey("store_purchase_items.id"), nullable=False, index=True)
    transaction_type = Column(String(20), nullable=False)  # RECEIPT | ISSUE
    quantity = Column(Float, nullable=False)
    rate = Column(Float, nullable=False, default=0)
    amount = Column(Float, nullable=False, default=0)
    transaction_date = Column(Date, nullable=False)
    vendor_name = Column(String(200), nullable=True)
    reference_no = Column(String(100), nullable=True)
    required_for = Column(String(200), nullable=True)
    issued_to = Column(String(200), nullable=True)
    location = Column(String(150), nullable=True)
    remarks = Column(Text, nullable=True)
    manual_meter_quantity = Column(Float, nullable=True)
    original_quantity = Column(Float, nullable=True)
    original_uom = Column(String(50), nullable=True)
    receipt_line_id = Column(Integer, ForeignKey("store_purchase_material_receipt_lines.id"), nullable=True, unique=True, index=True)
    created_at = Column(DateTime, server_default=func.now())
    created_by = Column(String(100), nullable=True)
    item = relationship("StorePurchaseItem", back_populates="transactions")


class StorePurchaseStockTransfer(Base):
    """Store-to-store movement. It does not alter total company stock."""
    __tablename__ = "store_purchase_stock_transfers"
    id = Column(Integer, primary_key=True)
    item_id = Column(Integer, ForeignKey("store_purchase_items.id"), nullable=False, index=True)
    quantity = Column(Float, nullable=False)
    from_location = Column(String(150), nullable=False)
    to_location = Column(String(150), nullable=False)
    transfer_date = Column(Date, nullable=False)
    required_for = Column(String(200), nullable=True)
    remarks = Column(Text, nullable=True)
    created_at = Column(DateTime, server_default=func.now())
    created_by = Column(String(100), nullable=True)
    item = relationship("StorePurchaseItem")


class StorePurchaseOrder(Base):
    __tablename__ = "store_purchase_orders"
    id = Column(Integer, primary_key=True)
    order_number = Column(String(100), nullable=False, index=True)
    supplier = Column(String(200), nullable=False)
    item_name = Column(Text, nullable=False)
    quantity = Column(Float, nullable=False, default=0)
    unit_price = Column(Float, nullable=False, default=0)
    status = Column(String(30), nullable=False, default="Pending Approval")
    po_type = Column(String(30), nullable=False, default="Regular Vendor PO", server_default="Regular Vendor PO")
    created_at = Column(DateTime, server_default=func.now())
    created_by = Column(String(100), nullable=True)
    created_by_user_id = Column(Integer, ForeignKey("users.id"), nullable=True)
    approval_cycle = Column(Integer, nullable=False, default=1, server_default="1")
    company = Column(String(100), nullable=False, default="RE-Bar Couplers India Private Limited", server_default="RE-Bar Couplers India Private Limited")
    short_closed = Column(Boolean, default=False, nullable=False, server_default="0")
    short_closed_at = Column(DateTime, nullable=True)
    short_closed_by = Column(String(100), nullable=True)
    short_closed_reason = Column(Text, nullable=True)

    # Soft-delete fields
    is_deleted = Column(Boolean, default=False, nullable=False, server_default="0")
    deleted_at = Column(DateTime, nullable=True)
    deleted_by = Column(String(100), nullable=True)
    permanent_delete_at = Column(DateTime, nullable=True)

    details = relationship("StorePurchaseOrderDetail", back_populates="order", uselist=False, cascade="all, delete-orphan")
    line_items = relationship("StorePurchaseOrderLine", back_populates="order", cascade="all, delete-orphan", order_by="StorePurchaseOrderLine.line_number")
    material_receipts = relationship("StorePurchaseMaterialReceipt", back_populates="order", cascade="all, delete-orphan")
    activities = relationship("StorePurchaseOrderActivity", back_populates="order", cascade="all, delete-orphan", order_by="StorePurchaseOrderActivity.created_at.desc()")
    approvals = relationship("StorePurchaseOrderApproval", back_populates="order", cascade="all, delete-orphan", order_by="StorePurchaseOrderApproval.level_order, StorePurchaseOrderApproval.id")
    notifications = relationship("StorePONotification", back_populates="order", cascade="all, delete-orphan")


class POApprovalLevel(Base):
    """Super-admin configured, amount-based Store PO approval rule."""
    __tablename__ = "po_approval_levels"
    id = Column(Integer, primary_key=True)
    company = Column(String(30), nullable=False, default="rebar", server_default="rebar", index=True)
    name = Column(String(100), nullable=False)
    min_amount = Column(Float, nullable=False, default=0)
    max_amount = Column(Float, nullable=True)  # NULL means no upper limit
    approval_rule = Column(String(10), nullable=False, default="any")  # any | all
    is_enabled = Column(Boolean, nullable=False, default=True)
    created_at = Column(DateTime, server_default=func.now())
    # Signature configuration for this amount slab
    checked_by_user_id = Column(Integer, ForeignKey("users.id"), nullable=True)
    checked_by_signature_url = Column(String(500), nullable=True)
    approved_by_user_id = Column(Integer, ForeignKey("users.id"), nullable=True)
    approved_by_signature_url = Column(String(500), nullable=True)
    approvers = relationship("POApprovalLevelApprover", back_populates="level", cascade="all, delete-orphan")
    checked_by_user = relationship("User", foreign_keys="[POApprovalLevel.checked_by_user_id]", uselist=False)
    approved_by_user = relationship("User", foreign_keys="[POApprovalLevel.approved_by_user_id]", uselist=False)


class POApprovalLevelApprover(Base):
    __tablename__ = "po_approval_level_approvers"
    __table_args__ = (UniqueConstraint("level_id", "user_id", name="uq_po_level_approver"),)
    id = Column(Integer, primary_key=True)
    level_id = Column(Integer, ForeignKey("po_approval_levels.id"), nullable=False, index=True)
    user_id = Column(Integer, ForeignKey("users.id"), nullable=False, index=True)
    level = relationship("POApprovalLevel", back_populates="approvers")
    user = relationship("User")


class POApproverPermission(Base):
    """Separate from application access: this is the explicit approval authority."""
    __tablename__ = "po_approver_permissions"
    __table_args__ = (UniqueConstraint("user_id", name="uq_po_approver_permission"),)
    id = Column(Integer, primary_key=True)
    user_id = Column(Integer, ForeignKey("users.id"), nullable=False, index=True)
    max_approval_amount = Column(Float, nullable=True)  # NULL means unlimited
    is_enabled = Column(Boolean, nullable=False, default=True)
    user = relationship("User")


class POPreparedByConfig(Base):
    """Legacy singleton — kept for backward compat, superseded by POPreparedBySignature."""
    __tablename__ = "po_prepared_by_config"
    id = Column(Integer, primary_key=True)
    user_id = Column(Integer, ForeignKey("users.id"), nullable=True)
    user_name = Column(String(100), nullable=True)
    signature_url = Column(String(500), nullable=True)
    updated_at = Column(DateTime, server_default=func.now(), onupdate=func.now())
    updated_by = Column(String(100), nullable=True)
    user = relationship("User")


class POPreparedBySignature(Base):
    """One row per Prepared-By person — supports multiple signatories on the PO."""
    __tablename__ = "po_prepared_by_signatures"
    __table_args__ = (UniqueConstraint("company", "user_id", name="uq_po_prepared_by_company_user"),)
    id = Column(Integer, primary_key=True, autoincrement=True)
    company = Column(String(30), nullable=False, default="rebar", server_default="rebar", index=True)
    user_id = Column(Integer, ForeignKey("users.id"), nullable=False, index=True)
    user_name = Column(String(100), nullable=True)   # cached for display
    signature_url = Column(String(500), nullable=True)
    display_order = Column(Integer, nullable=False, default=0)
    added_by = Column(String(100), nullable=True)
    updated_at = Column(DateTime, server_default=func.now(), onupdate=func.now())
    user = relationship("User")


class StorePOSequenceConfig(Base):
    """Super-admin configured PO starting sequence and prefix per company."""
    __tablename__ = "store_po_sequence_config"
    id = Column(Integer, primary_key=True)
    company = Column(String(150), unique=True, nullable=False, index=True)
    prefix = Column(String(50), default="STR/0199/")
    next_number = Column(Integer, nullable=False, default=1)
    updated_by = Column(String(100), nullable=True)
    updated_at = Column(DateTime, server_default=func.now(), onupdate=func.now())


class StoreGroupUnitConversionConfig(Base):
    """Super-admin configured group-wise manual unit conversion (e.g. Kg to Meter in Materials Received)."""
    __tablename__ = "store_group_unit_conversion_configs"
    id = Column(Integer, primary_key=True)
    group_name = Column(String(200), unique=True, nullable=False, index=True)
    is_enabled = Column(Boolean, nullable=False, default=False)
    conversion_unit = Column(String(50), nullable=False, default="Meter")
    updated_by = Column(String(100), nullable=True)
    created_at = Column(DateTime, server_default=func.now())
    updated_at = Column(DateTime, server_default=func.now(), onupdate=func.now())


class StorePurchaseOrderApproval(Base):
    """A snapshot of one assigned approver for a PO; never rewritten as settings change."""
    __tablename__ = "store_purchase_order_approvals"
    id = Column(Integer, primary_key=True)
    order_id = Column(Integer, ForeignKey("store_purchase_orders.id"), nullable=False, index=True)
    level_id = Column(Integer, ForeignKey("po_approval_levels.id"), nullable=False)
    level_name = Column(String(100), nullable=False)
    level_order = Column(Integer, nullable=False, default=1)
    approval_rule = Column(String(10), nullable=False, default="any")
    approver_id = Column(Integer, ForeignKey("users.id"), nullable=False, index=True)
    approver_name = Column(String(100), nullable=True)
    action = Column(String(20), nullable=False, default="Pending")
    action_at = Column(DateTime, nullable=True)
    rejection_reason = Column(Text, nullable=True)
    remarks = Column(Text, nullable=True)
    workflow_role = Column(String(30), nullable=False, default="approver")
    signature_url = Column(String(500), nullable=True)
    next_approver_id = Column(Integer, ForeignKey("users.id"), nullable=True)
    next_approver_name = Column(String(100), nullable=True)
    next_signature_url = Column(String(500), nullable=True)
    approval_cycle = Column(Integer, nullable=False, default=1, server_default="1")
    order = relationship("StorePurchaseOrder", back_populates="approvals")
    approver = relationship("User", foreign_keys=[approver_id])


class StorePurchaseOrderActivity(Base):
    """Immutable audit trail for Store Purchase Orders."""
    __tablename__ = "store_purchase_order_activities"

    id = Column(Integer, primary_key=True)
    order_id = Column(Integer, ForeignKey("store_purchase_orders.id"), nullable=False, index=True)
    action = Column(String(50), nullable=False)
    details = Column(String(500), nullable=True)
    performed_by = Column(String(100), nullable=True)
    created_at = Column(DateTime, server_default=func.now())

    order = relationship("StorePurchaseOrder", back_populates="activities")



class StorePONotification(Base):
    """Persistent per-user PO event notifications (rejections, approvals)."""
    __tablename__ = "store_po_notifications"

    id = Column(Integer, primary_key=True)
    user_id = Column(Integer, ForeignKey("users.id"), nullable=False, index=True)
    order_id = Column(Integer, ForeignKey("store_purchase_orders.id"), nullable=True, index=True)
    title = Column(String(200), nullable=False)
    message = Column(String(1000), nullable=False)
    is_read = Column(Boolean, default=False, nullable=False)
    created_at = Column(DateTime, server_default=func.now())

    user = relationship("User")
    order = relationship("StorePurchaseOrder", back_populates="notifications")

class StorePurchaseOrderDetail(Base):
    """Vendor-facing PO header, totals and terms.  Kept Store-only so it
    cannot overlap the existing Marketing purchase-order records."""
    __tablename__ = "store_purchase_order_details"

    id = Column(Integer, primary_key=True)
    order_id = Column(Integer, ForeignKey("store_purchase_orders.id"), nullable=False, unique=True, index=True)
    vendor_code = Column(String(100), nullable=True)
    vendor_address = Column(Text, nullable=True)
    vendor_contact = Column(String(200), nullable=True)
    vendor_gst = Column(String(50), nullable=True)
    po_date = Column(Date, nullable=True)
    reference = Column(String(300), nullable=True)
    delivery_address = Column(Text, nullable=True)
    gst_rate = Column(Float, nullable=False, default=18)
    subtotal = Column(Float, nullable=False, default=0)
    gst_amount = Column(Float, nullable=False, default=0)
    round_off = Column(Float, nullable=False, default=0)
    freight_charges = Column(Float, nullable=False, default=0, server_default="0")
    freight_gst_type = Column(String(20), nullable=False, default="With GST", server_default="With GST")
    grand_total = Column(Float, nullable=False, default=0)
    price_basis = Column(String(300), nullable=True)
    packing_terms = Column(String(300), nullable=True)
    freight_terms = Column(String(300), nullable=True)
    insurance_terms = Column(String(300), nullable=True)
    delivery_terms = Column(Text, nullable=True)
    inspection_terms = Column(String(300), nullable=True)
    warranty_terms = Column(String(300), nullable=True)
    payment_terms = Column(String(300), nullable=True)
    quantity_variance = Column(String(300), nullable=True)
    notes = Column(Text, nullable=True)
    remark_1 = Column(Text, nullable=True)
    remark_2 = Column(Text, nullable=True)

    order = relationship("StorePurchaseOrder", back_populates="details")


class StorePurchaseOrderLine(Base):
    __tablename__ = "store_purchase_order_lines"

    id = Column(Integer, primary_key=True)
    order_id = Column(Integer, ForeignKey("store_purchase_orders.id"), nullable=False, index=True)
    line_number = Column(Integer, nullable=False)
    item_description = Column(Text, nullable=False)
    quantity = Column(Float, nullable=False, default=0)
    uom = Column(String(50), nullable=False, default="Nos")
    unit_rate = Column(Float, nullable=False, default=0)
    amount = Column(Float, nullable=False, default=0)
    gst_rate = Column(Float, nullable=False, default=0, server_default="0")
    gst_amount = Column(Float, nullable=False, default=0, server_default="0")
    total_amount = Column(Float, nullable=False, default=0, server_default="0")

    order = relationship("StorePurchaseOrder", back_populates="line_items")


class StorePurchaseMaterialReceipt(Base):
    """Goods received record that posts its accepted quantities to Inventory."""
    __tablename__ = "store_purchase_material_receipts"

    id = Column(Integer, primary_key=True)
    order_id = Column(Integer, ForeignKey("store_purchase_orders.id"), nullable=True, index=True)
    is_cash_purchase = Column(Boolean, default=False, nullable=False, server_default="0")
    cash_purchase_number = Column(String(50), nullable=True, index=True)
    invoice_date = Column(Date, nullable=False)
    invoice_number = Column(String(150), nullable=False)
    challan_number = Column(String(150), nullable=True)
    vendor_gst = Column(String(50), nullable=True)
    freight_charge = Column(Float, nullable=False, default=0)
    bill_file_url = Column(String(500), nullable=True)
    vendor_name = Column(String(200), nullable=False)
    reference = Column(String(300), nullable=True)
    vendor_code = Column(String(100), nullable=True)
    remarks = Column(Text, nullable=True)
    created_at = Column(DateTime, server_default=func.now())
    created_by = Column(String(100), nullable=True)
    updated_at = Column(DateTime, nullable=True)
    updated_by = Column(String(100), nullable=True)
    payment_status = Column(String(30), nullable=False, default="Unpaid")
    amount_paid = Column(Float, nullable=True, default=0)
    payment_date = Column(Date, nullable=True)
    payment_reference = Column(String(200), nullable=True)
    payment_due_date = Column(Date, nullable=True)
    payment_terms = Column(String(150), nullable=True)
    payment_responsibility_status = Column(String(40), nullable=True)
    payment_done_by = Column(String(150), nullable=True)
    payment_responsible_person = Column(String(150), nullable=True)

    # Soft-delete fields
    is_deleted = Column(Boolean, default=False, nullable=False, server_default="0")
    deleted_at = Column(DateTime, nullable=True)
    deleted_by = Column(String(100), nullable=True)
    permanent_delete_at = Column(DateTime, nullable=True)

    order = relationship("StorePurchaseOrder", back_populates="material_receipts")
    lines = relationship("StorePurchaseMaterialReceiptLine", back_populates="receipt", cascade="all, delete-orphan", order_by="StorePurchaseMaterialReceiptLine.line_number")


class StorePurchaseMaterialReceiptLine(Base):
    __tablename__ = "store_purchase_material_receipt_lines"

    id = Column(Integer, primary_key=True)
    receipt_id = Column(Integer, ForeignKey("store_purchase_material_receipts.id"), nullable=False, index=True)
    line_number = Column(Integer, nullable=False)
    inventory_item_id = Column(Integer, nullable=True)
    item_description = Column(Text, nullable=False)
    ordered_quantity = Column(Float, nullable=False, default=0)
    received_quantity = Column(Float, nullable=False, default=0)
    variance_quantity = Column(Float, nullable=True, default=None)
    uom = Column(String(50), nullable=False, default="Nos")
    unit_rate = Column(Float, nullable=False, default=0)
    amount = Column(Float, nullable=False, default=0)
    gst_rate = Column(Float, nullable=False, default=0)
    gst_amount = Column(Float, nullable=False, default=0)
    freight_amount = Column(Float, nullable=False, default=0)
    line_total = Column(Float, nullable=False, default=0)
    manual_meter_quantity = Column(Float, nullable=True)
    is_meter_entry = Column(Boolean, default=False, nullable=False, server_default="0")

    receipt = relationship("StorePurchaseMaterialReceipt", back_populates="lines")


class StoreWorkOrder(Base):
    """Store Work Order (e.g., Hydra Work Order) with independent approval workflow."""
    __tablename__ = "store_work_orders"

    id = Column(Integer, primary_key=True)
    order_number = Column(String(100), nullable=False, index=True)
    title = Column(String(200), nullable=False, default="HYDRA WORK ORDER", server_default="HYDRA WORK ORDER")
    company = Column(String(100), nullable=False, default="RE-Bar Couplers India Private Limited", server_default="RE-Bar Couplers India Private Limited")
    wo_date = Column(Date, nullable=True)

    # 1. Vendor Details
    vendor_name = Column(String(200), nullable=False)
    vendor_contact = Column(String(200), nullable=True)
    vendor_address = Column(Text, nullable=True)
    vendor_gst = Column(String(50), nullable=True)
    quotation_ref = Column(String(200), nullable=True)

    # 2. Hydra / Machine & Work Details
    hydra_capacity = Column(String(150), nullable=True)
    vehicle_reg_no = Column(String(150), nullable=True)
    operator_name = Column(String(200), nullable=True)
    scope = Column(Text, nullable=True)
    work_location = Column(Text, nullable=True)
    work_start_date = Column(Date, nullable=True)
    completion_date = Column(Date, nullable=True)
    completion_periods = Column(String(200), nullable=True)
    payment_terms = Column(String(300), nullable=True)

    # 3. Totals
    basic_amount = Column(Float, nullable=False, default=0)
    gst_rate = Column(Float, nullable=False, default=0)
    gst_amount = Column(Float, nullable=False, default=0)
    freight_charges = Column(Float, nullable=False, default=0, server_default="0")
    total_amount = Column(Float, nullable=False, default=0)

    # 4. Terms & Conditions (JSON list of strings)
    terms_conditions = Column(Text, nullable=True)

    status = Column(String(30), nullable=False, default="Pending Approval")
    approval_cycle = Column(Integer, nullable=False, default=1, server_default="1")
    short_closed = Column(Boolean, default=False, nullable=False, server_default="0")
    short_closed_at = Column(DateTime, nullable=True)
    short_closed_by = Column(String(100), nullable=True)
    short_closed_reason = Column(Text, nullable=True)
    bill_file_url = Column(String(500), nullable=True)
    created_at = Column(DateTime, server_default=func.now())
    created_by = Column(String(100), nullable=True)
    created_by_user_id = Column(Integer, ForeignKey("users.id"), nullable=True)

    # Soft-delete fields
    is_deleted = Column(Boolean, default=False, nullable=False, server_default="0")
    deleted_at = Column(DateTime, nullable=True)
    deleted_by = Column(String(100), nullable=True)
    permanent_delete_at = Column(DateTime, nullable=True)

    line_items = relationship("StoreWorkOrderLine", back_populates="work_order", cascade="all, delete-orphan", order_by="StoreWorkOrderLine.line_number")
    approvals = relationship("StoreWorkOrderApproval", back_populates="work_order", cascade="all, delete-orphan", order_by="StoreWorkOrderApproval.level_order, StoreWorkOrderApproval.id")
    activities = relationship("StoreWorkOrderActivity", back_populates="work_order", cascade="all, delete-orphan", order_by="StoreWorkOrderActivity.created_at.desc()")


class StoreWorkOrderLine(Base):
    __tablename__ = "store_work_order_lines"

    id = Column(Integer, primary_key=True)
    work_order_id = Column(Integer, ForeignKey("store_work_orders.id"), nullable=False, index=True)
    line_number = Column(Integer, nullable=False)
    description = Column(String(500), nullable=False)
    quantity = Column(Float, nullable=True)
    rate = Column(Float, nullable=True)
    amount = Column(Float, nullable=False, default=0)
    gst_rate = Column(Float, nullable=False, default=0, server_default="0")
    gst_amount = Column(Float, nullable=False, default=0, server_default="0")
    total_amount = Column(Float, nullable=False, default=0, server_default="0")

    work_order = relationship("StoreWorkOrder", back_populates="line_items")


class WOApprovalLevel(Base):
    """Super-admin configured, amount-based Store Work Order approval rule (separate from PO)."""
    __tablename__ = "wo_approval_levels"

    id = Column(Integer, primary_key=True)
    name = Column(String(100), nullable=False)
    min_amount = Column(Float, nullable=False, default=0)
    max_amount = Column(Float, nullable=True)
    approval_rule = Column(String(10), nullable=False, default="any")
    is_enabled = Column(Boolean, nullable=False, default=True)
    created_at = Column(DateTime, server_default=func.now())
    checked_by_user_id = Column(Integer, ForeignKey("users.id"), nullable=True)
    checked_by_signature_url = Column(String(500), nullable=True)
    approved_by_user_id = Column(Integer, ForeignKey("users.id"), nullable=True)
    approved_by_signature_url = Column(String(500), nullable=True)

    approvers = relationship("WOApprovalLevelApprover", back_populates="level", cascade="all, delete-orphan")
    checked_by_user = relationship("User", foreign_keys="[WOApprovalLevel.checked_by_user_id]", uselist=False)
    approved_by_user = relationship("User", foreign_keys="[WOApprovalLevel.approved_by_user_id]", uselist=False)


class WOApprovalLevelApprover(Base):
    __tablename__ = "wo_approval_level_approvers"
    __table_args__ = (UniqueConstraint("level_id", "user_id", name="uq_wo_level_approver"),)

    id = Column(Integer, primary_key=True)
    level_id = Column(Integer, ForeignKey("wo_approval_levels.id"), nullable=False, index=True)
    user_id = Column(Integer, ForeignKey("users.id"), nullable=False, index=True)

    level = relationship("WOApprovalLevel", back_populates="approvers")
    user = relationship("User")


class WOPreparedBySignature(Base):
    """Prepared-By signatories for Store Work Orders."""
    __tablename__ = "wo_prepared_by_signatures"

    id = Column(Integer, primary_key=True, autoincrement=True)
    user_id = Column(Integer, ForeignKey("users.id"), nullable=False, unique=True)
    user_name = Column(String(100), nullable=True)
    signature_url = Column(String(500), nullable=True)
    display_order = Column(Integer, nullable=False, default=0)
    added_by = Column(String(100), nullable=True)
    updated_at = Column(DateTime, server_default=func.now(), onupdate=func.now())

    user = relationship("User")


class StoreWOSequenceConfig(Base):
    """Super-admin configured Work Order starting sequence and prefix per company."""
    __tablename__ = "store_wo_sequence_config"

    id = Column(Integer, primary_key=True)
    company = Column(String(150), unique=True, nullable=False, index=True)
    prefix = Column(String(50), default="")
    next_number = Column(Integer, nullable=False, default=1)
    updated_by = Column(String(100), nullable=True)
    updated_at = Column(DateTime, server_default=func.now(), onupdate=func.now())


class StoreWorkOrderApproval(Base):
    """Snapshot of assigned approver for a Store Work Order."""
    __tablename__ = "store_work_order_approvals"

    id = Column(Integer, primary_key=True)
    work_order_id = Column(Integer, ForeignKey("store_work_orders.id"), nullable=False, index=True)
    level_id = Column(Integer, ForeignKey("wo_approval_levels.id"), nullable=False)
    level_name = Column(String(100), nullable=False)
    level_order = Column(Integer, nullable=False, default=1)
    approval_rule = Column(String(10), nullable=False, default="any")
    approver_id = Column(Integer, ForeignKey("users.id"), nullable=False, index=True)
    approver_name = Column(String(100), nullable=True)
    action = Column(String(20), nullable=False, default="Pending")
    action_at = Column(DateTime, nullable=True)
    rejection_reason = Column(Text, nullable=True)
    remarks = Column(Text, nullable=True)
    workflow_role = Column(String(30), nullable=False, default="approver")
    signature_url = Column(String(500), nullable=True)
    next_approver_id = Column(Integer, ForeignKey("users.id"), nullable=True)
    next_approver_name = Column(String(100), nullable=True)
    next_signature_url = Column(String(500), nullable=True)
    approval_cycle = Column(Integer, nullable=False, default=1, server_default="1")

    work_order = relationship("StoreWorkOrder", back_populates="approvals")
    approver = relationship("User", foreign_keys=[approver_id])


class StoreWorkOrderActivity(Base):
    """Audit trail for Store Work Orders."""
    __tablename__ = "store_work_order_activities"

    id = Column(Integer, primary_key=True)
    work_order_id = Column(Integer, ForeignKey("store_work_orders.id"), nullable=False, index=True)
    action = Column(String(50), nullable=False)
    details = Column(String(500), nullable=True)
    performed_by = Column(String(100), nullable=True)
    created_at = Column(DateTime, server_default=func.now())

    work_order = relationship("StoreWorkOrder", back_populates="activities")


class ItemMasterItem(Base):
    __tablename__ = "item_master"

    id = Column(Integer, primary_key=True, index=True)
    name = Column(String(300), nullable=False, unique=True, index=True)
    created_at = Column(DateTime, server_default=func.now())
    created_by = Column(String(100), nullable=True)
    updated_at = Column(DateTime, nullable=True)
    updated_by = Column(String(100), nullable=True)

    sizes = relationship("ItemMasterSize", back_populates="item", cascade="all, delete-orphan", order_by="ItemMasterSize.id")


class ItemMasterSize(Base):
    __tablename__ = "item_master_sizes"

    id = Column(Integer, primary_key=True, index=True)
    item_id = Column(Integer, ForeignKey("item_master.id"), nullable=False)
    size = Column(Text, nullable=False)
    created_at = Column(DateTime, server_default=func.now())
    created_by = Column(String(100), nullable=True)

    item = relationship("ItemMasterItem", back_populates="sizes")


class StorePOItemMasterItem(Base):
    """Item master used only by Store Purchase Orders, never by Marketing POs."""
    __tablename__ = "store_po_item_master"

    id = Column(Integer, primary_key=True, index=True)
    name = Column(String(300), nullable=False, unique=True, index=True)
    uom = Column(String(50), nullable=True)
    created_at = Column(DateTime, server_default=func.now())
    created_by = Column(String(100), nullable=True)
    updated_at = Column(DateTime, nullable=True)
    updated_by = Column(String(100), nullable=True)

    sizes = relationship("StorePOItemMasterSize", back_populates="item", cascade="all, delete-orphan", order_by="StorePOItemMasterSize.id")


class StorePOItemMasterSize(Base):
    __tablename__ = "store_po_item_master_sizes"

    id = Column(Integer, primary_key=True, index=True)
    item_id = Column(Integer, ForeignKey("store_po_item_master.id"), nullable=False)
    size = Column(Text, nullable=False)
    uom = Column(String(50), nullable=True)
    created_at = Column(DateTime, server_default=func.now())
    created_by = Column(String(100), nullable=True)

    item = relationship("StorePOItemMasterItem", back_populates="sizes")


class WOItemMasterItem(Base):
    __tablename__ = "wo_item_master"

    id = Column(Integer, primary_key=True, index=True)
    name = Column(String(300), nullable=False, unique=True, index=True)
    created_at = Column(DateTime, server_default=func.now())
    created_by = Column(String(100), nullable=True)
    updated_at = Column(DateTime, nullable=True)
    updated_by = Column(String(100), nullable=True)

    sizes = relationship("WOItemMasterSize", back_populates="item", cascade="all, delete-orphan", order_by="WOItemMasterSize.id")


class WOItemMasterSize(Base):
    __tablename__ = "wo_item_master_sizes"

    id = Column(Integer, primary_key=True, index=True)
    item_id = Column(Integer, ForeignKey("wo_item_master.id"), nullable=False)
    size = Column(String(50), nullable=False)
    created_at = Column(DateTime, server_default=func.now())
    created_by = Column(String(100), nullable=True)

    item = relationship("WOItemMasterItem", back_populates="sizes")


class UOMOption(Base):
    __tablename__ = "uom_options"

    id = Column(Integer, primary_key=True, index=True)
    name = Column(String(100), nullable=False, unique=True, index=True)
    created_at = Column(DateTime, server_default=func.now())
    created_by = Column(String(100), nullable=True)
    updated_at = Column(DateTime, nullable=True)
    updated_by = Column(String(100), nullable=True)


class StoreUOMOption(Base):
    """UOM choices maintained exclusively for Store Purchase Orders."""
    __tablename__ = "store_uom_options"

    id = Column(Integer, primary_key=True, index=True)
    name = Column(String(100), nullable=False, unique=True, index=True)
    created_at = Column(DateTime, server_default=func.now())
    created_by = Column(String(100), nullable=True)
    updated_at = Column(DateTime, nullable=True)
    updated_by = Column(String(100), nullable=True)


class Client(Base):
    __tablename__ = "clients"

    id = Column(Integer, primary_key=True, index=True)
    name = Column(String(200), nullable=False, index=True)
    location = Column(String(100), nullable=False)
    created_at = Column(DateTime, server_default=func.now())

    purchase_orders = relationship("PurchaseOrder", back_populates="client_rel")
    records = relationship("Record", back_populates="client_rel")
    projects = relationship("Project", back_populates="client_rel", cascade="all, delete-orphan")
    work_orders = relationship("WorkOrder", back_populates="client_rel")


class Project(Base):
    __tablename__ = "projects"

    id = Column(Integer, primary_key=True, index=True)
    name = Column(String(300), nullable=False, index=True)
    client_id = Column(Integer, ForeignKey("clients.id"), nullable=False)
    created_at = Column(DateTime, server_default=func.now())

    client_rel = relationship("Client", back_populates="projects")
    purchase_orders = relationship("PurchaseOrder", back_populates="project_rel")
    work_orders = relationship("WorkOrder", back_populates="project_rel")


class Product(Base):
    __tablename__ = "products"

    id = Column(Integer, primary_key=True, index=True)
    name = Column(String(300), nullable=False, unique=True, index=True)
    quantity = Column(Integer, default=0, nullable=False)
    status = Column(
        Enum(InventoryStatus),
        default=InventoryStatus.IN_STOCK,
        nullable=False,
    )
    created_at = Column(DateTime, server_default=func.now())
    updated_at = Column(DateTime, server_default=func.now(), onupdate=func.now())


class PurchaseOrder(Base):
    __tablename__ = "purchase_orders"

    id = Column(Integer, primary_key=True, index=True)
    client_name = Column(String(200), nullable=False, index=True)
    client_id = Column(Integer, ForeignKey("clients.id"), nullable=True)
    po_number = Column(String(100), nullable=False, unique=True, index=True)
    item = Column(String(300), nullable=True, default="")
    uom = Column(String(50), nullable=False, default="Nos")
    project = Column(String(300), nullable=True)
    project_id = Column(Integer, ForeignKey("projects.id"), nullable=True)
    location = Column(String(100), nullable=True)
    total_quantity = Column(Float, nullable=False, default=0)
    delivered_quantity = Column(Float, nullable=False, default=0)
    unit_price = Column(Float, nullable=False, default=0)
    gst = Column(String(20), nullable=True, default="18")
    freight = Column(Float, nullable=False, default=0)
    freight_gst_type = Column(String(20), nullable=False, default="Without GST")
    payment_terms = Column(String(100), nullable=True)
    po_date = Column(DateTime, nullable=True)
    validity_date = Column(DateTime, nullable=True)
    ship_to = Column(Text, nullable=True)
    bill_to = Column(Text, nullable=True)
    file_url = Column(String(500), nullable=True)
    remark = Column(Text, nullable=True)
    short_closed = Column(Boolean, default=False, nullable=False)
    short_closed_at = Column(DateTime, nullable=True)
    short_closed_by = Column(String(100), nullable=True)
    short_closed_remark = Column(Text, nullable=True)
    created_at = Column(DateTime, server_default=func.now())
    created_by = Column(String(100), nullable=True)
    last_opened_at = Column(DateTime, nullable=True)
    last_opened_by = Column(String(100), nullable=True)
    last_updated_at = Column(DateTime, nullable=True)
    last_updated_by = Column(String(100), nullable=True)

    # Soft-delete fields
    is_deleted = Column(Boolean, default=False, nullable=False, server_default="0")
    deleted_at = Column(DateTime, nullable=True)
    deleted_by = Column(String(100), nullable=True)
    permanent_delete_at = Column(DateTime, nullable=True)

    client_rel = relationship("Client", back_populates="purchase_orders")
    project_rel = relationship("Project", back_populates="purchase_orders")
    sales = relationship("Sale", back_populates="purchase_order")
    line_items = relationship("POLineItem", back_populates="purchase_order", cascade="all, delete-orphan", order_by="POLineItem.id")

    @property
    def total_qty(self) -> float:
        if self.line_items:
            return sum(li.quantity for li in self.line_items)
        return self.total_quantity  # type: ignore

    @property
    def delivered_qty(self) -> float:
        if self.line_items:
            return sum(li.delivered_quantity for li in self.line_items)
        return self.delivered_quantity  # type: ignore

    @property
    def pending_quantity(self) -> float:
        return round(max(0, self.total_qty - self.delivered_qty), 10)

    @property
    def delivery_status(self) -> str:
        if self.short_closed:
            return "Short Closed"
        d_qty = self.delivered_qty
        t_qty = self.total_qty
        if d_qty <= 0:
            return DeliveryStatus.NOT_DELIVERED
        elif d_qty >= t_qty:
            return DeliveryStatus.DELIVERED
        return DeliveryStatus.PARTIAL
    @property
    def all_dispatches_marked(self) -> bool:
        from sqlalchemy.orm import object_session
        from sqlalchemy import or_, func
        # Sale is defined below, automatically available in globals
        
        # 1. PO must be fully dispatched quantity-wise
        if self.delivery_status != DeliveryStatus.DELIVERED:
            return False
            
        # 2. Find ALL dispatches linked by ID or Number (case-insensitive)
        session = object_session(self)
        po_num_clean = str(self.po_number or "").strip().lower()
        
        if session:
            all_related_sales = session.query(Sale).filter(
                or_(
                    Sale.po_id == self.id,
                    func.lower(func.trim(Sale.po_number)) == po_num_clean
                )
            ).all()
        else:
            all_related_sales = self.sales
            
        # If no sales records exist yet, it's definitely not finished
        if not all_related_sales:
            return False
            
        # 3. Every single dispatch found must be "Delivered" AND have enough challans
        for s in all_related_sales:
            # Check if this sale is marked as Delivered
            if s.delivery_status != "Delivered":
                return False
                
            # COUNT DISPATCH EVENTS: 
            # 1 (initial) + number of "Items Dispatched" activities
            dispatch_count = 1
            if s.activities:
                for act in s.activities:
                    if act.action == "Items Dispatched":
                        dispatch_count += 1
            
            # Check if it has enough valid file URLs (one per dispatch event)
            url = s.delivery_challan_url or ""
            valid_urls = [u for u in url.split(";") if u and u.strip()]
            
            if len(valid_urls) < dispatch_count:
                return False
                
        return True

    @property
    def gst_rate(self) -> float:
        if self.gst is None or str(self.gst).strip() in ("", "0"):
            return 0.0
        if str(self.gst).startswith("₹"):
            return 0.0
        cleaned = str(self.gst).replace("%", "").strip()
        try:
            return float(cleaned)
        except ValueError:
            return 0.0

    @property
    def subtotal(self) -> float:
        if self.line_items:
            return sum(li.quantity * li.unit_price for li in self.line_items)
        return self.total_quantity * self.unit_price  # type: ignore

    @property
    def effective_freight_gst_rate(self) -> float:
        if (self.freight_gst_type or "").strip() != "With GST":
            return 0.0
        if self.gst_rate > 0:
            return self.gst_rate
        if self.line_items:
            for li in self.line_items:
                if li.gst_rate > 0:
                    return li.gst_rate
        return 18.0

    @property
    def freight_gst_amount(self) -> float:
        if (self.freight_gst_type or "").strip() == "With GST" and (self.freight or 0) > 0:
            return (self.freight or 0) * self.effective_freight_gst_rate / 100
        return 0.0

    @property
    def gst_amount(self) -> float:
        base_gst = 0.0
        # If global GST is set on the PO, use it
        if self.gst and str(self.gst).strip() not in ("", "0"):
            if str(self.gst).startswith("₹"):
                cleaned = str(self.gst).replace("₹", "").replace(",", "").strip()
                try:
                    base_gst = float(cleaned)
                except ValueError:
                    base_gst = 0.0
            else:
                base_gst = self.subtotal * self.gst_rate / 100
        elif self.line_items:
            base_gst = sum(li.gst_amount for li in self.line_items)
        else:
            base_gst = self.subtotal * self.gst_rate / 100
        return base_gst + self.freight_gst_amount

    @property
    def grand_total(self) -> float:
        items_freight = sum(li.freight for li in self.line_items) if self.line_items else 0.0
        return self.subtotal + self.gst_amount + self.freight + items_freight  # type: ignore

    @property
    def items_display(self) -> str:
        """Comma-separated item names for display."""
        if self.line_items:
            return ", ".join(li.item for li in self.line_items)
        return self.item or ""  # type: ignore


class POLineItem(Base):
    __tablename__ = "po_line_items"

    id = Column(Integer, primary_key=True, index=True)
    po_id = Column(Integer, ForeignKey("purchase_orders.id"), nullable=False)
    item = Column(String(300), nullable=False)
    quantity = Column(Float, nullable=False, default=0)
    delivered_quantity = Column(Float, nullable=False, default=0)
    uom = Column(String(50), nullable=False, default="Nos")
    unit_price = Column(Float, nullable=False, default=0)
    gst = Column(String(20), nullable=True, default="0")
    freight = Column(Float, nullable=False, default=0)

    @property
    def subtotal(self) -> float:
        return self.quantity * self.unit_price  # type: ignore

    @property
    def gst_rate(self) -> float:
        if self.gst is None or str(self.gst).strip() in ("", "0"):
            return 0.0
        if str(self.gst).startswith("₹"):
            return 0.0
        cleaned = str(self.gst).replace("%", "").strip()
        try:
            return float(cleaned)
        except ValueError:
            return 0.0

    @property
    def gst_amount(self) -> float:
        if self.gst and str(self.gst).startswith("₹"):
            cleaned = str(self.gst).replace("₹", "").replace(",", "").strip()
            try:
                return float(cleaned)
            except ValueError:
                return 0.0
        return self.subtotal * self.gst_rate / 100

    @property
    def grand_total(self) -> float:
        return self.subtotal + self.gst_amount + self.freight  # type: ignore

    purchase_order = relationship("PurchaseOrder", back_populates="line_items")


class Sale(Base):
    __tablename__ = "sales"

    id = Column(Integer, primary_key=True, index=True)
    po_id = Column(Integer, ForeignKey("purchase_orders.id"), nullable=False)
    po_number = Column(String(100), nullable=False, index=True)
    invoice_number = Column(String(50), nullable=True, unique=True, index=True)
    invoice_date = Column(Date, nullable=True)
    client_name = Column(String(200), nullable=False, index=True)
    project = Column(String(300), nullable=True)
    
    # Financials (Aggregate)
    subtotal = Column(Numeric(12, 2), nullable=False, default=0)
    gst_amount = Column(Numeric(12, 2), nullable=False, default=0)
    freight = Column(Numeric(12, 2), nullable=False, default=0)
    freight_gst_type = Column(String(20), nullable=False, default="Without GST")
    discounting_charges = Column(Numeric(12, 2), nullable=False, default=0, server_default="0")
    discounting_gst_type = Column(String(20), nullable=False, default="Without GST", server_default="Without GST")
    grand_total = Column(Numeric(12, 2), nullable=False, default=0)
    
    payment_status = Column(
        Enum(PaymentStatus), default=PaymentStatus.PENDING, nullable=False
    )
    payment_note = Column(Text, nullable=True)
    created_at = Column(DateTime, server_default=func.now())
    created_by = Column(String(100), nullable=True)
    updated_at = Column(DateTime, server_default=func.now(), onupdate=func.now())
    updated_by = Column(String(100), nullable=True)
    invoice_url = Column(String(500), nullable=True)
    e_way_bill_url = Column(String(500), nullable=True)
    dispatch_from = Column(Text, nullable=True)
    ship_to = Column(Text, nullable=True)
    bill_to = Column(Text, nullable=True)
    dispatched_through = Column(String(200), nullable=True)
    e_way_bill_no = Column(String(100), nullable=True)
    buyers_order_no = Column(String(100), nullable=True)
    payment_terms = Column(String(200), nullable=True)
    # Delivery tracking
    delivery_status = Column(String(50), nullable=False, default="Not Delivered", server_default="Not Delivered")
    delivery_challan_url = Column(String(500), nullable=True)
    hsn_code = Column(String(50), nullable=True)

    # Soft-delete fields
    is_deleted = Column(Boolean, default=False, nullable=False, server_default="0")
    deleted_at = Column(DateTime, nullable=True)
    deleted_by = Column(String(100), nullable=True)
    permanent_delete_at = Column(DateTime, nullable=True)

    @property
    def invoice_urls(self) -> List[str]:
        return [url for url in (self.invoice_url or "").split(";") if url]

    @property
    def e_way_bill_urls(self) -> List[str]:
        return [url for url in (self.e_way_bill_url or "").split(";") if url]

    @property
    def delivery_challan_urls(self) -> List[str]:
        return [url for url in (self.delivery_challan_url or "").split(";") if url]

    @property
    def effective_freight_gst_rate(self) -> float:
        if (self.freight_gst_type or "").strip() != "With GST":
            return 0.0
        if self.items:
            for item in self.items:
                if (item.gst_rate or 0) > 0:
                    return float(item.gst_rate)
        return 18.0

    @property
    def freight_gst_amount(self) -> float:
        if (self.freight_gst_type or "").strip() == "With GST" and (self.freight or 0) > 0:
            return round(float(self.freight or 0) * self.effective_freight_gst_rate / 100, 2)
        return 0.0

    @property
    def effective_discounting_gst_rate(self) -> float:
        if (self.discounting_gst_type or "").strip() != "With GST":
            return 0.0
        if self.items:
            for item in self.items:
                if (item.gst_rate or 0) > 0:
                    return float(item.gst_rate)
        return 18.0

    @property
    def discounting_gst_amount(self) -> float:
        if (self.discounting_gst_type or "").strip() == "With GST" and (self.discounting_charges or 0) > 0:
            return round(float(self.discounting_charges or 0) * self.effective_discounting_gst_rate / 100, 2)
        return 0.0

    @property
    def items_display(self) -> str:
        if self.items:
            return ", ".join(i.item for i in self.items)
        return ""

    purchase_order = relationship("PurchaseOrder", back_populates="sales")
    items = relationship("SaleItem", back_populates="sale", cascade="all, delete-orphan")
    activities = relationship(
        "SaleActivity", back_populates="sale", cascade="all, delete-orphan"
    )
    dispatches = relationship(
        "SaleDispatch", back_populates="sale", cascade="all, delete-orphan", order_by="SaleDispatch.dispatched_at"
    )

class SaleItem(Base):
    __tablename__ = "sale_items"

    id = Column(Integer, primary_key=True, index=True)
    sale_id = Column(Integer, ForeignKey("sales.id"), nullable=False)
    line_item_id = Column(Integer, ForeignKey("po_line_items.id"), nullable=True)
    
    item = Column(String(300), nullable=False)
    uom = Column(String(50), nullable=False, default="Nos")
    quantity = Column(Float, nullable=False, default=0)
    unit_price = Column(Numeric(12, 2), nullable=False, default=0)
    gst_rate = Column(Float, nullable=False, default=0)

    # Pre-calculated totals for this item
    subtotal = Column(Numeric(12, 2), nullable=False, default=0)
    gst_amount = Column(Numeric(12, 2), nullable=False, default=0)
    total_amount = Column(Numeric(12, 2), nullable=False, default=0)

    sale = relationship("Sale", back_populates="items")


class SaleActivity(Base):
    __tablename__ = "sale_activities"

    id = Column(Integer, primary_key=True, index=True)
    sale_id = Column(Integer, ForeignKey("sales.id"), nullable=False)
    action = Column(String(200), nullable=False)
    note = Column(Text, nullable=True)
    payment_status = Column(String(50), nullable=True)
    at = Column(DateTime, server_default=func.now())
    by = Column(String(100), nullable=True)

    sale = relationship("Sale", back_populates="activities")


class SaleDispatch(Base):
    """One row per actual dispatch event against a Sale/invoice — the initial
    dispatch at sale creation, plus one more per subsequent 'Dispatch More'.
    Lets PO fulfillment history show each dispatch separately (with its own
    date/qty/amount) instead of only one row per invoice."""

    __tablename__ = "sale_dispatches"

    id = Column(Integer, primary_key=True, index=True)
    sale_id = Column(Integer, ForeignKey("sales.id"), nullable=False)
    dispatched_at = Column(DateTime, server_default=func.now())
    quantity = Column(Float, nullable=False, default=0)
    uom = Column(String(50), nullable=False, default="Nos")
    subtotal = Column(Numeric(12, 2), nullable=False, default=0)
    gst_amount = Column(Numeric(12, 2), nullable=False, default=0)
    amount = Column(Numeric(12, 2), nullable=False, default=0)
    invoice_number = Column(String(50), nullable=True)
    e_way_bill_no = Column(String(100), nullable=True)
    by = Column(String(100), nullable=True)

    sale = relationship("Sale", back_populates="dispatches")
    items = relationship("SaleDispatchItem", back_populates="dispatch", cascade="all, delete-orphan")


class SaleDispatchItem(Base):
    """Per-item breakdown of one SaleDispatch — so a dispatch covering two
    items with different units (e.g. one in Meter, one in Nos) shows each
    item's own quantity/uom separately instead of one misleading summed
    total."""

    __tablename__ = "sale_dispatch_items"

    id = Column(Integer, primary_key=True, index=True)
    dispatch_id = Column(Integer, ForeignKey("sale_dispatches.id"), nullable=False)
    item = Column(String(300), nullable=False)
    uom = Column(String(50), nullable=False, default="Nos")
    quantity = Column(Float, nullable=False, default=0)
    subtotal = Column(Numeric(12, 2), nullable=False, default=0)
    gst_amount = Column(Numeric(12, 2), nullable=False, default=0)
    amount = Column(Numeric(12, 2), nullable=False, default=0)

    dispatch = relationship("SaleDispatch", back_populates="items")


class Record(Base):
    """Legacy/dashboard sales record (mirrors frontend mock data shape)."""

    __tablename__ = "records"

    id = Column(Integer, primary_key=True, index=True)
    client_name = Column(String(200), nullable=False, index=True)
    client_id = Column(Integer, ForeignKey("clients.id"), nullable=True)
    product = Column(String(300), nullable=False, index=True)
    price = Column(Float, nullable=False, default=0)
    location = Column(String(100), nullable=True)
    payment_status = Column(
        Enum(PaymentStatus), default=PaymentStatus.PENDING, nullable=False
    )
    delivery_status = Column(
        Enum(DeliveryStatus), default=DeliveryStatus.NOT_DELIVERED, nullable=False
    )
    po_number = Column(String(100), nullable=True)
    invoice_number = Column(String(50), nullable=True)
    date = Column(DateTime, server_default=func.now())
    created_at = Column(DateTime, server_default=func.now())

    client_rel = relationship("Client", back_populates="records")


class SystemLog(Base):
    __tablename__ = "system_logs"

    id = Column(Integer, primary_key=True, index=True)
    action = Column(String(200), nullable=False)
    entity_type = Column(String(100), nullable=False)
    entity_id = Column(Integer, nullable=True)
    entity_name = Column(String(300), nullable=True)
    details = Column(Text, nullable=True)
    changed_fields = Column(Text, nullable=True)
    status = Column(String(50), nullable=True, default="Success")
    user = Column(String(100), nullable=True)
    # Which application workspace produced this log (e.g. "Marketing", "Store")
    workspace = Column(String(50), nullable=True, default="Marketing")
    created_at = Column(DateTime, server_default=func.now())


class WorkOrder(Base):
    __tablename__ = "work_orders"

    id = Column(Integer, primary_key=True, index=True)
    client_name = Column(String(200), nullable=False, index=True)
    client_id = Column(Integer, ForeignKey("clients.id"), nullable=True)
    wo_number = Column(String(100), nullable=False, unique=True, index=True)
    wo_date = Column(DateTime, nullable=True)
    item = Column(String(300), nullable=True, default="")
    uom = Column(String(50), nullable=False, default="Nos")
    project = Column(String(300), nullable=True)
    project_id = Column(Integer, ForeignKey("projects.id"), nullable=True)
    total_quantity = Column(Float, nullable=False, default=0)
    unit_price = Column(Float, nullable=False, default=0)
    gst = Column(String(20), nullable=True, default="0")
    freight = Column(Float, nullable=False, default=0)
    ship_to = Column(Text, nullable=True)
    bill_to = Column(Text, nullable=True)
    file_url = Column(String(500), nullable=True)

    work_description = Column(Text, nullable=True)
    site_location = Column(String(200), nullable=True)
    engineer_name = Column(String(150), nullable=True)
    priority = Column(String(20), nullable=False, default="Medium")
    start_date = Column(DateTime, nullable=True)
    target_completion_date = Column(DateTime, nullable=True)
    remarks = Column(Text, nullable=True)

    status = Column(String(50), nullable=False, default="Pending", server_default="Pending")
    closed_at = Column(DateTime, nullable=True)
    closed_by = Column(String(100), nullable=True)
    closed_remark = Column(Text, nullable=True)

    created_at = Column(DateTime, server_default=func.now())
    created_by = Column(String(100), nullable=True)
    last_opened_at = Column(DateTime, nullable=True)
    last_opened_by = Column(String(100), nullable=True)
    last_updated_at = Column(DateTime, nullable=True)
    last_updated_by = Column(String(100), nullable=True)

    # Soft-delete fields
    is_deleted = Column(Boolean, default=False, nullable=False, server_default="0")
    deleted_at = Column(DateTime, nullable=True)
    deleted_by = Column(String(100), nullable=True)
    permanent_delete_at = Column(DateTime, nullable=True)

    client_rel = relationship("Client", back_populates="work_orders")
    project_rel = relationship("Project", back_populates="work_orders")
    line_items = relationship("WOLineItem", back_populates="work_order", cascade="all, delete-orphan", order_by="WOLineItem.id")
    work_order_sales = relationship("WorkOrderSale", back_populates="work_order")

    @property
    def total_qty(self) -> float:
        if self.line_items:
            return sum(li.quantity for li in self.line_items)
        return self.total_quantity  # type: ignore

    @property
    def completed_qty(self) -> float:
        if self.line_items:
            return sum(li.completed_quantity for li in self.line_items)
        return 0.0

    @property
    def pending_quantity(self) -> float:
        return round(max(0, self.total_qty - self.completed_qty), 10)

    @property
    def gst_rate(self) -> float:
        if self.gst is None or str(self.gst).strip() in ("", "0"):
            return 0.0
        if str(self.gst).startswith("₹"):
            return 0.0
        cleaned = str(self.gst).replace("%", "").strip()
        try:
            return float(cleaned)
        except ValueError:
            return 0.0

    @property
    def subtotal(self) -> float:
        if self.line_items:
            return sum(li.quantity * li.unit_price for li in self.line_items)
        return self.total_quantity * self.unit_price  # type: ignore

    @property
    def gst_amount(self) -> float:
        if self.gst and str(self.gst).strip() not in ("", "0"):
            if str(self.gst).startswith("₹"):
                cleaned = str(self.gst).replace("₹", "").replace(",", "").strip()
                try:
                    return float(cleaned)
                except ValueError:
                    return 0.0
            else:
                return self.subtotal * self.gst_rate / 100
        if self.line_items:
            return sum(li.gst_amount for li in self.line_items)
        return self.subtotal * self.gst_rate / 100

    @property
    def grand_total(self) -> float:
        items_freight = sum(li.freight for li in self.line_items) if self.line_items else 0.0
        return self.subtotal + self.gst_amount + self.freight + items_freight  # type: ignore

    @property
    def items_display(self) -> str:
        if self.line_items:
            return ", ".join(li.item for li in self.line_items)
        return self.item or ""  # type: ignore


class WOLineItem(Base):
    __tablename__ = "wo_line_items"

    id = Column(Integer, primary_key=True, index=True)
    wo_id = Column(Integer, ForeignKey("work_orders.id"), nullable=False)
    item = Column(String(300), nullable=False)
    quantity = Column(Float, nullable=False, default=0)
    completed_quantity = Column(Float, nullable=False, default=0)
    uom = Column(String(50), nullable=False, default="Nos")
    unit_price = Column(Float, nullable=False, default=0)
    gst = Column(String(20), nullable=True, default="0")
    freight = Column(Float, nullable=False, default=0)

    @property
    def subtotal(self) -> float:
        return self.quantity * self.unit_price  # type: ignore

    @property
    def gst_rate(self) -> float:
        if self.gst is None or str(self.gst).strip() in ("", "0"):
            return 0.0
        if str(self.gst).startswith("₹"):
            return 0.0
        cleaned = str(self.gst).replace("%", "").strip()
        try:
            return float(cleaned)
        except ValueError:
            return 0.0

    @property
    def gst_amount(self) -> float:
        if self.gst and str(self.gst).startswith("₹"):
            cleaned = str(self.gst).replace("₹", "").replace(",", "").strip()
            try:
                return float(cleaned)
            except ValueError:
                return 0.0
        return self.subtotal * self.gst_rate / 100

    @property
    def grand_total(self) -> float:
        return self.subtotal + self.gst_amount + self.freight  # type: ignore

    work_order = relationship("WorkOrder", back_populates="line_items")


class WorkOrderSale(Base):
    __tablename__ = "work_order_sales"

    id = Column(Integer, primary_key=True, index=True)
    wo_id = Column(Integer, ForeignKey("work_orders.id"), nullable=False)
    wo_number = Column(String(100), nullable=False, index=True)
    invoice_number = Column(String(50), nullable=True, unique=True, index=True)
    invoice_date = Column(Date, nullable=True)
    client_name = Column(String(200), nullable=False, index=True)
    project = Column(String(300), nullable=True)

    # Financials (Aggregate)
    subtotal = Column(Numeric(12, 2), nullable=False, default=0)
    gst_amount = Column(Numeric(12, 2), nullable=False, default=0)
    freight = Column(Numeric(12, 2), nullable=False, default=0)
    grand_total = Column(Numeric(12, 2), nullable=False, default=0)

    payment_status = Column(
        Enum(PaymentStatus), default=PaymentStatus.PENDING, nullable=False
    )
    payment_note = Column(Text, nullable=True)
    created_at = Column(DateTime, server_default=func.now())
    created_by = Column(String(100), nullable=True)
    updated_at = Column(DateTime, server_default=func.now(), onupdate=func.now())
    updated_by = Column(String(100), nullable=True)
    invoice_url = Column(String(500), nullable=True)
    e_way_bill_url = Column(String(500), nullable=True)
    dispatch_from = Column(Text, nullable=True)
    ship_to = Column(Text, nullable=True)
    bill_to = Column(Text, nullable=True)
    dispatched_through = Column(String(200), nullable=True)
    bill_period_from = Column(Date, nullable=True)
    bill_period_to = Column(Date, nullable=True)
    e_way_bill_no = Column(String(100), nullable=True)
    buyers_order_no = Column(String(100), nullable=True)
    payment_terms = Column(String(200), nullable=True)
    # Delivery tracking
    delivery_status = Column(String(50), nullable=False, default="Not Delivered", server_default="Not Delivered")
    delivery_challan_url = Column(String(500), nullable=True)
    hsn_code = Column(String(50), nullable=True)
    is_deleted = Column(Boolean, default=False, nullable=False, server_default="0")
    deleted_at = Column(DateTime, nullable=True)
    deleted_by = Column(String(100), nullable=True)
    permanent_delete_at = Column(DateTime, nullable=True)

    @property
    def invoice_urls(self) -> List[str]:
        return [url for url in (self.invoice_url or "").split(";") if url]

    @property
    def e_way_bill_urls(self) -> List[str]:
        return [url for url in (self.e_way_bill_url or "").split(";") if url]

    @property
    def delivery_challan_urls(self) -> List[str]:
        return [url for url in (self.delivery_challan_url or "").split(";") if url]

    @property
    def items_display(self) -> str:
        if self.items:
            return ", ".join(i.item for i in self.items)
        return ""

    work_order = relationship("WorkOrder", back_populates="work_order_sales")
    items = relationship("WorkOrderSaleItem", back_populates="sale", cascade="all, delete-orphan")
    activities = relationship(
        "WorkOrderSaleActivity", back_populates="sale", cascade="all, delete-orphan"
    )
    dispatches = relationship(
        "WorkOrderSaleDispatch", back_populates="sale", cascade="all, delete-orphan", order_by="WorkOrderSaleDispatch.dispatched_at"
    )


class WorkOrderSaleItem(Base):
    __tablename__ = "work_order_sale_items"

    id = Column(Integer, primary_key=True, index=True)
    sale_id = Column(Integer, ForeignKey("work_order_sales.id"), nullable=False)
    line_item_id = Column(Integer, ForeignKey("wo_line_items.id"), nullable=True)

    item = Column(String(300), nullable=False)
    uom = Column(String(50), nullable=False, default="Nos")
    quantity = Column(Float, nullable=False, default=0)
    unit_price = Column(Numeric(12, 2), nullable=False, default=0)
    gst_rate = Column(Float, nullable=False, default=0)

    # Pre-calculated totals for this item
    subtotal = Column(Numeric(12, 2), nullable=False, default=0)
    gst_amount = Column(Numeric(12, 2), nullable=False, default=0)
    total_amount = Column(Numeric(12, 2), nullable=False, default=0)

    sale = relationship("WorkOrderSale", back_populates="items")


class WorkOrderSaleActivity(Base):
    __tablename__ = "work_order_sale_activities"

    id = Column(Integer, primary_key=True, index=True)
    sale_id = Column(Integer, ForeignKey("work_order_sales.id"), nullable=False)
    action = Column(String(200), nullable=False)
    note = Column(Text, nullable=True)
    payment_status = Column(String(50), nullable=True)
    at = Column(DateTime, server_default=func.now())
    by = Column(String(100), nullable=True)

    sale = relationship("WorkOrderSale", back_populates="activities")


class WorkOrderSaleDispatch(Base):
    """One row per actual dispatch event against a WorkOrderSale/invoice — the
    initial dispatch at sale creation, plus one more per subsequent 'Dispatch
    More'. Mirrors SaleDispatch for Work Orders."""

    __tablename__ = "work_order_sale_dispatches"

    id = Column(Integer, primary_key=True, index=True)
    sale_id = Column(Integer, ForeignKey("work_order_sales.id"), nullable=False)
    dispatched_at = Column(DateTime, server_default=func.now())
    quantity = Column(Float, nullable=False, default=0)
    uom = Column(String(50), nullable=False, default="Nos")
    subtotal = Column(Numeric(12, 2), nullable=False, default=0)
    gst_amount = Column(Numeric(12, 2), nullable=False, default=0)
    amount = Column(Numeric(12, 2), nullable=False, default=0)
    invoice_number = Column(String(50), nullable=True)
    e_way_bill_no = Column(String(100), nullable=True)
    by = Column(String(100), nullable=True)

    sale = relationship("WorkOrderSale", back_populates="dispatches")
    items = relationship("WorkOrderSaleDispatchItem", back_populates="dispatch", cascade="all, delete-orphan")


class WorkOrderSaleDispatchItem(Base):
    """Per-item breakdown of one WorkOrderSaleDispatch — mirrors
    SaleDispatchItem for Work Orders."""

    __tablename__ = "work_order_sale_dispatch_items"

    id = Column(Integer, primary_key=True, index=True)
    dispatch_id = Column(Integer, ForeignKey("work_order_sale_dispatches.id"), nullable=False)
    item = Column(String(300), nullable=False)
    uom = Column(String(50), nullable=False, default="Nos")
    quantity = Column(Float, nullable=False, default=0)
    subtotal = Column(Numeric(12, 2), nullable=False, default=0)
    gst_amount = Column(Numeric(12, 2), nullable=False, default=0)
    amount = Column(Numeric(12, 2), nullable=False, default=0)

    dispatch = relationship("WorkOrderSaleDispatch", back_populates="items")


class UserSession(Base):
    __tablename__ = "user_sessions"

    id = Column(Integer, primary_key=True, index=True)
    user_id = Column(Integer, ForeignKey("users.id"), nullable=False)
    user_name = Column(String(100), nullable=False)
    user_email = Column(String(150), nullable=False)
    login_at = Column(DateTime, server_default=func.now())
    logout_at = Column(DateTime, nullable=True)
    is_active = Column(Boolean, default=True, nullable=False)

    user_rel = relationship("User", foreign_keys=[user_id])


class CompanyAddress(Base):
    __tablename__ = "company_addresses"

    id = Column(Integer, primary_key=True, index=True)
    title = Column(String(200), nullable=False)
    address_text = Column(Text, nullable=False)
    is_default = Column(Boolean, default=False, nullable=False)
    created_at = Column(DateTime, server_default=func.now())
    updated_at = Column(DateTime, server_default=func.now(), onupdate=func.now())


class CreditNote(Base):
    """Adjustment document against a PO Sale or WO Sale.
    Never modifies the original sale — acts as a separate linked record.
    sale_type = 'PO' → sale_id references sales.id
    sale_type = 'WO' → wo_sale_id references work_order_sales.id
    """
    __tablename__ = "credit_notes"

    id = Column(Integer, primary_key=True, index=True)
    cn_number = Column(String(50), nullable=False, index=True)
    cn_date = Column(Date, nullable=False)
    sale_type = Column(String(5), nullable=False)  # 'PO' or 'WO'

    # FK to the original sale (one of these will be non-null)
    sale_id = Column(Integer, ForeignKey("sales.id"), nullable=True)
    wo_sale_id = Column(Integer, ForeignKey("work_order_sales.id"), nullable=True)

    # Denormalised for fast listing (copied from original sale at creation)
    invoice_number = Column(String(50), nullable=True)
    invoice_date = Column(Date, nullable=True)
    po_number = Column(String(100), nullable=True)
    client_name = Column(String(200), nullable=False)
    project = Column(String(300), nullable=True)

    reason = Column(String(100), nullable=False)   # one of the dropdown values

    # Computed totals (stored at creation, same as WorkOrderSale pattern)
    taxable_amount = Column(Numeric(12, 2), nullable=False, default=0)
    gst_amount = Column(Numeric(12, 2), nullable=False, default=0)
    total_amount = Column(Numeric(12, 2), nullable=False, default=0)

    status = Column(String(20), nullable=False, default="Issued", server_default="Issued")

    created_by = Column(String(100), nullable=True)
    created_at = Column(DateTime, server_default=func.now())
    updated_by = Column(String(100), nullable=True)
    updated_at = Column(DateTime, server_default=func.now(), onupdate=func.now())

    # Soft-delete
    is_deleted = Column(Boolean, default=False, nullable=False, server_default="0")
    deleted_at = Column(DateTime, nullable=True)
    deleted_by = Column(String(100), nullable=True)
    permanent_delete_at = Column(DateTime, nullable=True)

    # Relationships
    sale = relationship("Sale", foreign_keys=[sale_id], backref="credit_notes")
    wo_sale = relationship("WorkOrderSale", foreign_keys=[wo_sale_id], backref="credit_notes")
    items = relationship("CreditNoteItem", back_populates="credit_note", cascade="all, delete-orphan")


class CreditNoteItem(Base):
    __tablename__ = "credit_note_items"

    id = Column(Integer, primary_key=True, index=True)
    credit_note_id = Column(Integer, ForeignKey("credit_notes.id"), nullable=False)

    item = Column(String(300), nullable=False)
    uom = Column(String(50), nullable=False, default="Nos")
    original_qty = Column(Float, nullable=False, default=0)
    credit_qty = Column(Float, nullable=False, default=0)
    unit_price = Column(Numeric(12, 2), nullable=False, default=0)
    gst_rate = Column(Float, nullable=False, default=0)

    # Stored totals (credit_qty × unit_price)
    subtotal = Column(Numeric(12, 2), nullable=False, default=0)
    gst_amount = Column(Numeric(12, 2), nullable=False, default=0)
    total_amount = Column(Numeric(12, 2), nullable=False, default=0)

    credit_note = relationship("CreditNote", back_populates="items")


class StoreVendor(Base):
    __tablename__ = "store_vendors"

    id = Column(Integer, primary_key=True, index=True)
    vendor_name = Column(String(255), nullable=False, index=True)
    person_name = Column(String(255), nullable=True)
    vendor_gst = Column(String(50), nullable=True)
    contact = Column(String(100), nullable=True)
    address = Column(Text, nullable=True)
    items_supplied = Column(Text, nullable=True)
    uoms_supplied = Column(Text, nullable=True)
    vendor_type = Column(String(30), nullable=False, default="approved", server_default="approved")
    status = Column(String(50), nullable=False, default="Active")
    created_at = Column(DateTime, server_default=func.now())
    updated_at = Column(DateTime, server_default=func.now(), onupdate=func.now())


# ─────────────────────────────────────────────────────────────────────────────
# HR Department Models
# ─────────────────────────────────────────────────────────────────────────────

class HREmployeeCategory(Base):
    __tablename__ = "hr_employee_categories"
    id = Column(Integer, primary_key=True, index=True)
    code = Column(String(30), nullable=False, unique=True, index=True)
    name = Column(String(100), nullable=False)
    display_order = Column(Integer, nullable=False, default=0)
    is_active = Column(Boolean, nullable=False, default=True)
    created_by = Column(String(100), nullable=True)
    created_at = Column(DateTime, server_default=func.now())
    updated_at = Column(DateTime, server_default=func.now(), onupdate=func.now())


class HRGroup(Base):
    __tablename__ = "hr_groups"
    id = Column(Integer, primary_key=True, index=True)
    name = Column(String(150), nullable=False, index=True)
    hr_department = Column(String(30), nullable=False, default="head_office", server_default="head_office", index=True)
    created_by = Column(String(100), nullable=True)
    created_at = Column(DateTime, server_default=func.now())
    updated_at = Column(DateTime, server_default=func.now(), onupdate=func.now())
    __table_args__ = (UniqueConstraint("name", "hr_department", name="uq_hr_group_name_dept"),)


class HRLocation(Base):
    __tablename__ = "hr_locations"
    id = Column(Integer, primary_key=True, index=True)
    name = Column(String(150), nullable=False, index=True)
    hr_department = Column(String(30), nullable=False, default="head_office", server_default="head_office", index=True)
    created_by = Column(String(100), nullable=True)
    created_at = Column(DateTime, server_default=func.now())
    updated_at = Column(DateTime, server_default=func.now(), onupdate=func.now())
    __table_args__ = (UniqueConstraint("name", "hr_department", name="uq_hr_location_name_dept"),)


class HREmployee(Base):
    __tablename__ = "hr_employees"
    id = Column(Integer, primary_key=True, index=True)
    display_order = Column(Integer, default=0, nullable=True, index=True)
    employee_code = Column(String(20), nullable=False, index=True)
    hr_department = Column(String(30), nullable=False, default="head_office", server_default="head_office", index=True)
    __table_args__ = (UniqueConstraint("employee_code", "hr_department", name="uq_hr_employee_code_dept"),)
    group_name = Column(String(150), nullable=True, index=True)
    name = Column(String(150), nullable=False)
    designation = Column(String(100))
    father_name = Column(String(150))
    date_of_birth = Column(Date)
    gender = Column(String(20))
    marital_status = Column(String(30))
    email = Column(String(150))
    mobile = Column(String(15))
    address = Column(Text)
    date_of_joining = Column(Date)
    starting_salary = Column(Numeric(12, 2), default=0)
    present_salary = Column(Numeric(12, 2), default=0)
    location = Column(String(100))
    weekly_off_day = Column(String(20), nullable=True, default="Sunday")
    qualification = Column(String(200))
    qualification_doc_url = Column(String(500))
    aadhaar_number = Column(String(12))
    aadhaar_doc_url = Column(String(500))
    pan_number = Column(String(10))
    pan_doc_url = Column(String(500))
    # Bank details
    bank_account_holder = Column(String(150))
    bank_name = Column(String(150))
    bank_account_number = Column(String(30))
    bank_ifsc = Column(String(11))
    bank_branch = Column(String(150))
    bank_doc_url = Column(String(500))
    profile_image_url = Column(String(500))
    is_active = Column(Boolean, default=True)
    inactive_date = Column(Date, nullable=True)
    created_by = Column(String(100))
    updated_by = Column(String(100))
    created_at = Column(DateTime, server_default=func.now())
    updated_at = Column(DateTime, server_default=func.now(), onupdate=func.now())

    attendance_records = relationship("HRAttendance", back_populates="employee")
    salary_records = relationship("HRSalary", back_populates="employee")


class HRAttendance(Base):
    __tablename__ = "hr_attendance"
    id = Column(Integer, primary_key=True, index=True)
    employee_id = Column(Integer, ForeignKey("hr_employees.id"), nullable=False, index=True)
    attendance_date = Column(Date, nullable=False)
    status = Column(String(5), nullable=False, default="P")  # P, A, H, L, WO, HD, TR, PL, UL
    month = Column(Integer, nullable=False)
    year = Column(Integer, nullable=False)
    is_locked = Column(Boolean, default=False)
    ot_hours = Column(Float, nullable=True, default=None)   # Overtime hours for this date
    ot_remarks = Column(Text, nullable=True, default=None)  # Remarks for OT entry
    leave_duration = Column(Float, nullable=True, default=None)  # 1.0 (Full Day) or 0.5 (Half Day) for PL/CCL
    created_by = Column(String(100))
    updated_by = Column(String(100))
    created_at = Column(DateTime, server_default=func.now())
    updated_at = Column(DateTime, server_default=func.now(), onupdate=func.now())
    __table_args__ = (UniqueConstraint("employee_id", "attendance_date", name="uq_hr_attendance"),)

    employee = relationship("HREmployee", back_populates="attendance_records")


class HRAttendanceClose(Base):
    __tablename__ = "hr_attendance_close"
    id = Column(Integer, primary_key=True)
    month = Column(Integer, nullable=False)
    year = Column(Integer, nullable=False)
    hr_department = Column(String(30), nullable=False, default="head_office", server_default="head_office", index=True)
    is_closed = Column(Boolean, default=False)
    closed_by = Column(String(100))
    closed_at = Column(DateTime)
    reopened_by = Column(String(100))
    reopened_at = Column(DateTime)
    notes = Column(Text)
    __table_args__ = (UniqueConstraint("month", "year", "hr_department", name="uq_hr_attendance_close_dept"),)


class HRAttendanceChangeRequest(Base):
    """Approval request for changing a locked attendance entry."""
    __tablename__ = "hr_attendance_change_requests"
    id = Column(Integer, primary_key=True, index=True)
    employee_id = Column(Integer, ForeignKey("hr_employees.id", ondelete="CASCADE"), nullable=False, index=True)
    hr_department = Column(String(30), nullable=False, default="head_office", server_default="head_office", index=True)
    attendance_date = Column(Date, nullable=False, index=True)
    old_status = Column(String(10), nullable=True)
    new_status = Column(String(10), nullable=False)
    new_leave_duration = Column(Float, nullable=True)
    reason = Column(Text, nullable=False)
    status = Column(String(20), nullable=False, default="pending", server_default="pending", index=True)  # pending | approved | rejected
    requested_by_id = Column(Integer, ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    requested_by_name = Column(String(150), nullable=True)
    requested_at = Column(DateTime, server_default=func.now())
    approver_id = Column(Integer, ForeignKey("users.id", ondelete="SET NULL"), nullable=True, index=True)
    approver_name = Column(String(150), nullable=True)
    reviewed_by_id = Column(Integer, ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    reviewed_by_name = Column(String(150), nullable=True)
    reviewed_at = Column(DateTime, nullable=True)
    review_remarks = Column(Text, nullable=True)

    employee = relationship("HREmployee")


class HRAttendanceTrackedEmployee(Base):
    """Employees explicitly selected for Attendance Performance & Sunday Working tracking."""
    __tablename__ = "hr_attendance_tracked_employees"
    id = Column(Integer, primary_key=True, index=True)
    employee_id = Column(
        Integer,
        ForeignKey("hr_employees.id", ondelete="CASCADE"),
        nullable=False,
        unique=True,
        index=True,
    )
    selected_by = Column(String(100), nullable=True)
    created_at = Column(DateTime, server_default=func.now())

    employee = relationship("HREmployee")


class HRSalaryConfig(Base):
    __tablename__ = "hr_salary_config"
    id = Column(Integer, primary_key=True)
    config_key = Column(String(50), nullable=False)
    hr_department = Column(String(30), nullable=False, default="head_office", server_default="head_office", index=True)
    config_value = Column(String(200))
    description = Column(String(300))
    updated_by = Column(String(100))
    updated_at = Column(DateTime, server_default=func.now(), onupdate=func.now())
    __table_args__ = (UniqueConstraint("config_key", "hr_department", name="uq_hr_salary_config_dept"),)


class HRSalary(Base):
    __tablename__ = "hr_salaries"
    id = Column(Integer, primary_key=True, index=True)
    employee_id = Column(Integer, ForeignKey("hr_employees.id"), nullable=False, index=True)
    month = Column(Integer, nullable=False)
    year = Column(Integer, nullable=False)
    # Salary basis
    present_salary = Column(Numeric(12, 2), default=0)
    total_working_days = Column(Integer, default=26)
    present_days = Column(Numeric(5, 1), default=0)
    paid_leave_days = Column(Numeric(5, 1), default=0)
    unpaid_leave_days = Column(Numeric(5, 1), default=0)
    absent_days = Column(Numeric(5, 1), default=0)
    half_days = Column(Numeric(5, 1), default=0)
    weekly_offs = Column(Numeric(5, 1), default=0)
    holidays = Column(Numeric(5, 1), default=0)
    # Earnings
    basic_salary = Column(Numeric(12, 2), default=0)   # structural base (50% rule or 12750)
    hra = Column(Numeric(12, 2), default=0)
    conveyance = Column(Numeric(12, 2), default=0)
    medical_allowance = Column(Numeric(12, 2), default=0)
    overtime_amount = Column(Numeric(12, 2), default=0)
    allowances = Column(Numeric(12, 2), default=0)
    bonus = Column(Numeric(12, 2), default=0)
    travel_allowance = Column(Numeric(12, 2), default=0)
    total_earnings = Column(Numeric(12, 2), default=0)
    gross_salary = Column(Numeric(12, 2), default=0)   # basic+hra+conv+med
    # Deductions
    salary_deduction = Column(Numeric(12, 2), default=0)
    advance_deduction = Column(Numeric(12, 2), default=0)
    pf_deduction = Column(Numeric(12, 2), default=0)
    esi_deduction = Column(Numeric(12, 2), default=0)
    tds_deduction = Column(Numeric(12, 2), default=0)
    other_deductions = Column(Numeric(12, 2), default=0)
    total_deductions = Column(Numeric(12, 2), default=0)
    net_salary = Column(Numeric(12, 2), default=0)
    # Payment
    payment_status = Column(String(20), default="Pending")  # Pending, Approved, Paid, On Hold
    payment_date = Column(Date)
    payment_mode = Column(String(50))
    transaction_ref = Column(String(200))
    payment_proof_url = Column(String(500))
    remarks = Column(Text)
    generated_by = Column(String(100))
    approved_by = Column(String(100))
    paid_by = Column(String(100))
    created_at = Column(DateTime, server_default=func.now())
    updated_at = Column(DateTime, server_default=func.now(), onupdate=func.now())
    __table_args__ = (UniqueConstraint("employee_id", "month", "year", name="uq_hr_salary"),)

    employee = relationship("HREmployee", back_populates="salary_records")
    audit_logs = relationship("HRSalaryAudit", back_populates="salary")


class HRSalaryAudit(Base):
    __tablename__ = "hr_salary_audit"
    id = Column(Integer, primary_key=True)
    salary_id = Column(Integer, ForeignKey("hr_salaries.id"), nullable=False)
    action = Column(String(50))
    old_status = Column(String(20))
    new_status = Column(String(20))
    changed_by = Column(String(100))
    changed_at = Column(DateTime, server_default=func.now())
    notes = Column(Text)

    salary = relationship("HRSalary", back_populates="audit_logs")


# ---------------------------------------------------------------------------
# Data Verification System
# ---------------------------------------------------------------------------

class DataVerificationPermission(Base):
    """Super Admin selects which user IDs can verify Marketing Report data."""
    __tablename__ = "data_verification_permissions"

    id = Column(Integer, primary_key=True)
    user_id = Column(Integer, ForeignKey("users.id", ondelete="CASCADE"), nullable=False, unique=True)
    granted_by = Column(Integer, ForeignKey("users.id"), nullable=True)  # super-admin who granted
    granted_at = Column(DateTime, server_default=func.now())

    user = relationship("User", foreign_keys=[user_id])
    granted_by_user = relationship("User", foreign_keys=[granted_by])


class DataVerificationRecord(Base):
    """One row per verification action; never deleted (full audit trail)."""
    __tablename__ = "data_verification_records"

    id = Column(Integer, primary_key=True)
    # 'marketing_report' – scope; extend later for other scopes
    scope = Column(String(60), nullable=False, default="marketing_report")
    verified_by_user_id = Column(Integer, ForeignKey("users.id"), nullable=False)
    verified_at = Column(DateTime, nullable=False)          # exact timestamp of verification
    expires_at = Column(DateTime, nullable=False)           # verified_at + 7 days
    is_active = Column(Boolean, default=True, nullable=False)  # False once superseded
    notes = Column(Text, nullable=True)

    verified_by = relationship("User", foreign_keys=[verified_by_user_id])


# ---------------------------------------------------------------------------
# Employee Leave Management System (PL & CCL) - Effective 1 Jan 2027
# ---------------------------------------------------------------------------

class HREmployeeLeaveAccount(Base):
    """Year-wise leave account summary per employee & leave type ('PL' or 'CCL')."""
    __tablename__ = "hr_employee_leave_accounts"

    id = Column(Integer, primary_key=True, index=True)
    employee_id = Column(Integer, ForeignKey("hr_employees.id", ondelete="CASCADE"), nullable=False, index=True)
    leave_type = Column(String(10), nullable=False)  # 'PL' or 'CCL'
    calendar_year = Column(Integer, nullable=False, index=True)
    opening_balance = Column(Float, nullable=False, default=0.0)
    total_earned = Column(Float, nullable=False, default=0.0)
    total_used = Column(Float, nullable=False, default=0.0)
    adjustments = Column(Float, nullable=False, default=0.0)
    expired = Column(Float, nullable=False, default=0.0)
    encashed = Column(Float, nullable=False, default=0.0)
    closing_balance = Column(Float, nullable=False, default=0.0)
    eligible_days = Column(Float, nullable=False, default=0.0)
    eligible_days_adjustment = Column(Float, nullable=False, default=0.0)
    created_at = Column(DateTime, server_default=func.now())
    updated_at = Column(DateTime, server_default=func.now(), onupdate=func.now())

    __table_args__ = (
        UniqueConstraint("employee_id", "leave_type", "calendar_year", name="uq_hr_leave_account"),
    )

    employee = relationship("HREmployee")


class HRLeaveTransaction(Base):
    """Permanent immutable leave ledger for Paid Leave (PL) and Casual Leave (CCL)."""
    __tablename__ = "hr_leave_transactions"

    id = Column(Integer, primary_key=True, index=True)
    employee_id = Column(Integer, ForeignKey("hr_employees.id", ondelete="CASCADE"), nullable=False, index=True)
    leave_type = Column(String(10), nullable=False, index=True)  # 'PL' or 'CCL'
    calendar_year = Column(Integer, nullable=False, index=True)
    # Credit | Used | Adjustment | Expiry | Carry Forward | Reversal | Encashment
    transaction_type = Column(String(30), nullable=False)
    attendance_record_id = Column(Integer, nullable=True, index=True)
    transaction_date = Column(Date, nullable=False, index=True)
    credit_days = Column(Float, nullable=False, default=0.0)
    deduction_days = Column(Float, nullable=False, default=0.0)
    balance_after = Column(Float, nullable=False, default=0.0)
    remarks = Column(Text, nullable=True)
    idempotency_key = Column(String(120), unique=True, nullable=True)
    created_by = Column(String(100), nullable=True)
    created_at = Column(DateTime, server_default=func.now())

    employee = relationship("HREmployee")


# ---------------------------------------------------------------------------
# PF & ESI Management Module (Separate tables linked to hr_employees.id)
# ---------------------------------------------------------------------------

class HRPFDetail(Base):
    """Separate PF registration & applicability details per employee."""
    __tablename__ = "hr_pf_details"

    id = Column(Integer, primary_key=True, index=True)
    employee_id = Column(
        Integer,
        ForeignKey("hr_employees.id", ondelete="CASCADE"),
        nullable=False,
        unique=True,
        index=True,
    )
    uan_number = Column(String(30), nullable=False, index=True)
    employee_name = Column(String(150), nullable=False)
    employee_code = Column(String(20), nullable=True)
    date_of_birth = Column(Date, nullable=True)
    aadhaar_number = Column(String(12), nullable=True)
    gender = Column(String(20), nullable=True)
    father_or_husband_name = Column(String(150), nullable=True)
    mobile = Column(String(15), nullable=True)
    date_of_joining = Column(Date, nullable=True)
    pf_applicable = Column(Boolean, nullable=False, default=True)
    created_by = Column(String(100), nullable=True)
    updated_by = Column(String(100), nullable=True)
    created_at = Column(DateTime, server_default=func.now())
    updated_at = Column(DateTime, server_default=func.now(), onupdate=func.now())

    employee = relationship("HREmployee")


class HRESIDetail(Base):
    """Separate ESI registration & applicability details per employee."""
    __tablename__ = "hr_esi_details"

    id = Column(Integer, primary_key=True, index=True)
    employee_id = Column(
        Integer,
        ForeignKey("hr_employees.id", ondelete="CASCADE"),
        nullable=False,
        unique=True,
        index=True,
    )
    ip_number = Column(String(30), nullable=False, index=True)
    uan_number = Column(String(30), nullable=True, index=True)
    employee_name = Column(String(150), nullable=False)
    employee_code = Column(String(20), nullable=True)
    date_of_birth = Column(Date, nullable=True)
    aadhaar_number = Column(String(12), nullable=True)
    gender = Column(String(20), nullable=True)
    father_or_husband_name = Column(String(150), nullable=True)
    mobile = Column(String(15), nullable=True)
    date_of_joining = Column(Date, nullable=True)
    esi_applicable = Column(Boolean, nullable=False, default=True)
    family_nominee_details = Column(Text, nullable=True)
    created_by = Column(String(100), nullable=True)
    updated_by = Column(String(100), nullable=True)
    created_at = Column(DateTime, server_default=func.now())
    updated_at = Column(DateTime, server_default=func.now(), onupdate=func.now())

    employee = relationship("HREmployee")


# ---------------------------------------------------------------------------
# Employee Birthday Display Settings (Super Admin)
# ---------------------------------------------------------------------------

class HRBirthdayDisplaySetting(Base):
    """Super Admin selection of employees whose birthdays are highlighted on HR Dashboard."""
    __tablename__ = "hr_birthday_display_settings"

    id = Column(Integer, primary_key=True, index=True)
    employee_id = Column(
        Integer,
        ForeignKey("hr_employees.id", ondelete="CASCADE"),
        nullable=False,
        unique=True,
        index=True,
    )
    selected_by = Column(String(100), nullable=True)
    created_at = Column(DateTime, server_default=func.now())

    employee = relationship("HREmployee")


class StoreReportSignatory(Base):
    """Super Admin configured signatories for Store Group Wise Stock Report."""
    __tablename__ = "store_report_signatories"

    id = Column(Integer, primary_key=True, index=True)
    user_id = Column(Integer, ForeignKey("users.id"), nullable=True, unique=True, index=True)
    employee_name = Column(String(200), nullable=False, default="")
    designation = Column(String(200), nullable=False)
    signature_url = Column(String(500), nullable=True)
    sequence = Column(Integer, nullable=False, default=1)
    is_active = Column(Boolean, nullable=False, default=True)
    verify_start_day = Column(Integer, nullable=True)
    verify_end_day = Column(Integer, nullable=True)
    created_by_id = Column(Integer, nullable=True)
    created_at = Column(DateTime, server_default=func.now())
    updated_at = Column(DateTime, server_default=func.now(), onupdate=func.now())


class StoreReportMonthlyVerification(Base):
    """Independent user-wise monthly verification log for Store Group Wise Stock Report."""
    __tablename__ = "store_report_monthly_verifications"
    __table_args__ = (
        UniqueConstraint("month_key", "user_id", name="uq_store_report_verify_month_user"),
    )

    id = Column(Integer, primary_key=True, index=True)
    month_key = Column(String(7), nullable=False, index=True)  # e.g. "2026-12"
    user_id = Column(Integer, ForeignKey("users.id"), nullable=False, index=True)
    user_name = Column(String(200), nullable=False)
    designation = Column(String(200), nullable=True)
    verified_at = Column(DateTime, nullable=False, server_default=func.now())


class StoreReportVerificationDateConfig(Base):
    """Monthly verification date window (default: 1st to 6th of every month)."""
    __tablename__ = "store_report_verification_date_config"

    id = Column(Integer, primary_key=True, index=True)
    start_day = Column(Integer, nullable=False, default=1)
    end_day = Column(Integer, nullable=False, default=6)
    updated_by_id = Column(Integer, nullable=True)
    updated_by_name = Column(String(200), nullable=True)
    updated_at = Column(DateTime, server_default=func.now(), onupdate=func.now())


class StoreReportVerificationDateAudit(Base):
    """Audit trail of Super Admin changes to monthly verification dates."""
    __tablename__ = "store_report_verification_date_audit"

    id = Column(Integer, primary_key=True, index=True)
    admin_user_id = Column(Integer, nullable=False)
    admin_user_name = Column(String(200), nullable=False)
    target_signatory_id = Column(Integer, nullable=True)
    target_label = Column(String(200), nullable=True)
    old_start_day = Column(Integer, nullable=False)
    old_end_day = Column(Integer, nullable=False)
    new_start_day = Column(Integer, nullable=False)
    new_end_day = Column(Integer, nullable=False)
    changed_at = Column(DateTime, nullable=False, server_default=func.now())


# ============================================================================
# PRODUCTION MANAGEMENT WORKSPACE MODELS (Rebar Couplers India Pvt. Ltd.)
# ============================================================================


class ProdSetting(Base):
    __tablename__ = "prod_settings"

    id = Column(Integer, primary_key=True, index=True)
    setting_key = Column(String(100), nullable=False, unique=True, index=True)
    setting_value = Column(Text, nullable=False, default="{}")
    updated_by = Column(String(150), nullable=True)
    updated_at = Column(DateTime, server_default=func.now(), onupdate=func.now())


class ProdProductSize(Base):
    __tablename__ = "prod_product_sizes"
    __table_args__ = (UniqueConstraint("unit", "coupler_size", name="uq_prod_product_sizes_unit_size"),)

    id = Column(Integer, primary_key=True, index=True)
    unit = Column(String(40), nullable=False, default="coupler", index=True)  # coupler, micropile, dcp
    product_name = Column(String(200), nullable=False, default="Rebar Coupler")
    product_category = Column(String(150), nullable=False, default="Standard Coupler")
    coupler_size = Column(String(80), nullable=False, index=True)
    required_rod_diameter = Column(String(80), nullable=False, default="")
    cutting_length = Column(String(80), nullable=False, default="")
    drilling_specs = Column(Text, nullable=True)
    cnc_specs = Column(Text, nullable=True)
    punching_specs = Column(Text, nullable=True)
    description = Column(Text, nullable=True)
    is_active = Column(Boolean, nullable=False, default=True)
    created_by = Column(String(150), nullable=True)
    updated_by = Column(String(150), nullable=True)
    created_at = Column(DateTime, server_default=func.now())
    updated_at = Column(DateTime, server_default=func.now(), onupdate=func.now())


class ProdMachine(Base):
    __tablename__ = "prod_machines"

    id = Column(Integer, primary_key=True, index=True)
    machine_name = Column(String(150), nullable=False, index=True)
    machine_code = Column(String(80), nullable=False, unique=True, index=True)
    machine_type = Column(String(100), nullable=False, index=True)  # Rod Cutting Machine, Drilling Machine, CNC Machine, Punching Machine
    capacity = Column(String(120), nullable=True)
    location = Column(String(150), nullable=True)
    installation_date = Column(Date, nullable=True)
    status = Column(String(50), nullable=False, default="Running")  # Running, Idle, Under Maintenance, Breakdown, Inactive
    maintenance_details = Column(Text, nullable=True)
    description = Column(Text, nullable=True)
    daily_working_hours = Column(Float, nullable=False, default=8.0)
    is_active = Column(Boolean, nullable=False, default=True)
    created_by = Column(String(150), nullable=True)
    updated_by = Column(String(150), nullable=True)
    created_at = Column(DateTime, server_default=func.now())
    updated_at = Column(DateTime, server_default=func.now(), onupdate=func.now())


class ProdShift(Base):
    __tablename__ = "prod_shifts"

    id = Column(Integer, primary_key=True, index=True)
    shift_name = Column(String(80), nullable=False, unique=True, index=True)  # Day Shift, Night Shift
    start_time = Column(String(20), nullable=False, default="08:00")
    end_time = Column(String(20), nullable=False, default="20:00")
    incharge_employee_id = Column(Integer, ForeignKey("hr_employees.id"), nullable=True)
    incharge_name = Column(String(150), nullable=True)
    is_active = Column(Boolean, nullable=False, default=True)
    is_closed = Column(Boolean, nullable=False, default=False)
    last_closed_date = Column(Date, nullable=True)
    closed_by = Column(String(150), nullable=True)
    closed_at = Column(DateTime, nullable=True)
    created_by = Column(String(150), nullable=True)
    updated_by = Column(String(150), nullable=True)
    created_at = Column(DateTime, server_default=func.now())
    updated_at = Column(DateTime, server_default=func.now(), onupdate=func.now())


class ProdEmployeeAssignment(Base):
    __tablename__ = "prod_employee_assignments"

    id = Column(Integer, primary_key=True, index=True)
    employee_id = Column(Integer, ForeignKey("hr_employees.id"), nullable=False, index=True)
    employee_name = Column(String(150), nullable=False)
    employee_code = Column(String(50), nullable=False)
    designation = Column(String(120), nullable=True)
    machine_id = Column(Integer, ForeignKey("prod_machines.id"), nullable=False, index=True)
    machine_name = Column(String(150), nullable=False)
    shift_id = Column(Integer, ForeignKey("prod_shifts.id"), nullable=False, index=True)
    shift_name = Column(String(80), nullable=False)
    role_type = Column(String(50), nullable=False, default="Operator")  # Operator, Helper, Supervisor
    assigned_date = Column(Date, nullable=False)
    is_active = Column(Boolean, nullable=False, default=True)
    created_by = Column(String(150), nullable=True)
    updated_by = Column(String(150), nullable=True)
    created_at = Column(DateTime, server_default=func.now())
    updated_at = Column(DateTime, server_default=func.now(), onupdate=func.now())


class ProdPlan(Base):
    __tablename__ = "prod_plans"

    id = Column(Integer, primary_key=True, index=True)
    plan_number = Column(String(80), nullable=False, unique=True, index=True)
    production_type = Column(String(30), nullable=False, default="stock")  # customer_order | stock
    po_id = Column(Integer, ForeignKey("purchase_orders.id"), nullable=True, index=True)
    po_line_item_id = Column(Integer, nullable=True)
    customer_name = Column(String(200), nullable=True)
    po_number = Column(String(100), nullable=True, index=True)
    product_name = Column(String(200), nullable=False, default="Rebar Coupler")
    product_size_id = Column(Integer, ForeignKey("prod_product_sizes.id"), nullable=False, index=True)
    coupler_size = Column(String(80), nullable=False)
    target_quantity = Column(Float, nullable=False, default=0)
    produced_quantity = Column(Float, nullable=False, default=0)
    packed_quantity = Column(Float, nullable=False, default=0)
    delivery_date = Column(Date, nullable=True)
    start_date = Column(Date, nullable=True)
    priority = Column(String(30), nullable=False, default="Normal")  # Low, Normal, High, Urgent
    status = Column(String(40), nullable=False, default="Planned")  # Planned, In Progress, Completed, On Hold, Cancelled
    remarks = Column(Text, nullable=True)
    created_by = Column(String(150), nullable=True)
    updated_by = Column(String(150), nullable=True)
    created_at = Column(DateTime, server_default=func.now())
    updated_at = Column(DateTime, server_default=func.now(), onupdate=func.now())


class ProdRawMaterialBatch(Base):
    __tablename__ = "prod_raw_material_batches"

    id = Column(Integer, primary_key=True, index=True)
    store_item_id = Column(Integer, ForeignKey("store_purchase_items.id"), nullable=True, index=True)
    material_name = Column(String(200), nullable=False)
    material_grade = Column(String(100), nullable=True)
    rod_diameter = Column(String(60), nullable=False)
    rod_length = Column(String(60), nullable=True)
    batch_number = Column(String(100), nullable=False, unique=True, index=True)
    received_date = Column(Date, nullable=False)
    total_rods_nos = Column(Float, nullable=False, default=0)
    total_weight_kg = Column(Float, nullable=False, default=0)
    issued_rods_nos = Column(Float, nullable=False, default=0)
    issued_weight_kg = Column(Float, nullable=False, default=0)
    consumed_rods_nos = Column(Float, nullable=False, default=0)
    consumed_weight_kg = Column(Float, nullable=False, default=0)
    wastage_kg = Column(Float, nullable=False, default=0)
    available_rods_nos = Column(Float, nullable=False, default=0)
    available_weight_kg = Column(Float, nullable=False, default=0)
    status = Column(String(40), nullable=False, default="Available")  # Available, Partially Issued, Exhausted
    remarks = Column(Text, nullable=True)
    created_by = Column(String(150), nullable=True)
    updated_by = Column(String(150), nullable=True)
    created_at = Column(DateTime, server_default=func.now())
    updated_at = Column(DateTime, server_default=func.now(), onupdate=func.now())


class ProdRawMaterialIssue(Base):
    __tablename__ = "prod_raw_material_issues"

    id = Column(Integer, primary_key=True, index=True)
    batch_id = Column(Integer, ForeignKey("prod_raw_material_batches.id"), nullable=False, index=True)
    plan_id = Column(Integer, ForeignKey("prod_plans.id"), nullable=True, index=True)
    machine_id = Column(Integer, ForeignKey("prod_machines.id"), nullable=True)
    shift_id = Column(Integer, ForeignKey("prod_shifts.id"), nullable=True)
    issue_date = Column(Date, nullable=False)
    issued_rods_nos = Column(Float, nullable=False, default=0)
    issued_weight_kg = Column(Float, nullable=False, default=0)
    consumed_rods_nos = Column(Float, nullable=False, default=0)
    consumed_weight_kg = Column(Float, nullable=False, default=0)
    wastage_kg = Column(Float, nullable=False, default=0)
    issued_by = Column(String(150), nullable=True)
    remarks = Column(Text, nullable=True)
    created_at = Column(DateTime, server_default=func.now())


class ProdStageStock(Base):
    __tablename__ = "prod_stage_stock"
    __table_args__ = (UniqueConstraint("product_size_id", "stage", name="uq_prod_stage_size"),)

    id = Column(Integer, primary_key=True, index=True)
    product_size_id = Column(Integer, ForeignKey("prod_product_sizes.id"), nullable=False, index=True)
    coupler_size = Column(String(80), nullable=False)
    stage = Column(String(50), nullable=False, index=True)
    opening_qty = Column(Float, nullable=False, default=0)
    received_qty = Column(Float, nullable=False, default=0)
    processed_qty = Column(Float, nullable=False, default=0)
    accepted_qty = Column(Float, nullable=False, default=0)
    rejected_qty = Column(Float, nullable=False, default=0)
    closing_qty = Column(Float, nullable=False, default=0)
    pending_qty = Column(Float, nullable=False, default=0)
    updated_at = Column(DateTime, server_default=func.now(), onupdate=func.now())


class ProdStageStockLedger(Base):
    __tablename__ = "prod_stage_stock_ledger"

    id = Column(Integer, primary_key=True, index=True)
    product_size_id = Column(Integer, ForeignKey("prod_product_sizes.id"), nullable=False, index=True)
    coupler_size = Column(String(80), nullable=False)
    stage = Column(String(50), nullable=False, index=True)
    tx_type = Column(String(40), nullable=False)  # IN, OUT, TRANSFER, REJECT, WASTAGE, CORRECTION, REWORK
    qty_change = Column(Float, nullable=False, default=0)
    balance_after = Column(Float, nullable=False, default=0)
    reference_type = Column(String(50), nullable=True)
    reference_id = Column(Integer, nullable=True)
    machine_id = Column(Integer, nullable=True)
    plan_id = Column(Integer, nullable=True)
    remarks = Column(Text, nullable=True)
    created_by = Column(String(150), nullable=True)
    created_at = Column(DateTime, server_default=func.now())





class ProdEntry(Base):
    __tablename__ = "prod_entries"

    id = Column(Integer, primary_key=True, index=True)
    entry_number = Column(String(80), nullable=False, unique=True, index=True)
    stage = Column(String(30), nullable=False, index=True)  # cutting, drilling, cnc, punching
    production_date = Column(Date, nullable=False, index=True)
    shift_id = Column(Integer, ForeignKey("prod_shifts.id"), nullable=False, index=True)
    shift_name = Column(String(80), nullable=False)
    machine_id = Column(Integer, ForeignKey("prod_machines.id"), nullable=False, index=True)
    machine_name = Column(String(150), nullable=False)
    plan_id = Column(Integer, ForeignKey("prod_plans.id"), nullable=True, index=True)
    production_type = Column(String(30), nullable=False, default="stock")  # customer_order | stock
    po_id = Column(Integer, nullable=True)
    po_number = Column(String(100), nullable=True)
    customer_name = Column(String(200), nullable=True)
    product_size_id = Column(Integer, ForeignKey("prod_product_sizes.id"), nullable=False, index=True)
    coupler_size = Column(String(80), nullable=False)
    batch_id = Column(Integer, ForeignKey("prod_raw_material_batches.id"), nullable=True)
    batch_number = Column(String(100), nullable=True)
    rod_diameter = Column(String(60), nullable=True)
    cutting_length = Column(String(60), nullable=True)
    rods_issued_nos = Column(Float, nullable=False, default=0)
    rod_weight_kg = Column(Float, nullable=False, default=0)
    wastage_kg = Column(Float, nullable=False, default=0)
    prev_pending_qty = Column(Float, nullable=False, default=0)
    processed_qty = Column(Float, nullable=False, default=0)
    accepted_qty = Column(Float, nullable=False, default=0)
    rejected_qty = Column(Float, nullable=False, default=0)
    rejection_reason = Column(String(250), nullable=True)
    operator_id = Column(Integer, ForeignKey("hr_employees.id"), nullable=True)
    operator_name = Column(String(150), nullable=True)
    helper_id = Column(Integer, ForeignKey("hr_employees.id"), nullable=True)
    helper_name = Column(String(150), nullable=True)
    incharge_id = Column(Integer, ForeignKey("hr_employees.id"), nullable=True)
    incharge_name = Column(String(150), nullable=True)
    remarks = Column(Text, nullable=True)
    status = Column(String(30), nullable=False, default="Saved")  # Saved, Approved, Locked
    is_locked = Column(Boolean, nullable=False, default=False)
    approved_by = Column(String(150), nullable=True)
    approved_at = Column(DateTime, nullable=True)
    created_by = Column(String(150), nullable=True)
    created_at = Column(DateTime, server_default=func.now())

    updated_by = Column(String(150), nullable=True)
    updated_at = Column(DateTime, server_default=func.now(), onupdate=func.now())


class ProdQualityInspection(Base):
    __tablename__ = "prod_quality_inspections"

    id = Column(Integer, primary_key=True, index=True)
    inspection_number = Column(String(80), nullable=False, unique=True, index=True)
    inspection_date = Column(Date, nullable=False, index=True)
    shift_id = Column(Integer, ForeignKey("prod_shifts.id"), nullable=False)
    shift_name = Column(String(80), nullable=False)
    machine_id = Column(Integer, ForeignKey("prod_machines.id"), nullable=True)
    machine_name = Column(String(150), nullable=True)
    plan_id = Column(Integer, ForeignKey("prod_plans.id"), nullable=True)
    product_size_id = Column(Integer, ForeignKey("prod_product_sizes.id"), nullable=False, index=True)
    coupler_size = Column(String(80), nullable=False)
    received_qty = Column(Float, nullable=False, default=0)
    accepted_qty = Column(Float, nullable=False, default=0)
    rejected_qty = Column(Float, nullable=False, default=0)
    defect_type = Column(String(120), nullable=True)
    actual_size = Column(String(80), nullable=True)
    required_size = Column(String(80), nullable=True)
    inspector_id = Column(Integer, ForeignKey("hr_employees.id"), nullable=True)
    inspector_name = Column(String(150), nullable=True)
    remarks = Column(Text, nullable=True)
    status = Column(String(30), nullable=False, default="Saved")
    is_locked = Column(Boolean, nullable=False, default=False)
    approved_by = Column(String(150), nullable=True)
    approved_at = Column(DateTime, nullable=True)
    created_by = Column(String(150), nullable=True)
    created_at = Column(DateTime, server_default=func.now())

    updated_by = Column(String(150), nullable=True)
    updated_at = Column(DateTime, server_default=func.now(), onupdate=func.now())


class ProdRejection(Base):
    __tablename__ = "prod_rejections"

    id = Column(Integer, primary_key=True, index=True)
    rejection_date = Column(Date, nullable=False, index=True)
    stage = Column(String(50), nullable=False, index=True)
    source_entry_id = Column(Integer, nullable=True)
    machine_id = Column(Integer, nullable=True)
    machine_name = Column(String(150), nullable=True)
    product_size_id = Column(Integer, ForeignKey("prod_product_sizes.id"), nullable=False, index=True)
    coupler_size = Column(String(80), nullable=False)
    batch_number = Column(String(100), nullable=True)
    rejected_qty = Column(Float, nullable=False, default=0)
    defect_reason = Column(String(250), nullable=False)
    employee_id = Column(Integer, nullable=True)
    employee_name = Column(String(150), nullable=True)
    shift_name = Column(String(80), nullable=True)
    remarks = Column(Text, nullable=True)
    rework_status = Column(String(40), nullable=False, default="Pending")  # Pending, Approved for Rework, Rework Completed, Scrap
    rework_approved_by = Column(String(150), nullable=True)
    rework_approved_at = Column(DateTime, nullable=True)
    created_by = Column(String(150), nullable=True)
    created_at = Column(DateTime, server_default=func.now())

    updated_by = Column(String(150), nullable=True)
    updated_at = Column(DateTime, server_default=func.now(), onupdate=func.now())


class ProdPacking(Base):
    __tablename__ = "prod_packing"

    id = Column(Integer, primary_key=True, index=True)
    packing_number = Column(String(80), nullable=False, unique=True, index=True)
    packing_date = Column(Date, nullable=False, index=True)
    plan_id = Column(Integer, ForeignKey("prod_plans.id"), nullable=True, index=True)
    production_type = Column(String(30), nullable=False, default="stock")  # customer_order | stock
    po_id = Column(Integer, nullable=True)
    po_number = Column(String(100), nullable=True)
    customer_name = Column(String(200), nullable=True)
    product_name = Column(String(200), nullable=False, default="Rebar Coupler")
    product_size_id = Column(Integer, ForeignKey("prod_product_sizes.id"), nullable=False, index=True)
    coupler_size = Column(String(80), nullable=False)
    available_qty = Column(Float, nullable=False, default=0)
    packed_qty = Column(Float, nullable=False, default=0)
    rejected_qty = Column(Float, nullable=False, default=0)
    box_quantity = Column(Integer, nullable=False, default=0)
    pieces_per_box = Column(Integer, nullable=False, default=0)
    packing_type = Column(String(80), nullable=False, default="Box")
    employee_id = Column(Integer, ForeignKey("hr_employees.id"), nullable=True)
    employee_name = Column(String(150), nullable=True)
    batch_number = Column(String(100), nullable=True)
    remarks = Column(Text, nullable=True)
    status = Column(String(30), nullable=False, default="Saved")
    is_locked = Column(Boolean, nullable=False, default=False)
    approved_by = Column(String(150), nullable=True)
    approved_at = Column(DateTime, nullable=True)
    created_by = Column(String(150), nullable=True)
    created_at = Column(DateTime, server_default=func.now())

    updated_by = Column(String(150), nullable=True)
    updated_at = Column(DateTime, server_default=func.now(), onupdate=func.now())


class ProdMachineDowntime(Base):
    __tablename__ = "prod_machine_downtime"

    id = Column(Integer, primary_key=True, index=True)
    machine_id = Column(Integer, ForeignKey("prod_machines.id"), nullable=False, index=True)
    machine_name = Column(String(150), nullable=False)
    downtime_date = Column(Date, nullable=False, index=True)
    shift_id = Column(Integer, ForeignKey("prod_shifts.id"), nullable=True)
    shift_name = Column(String(80), nullable=True)
    start_time = Column(String(20), nullable=False)
    end_time = Column(String(20), nullable=False)
    total_downtime_minutes = Column(Float, nullable=False, default=0)
    breakdown_reason = Column(String(250), nullable=False)
    maintenance_work = Column(Text, nullable=True)
    responsible_person = Column(String(150), nullable=True)
    remarks = Column(Text, nullable=True)
    created_by = Column(String(150), nullable=True)
    created_at = Column(DateTime, server_default=func.now())





class ProdMachineDailyActivity(Base):
    __tablename__ = "prod_machine_daily_activities"

    id = Column(Integer, primary_key=True, index=True)
    machine_id = Column(Integer, ForeignKey("prod_machines.id"), nullable=False, index=True)
    activity_date = Column(Date, nullable=False, index=True)
    shift = Column(String(30), nullable=False, default="Day Shift", index=True)
    start_time = Column(String(20), nullable=True)
    stop_time = Column(String(20), nullable=True)
    operator_name = Column(String(150), nullable=False)
    running_hours = Column(Float, nullable=False, default=0.0)
    breaktime_hours = Column(Float, nullable=False, default=0.0)
    production_qty = Column(Float, nullable=False, default=0.0)
    production_unit = Column(String(20), nullable=False, default="Nos")
    machine_status = Column(String(50), nullable=False, default="Running")
    downtime_reason = Column(Text, nullable=True)
    maintenance_details = Column(Text, nullable=True)
    remarks = Column(Text, nullable=True)
    created_by = Column(String(150), nullable=True)
    updated_by = Column(String(150), nullable=True)
    created_at = Column(DateTime, server_default=func.now())
    updated_at = Column(DateTime, server_default=func.now(), onupdate=func.now())


class ProdAuditLog(Base):
    __tablename__ = "prod_audit_logs"

    id = Column(Integer, primary_key=True, index=True)
    entity_type = Column(String(80), nullable=False, index=True)
    entity_id = Column(Integer, nullable=True, index=True)
    action = Column(String(40), nullable=False)
    old_values_json = Column(Text, nullable=True)
    new_values_json = Column(Text, nullable=True)
    reason = Column(Text, nullable=True)
    performed_by = Column(String(150), nullable=False)
    performed_at = Column(DateTime, nullable=False, server_default=func.now())


class ProdUserPermission(Base):
    __tablename__ = "prod_user_permissions"

    id = Column(Integer, primary_key=True, index=True)
    user_id = Column(Integer, ForeignKey("users.id"), nullable=False, unique=True, index=True)
    prod_role = Column(String(50), nullable=False, default="machine_operator")  # admin, production_manager, machine_operator, quality_inspector, packing_operator
    can_manage_machines = Column(Boolean, nullable=False, default=False)
    can_manage_settings = Column(Boolean, nullable=False, default=False)
    can_manage_shifts = Column(Boolean, nullable=False, default=False)
    can_assign_employees = Column(Boolean, nullable=False, default=False)
    can_create_plan = Column(Boolean, nullable=False, default=False)
    can_enter_production = Column(Boolean, nullable=False, default=True)
    can_quality_inspect = Column(Boolean, nullable=False, default=False)
    can_packing = Column(Boolean, nullable=False, default=False)
    can_approve_entries = Column(Boolean, nullable=False, default=False)
    can_correct_entries = Column(Boolean, nullable=False, default=False)
    can_view_reports = Column(Boolean, nullable=False, default=True)
    updated_by = Column(String(150), nullable=True)
    updated_at = Column(DateTime, server_default=func.now(), onupdate=func.now())


# ===========================================================================
# MICROPILE PRODUCTION WORKSPACE MODELS (Completely separate from Coupler)
# ===========================================================================

class MPMachine(Base):
    __tablename__ = "mp_machines"

    id = Column(Integer, primary_key=True, index=True)
    machine_name = Column(String(150), nullable=False)
    machine_code = Column(String(60), nullable=False, unique=True, index=True)
    category = Column(String(40), nullable=False, index=True)  # cutting, threading, cnc
    capacity = Column(String(100), nullable=True)
    location = Column(String(150), nullable=True)
    installation_date = Column(Date, nullable=True)
    status = Column(String(40), nullable=False, default="Running")  # Running, Idle, Under Maintenance, Breakdown, Inactive
    maintenance_details = Column(Text, nullable=True)
    is_active = Column(Boolean, nullable=False, default=True)
    created_by = Column(String(150), nullable=True)
    updated_by = Column(String(150), nullable=True)
    created_at = Column(DateTime, server_default=func.now())
    updated_at = Column(DateTime, server_default=func.now(), onupdate=func.now())


class MPMachineDailyActivity(Base):
    __tablename__ = "mp_machine_daily_activities"

    id = Column(Integer, primary_key=True, index=True)
    machine_id = Column(Integer, ForeignKey("mp_machines.id"), nullable=False, index=True)
    activity_date = Column(Date, nullable=False, index=True)
    shift = Column(String(30), nullable=False, default="Day Shift", index=True)
    start_time = Column(String(20), nullable=True)
    stop_time = Column(String(20), nullable=True)
    operator_name = Column(String(150), nullable=False)
    running_hours = Column(Float, nullable=False, default=0.0)
    breaktime_hours = Column(Float, nullable=False, default=0.0)
    production_qty = Column(Float, nullable=False, default=0.0)
    production_unit = Column(String(20), nullable=False, default="Nos")
    machine_status = Column(String(50), nullable=False, default="Running")
    downtime_reason = Column(Text, nullable=True)
    maintenance_details = Column(Text, nullable=True)
    remarks = Column(Text, nullable=True)
    created_by = Column(String(150), nullable=True)
    updated_by = Column(String(150), nullable=True)
    created_at = Column(DateTime, server_default=func.now())
    updated_at = Column(DateTime, server_default=func.now(), onupdate=func.now())


class MPMachineMaintenance(Base):
    __tablename__ = "mp_machine_maintenance"

    id = Column(Integer, primary_key=True, index=True)
    machine_id = Column(Integer, ForeignKey("mp_machines.id"), nullable=False, index=True)
    machine_name = Column(String(150), nullable=False)
    maintenance_date = Column(Date, nullable=False, index=True)
    issue_description = Column(Text, nullable=False)
    action_taken = Column(Text, nullable=True)
    downtime_minutes = Column(Float, nullable=False, default=0)
    status = Column(String(40), nullable=False, default="Completed")
    performed_by = Column(String(150), nullable=True)
    remarks = Column(Text, nullable=True)
    created_by = Column(String(150), nullable=True)
    created_at = Column(DateTime, server_default=func.now())





class MPShift(Base):
    __tablename__ = "mp_shifts"

    id = Column(Integer, primary_key=True, index=True)
    shift_name = Column(String(80), nullable=False, unique=True)
    start_time = Column(String(20), nullable=False, default="08:00")
    end_time = Column(String(20), nullable=False, default="20:00")
    is_active = Column(Boolean, nullable=False, default=True)
    created_at = Column(DateTime, server_default=func.now())


class MPShiftAssignment(Base):
    __tablename__ = "mp_shift_assignments"

    id = Column(Integer, primary_key=True, index=True)
    machine_id = Column(Integer, ForeignKey("mp_machines.id"), nullable=False, index=True)
    shift_id = Column(Integer, ForeignKey("mp_shifts.id"), nullable=False, index=True)
    employee_id = Column(Integer, ForeignKey("hr_employees.id"), nullable=False, index=True)
    employee_name = Column(String(150), nullable=False)
    role = Column(String(50), nullable=False, default="Operator")  # Operator, Shift Incharge
    assigned_date = Column(Date, nullable=False)
    is_active = Column(Boolean, nullable=False, default=True)
    created_by = Column(String(150), nullable=True)
    created_at = Column(DateTime, server_default=func.now())



class MPRawMaterial(Base):
    __tablename__ = "mp_raw_materials"

    id = Column(Integer, primary_key=True, index=True)
    material_name = Column(String(200), nullable=False)
    pipe_type = Column(String(100), nullable=True)
    pipe_diameter = Column(String(60), nullable=False, index=True)
    pipe_thickness = Column(String(60), nullable=True)
    pipe_length = Column(String(60), nullable=False, default="6 mtr")
    received_qty_nos = Column(Float, nullable=False, default=0)
    total_weight_kg = Column(Float, nullable=False, default=0)
    issued_qty_nos = Column(Float, nullable=False, default=0)
    issued_weight_kg = Column(Float, nullable=False, default=0)
    available_qty_nos = Column(Float, nullable=False, default=0)
    available_weight_kg = Column(Float, nullable=False, default=0)
    supplier_name = Column(String(200), nullable=True)
    received_date = Column(Date, nullable=False, index=True)
    batch_number = Column(String(100), nullable=False, unique=True, index=True)
    status = Column(String(40), nullable=False, default="Available")  # Available, Partially Issued, Complete
    remarks = Column(Text, nullable=True)
    created_by = Column(String(150), nullable=True)
    updated_by = Column(String(150), nullable=True)
    created_at = Column(DateTime, server_default=func.now())
    updated_at = Column(DateTime, server_default=func.now(), onupdate=func.now())


class MPRawMaterialIssue(Base):
    __tablename__ = "mp_raw_material_issues"

    id = Column(Integer, primary_key=True, index=True)
    raw_material_id = Column(Integer, ForeignKey("mp_raw_materials.id"), nullable=False, index=True)
    machine_id = Column(Integer, ForeignKey("mp_machines.id"), nullable=True)
    shift_id = Column(Integer, ForeignKey("mp_shifts.id"), nullable=True)
    issue_date = Column(Date, nullable=False, index=True)
    issued_qty_nos = Column(Float, nullable=False, default=0)
    issued_weight_kg = Column(Float, nullable=False, default=0)
    issued_by = Column(String(150), nullable=True)
    remarks = Column(Text, nullable=True)
    created_at = Column(DateTime, server_default=func.now())


class MPStageStock(Base):
    __tablename__ = "mp_stage_stock"
    __table_args__ = (UniqueConstraint("pipe_diameter", "pipe_length", "stage", name="uq_mp_stage_size"),)

    id = Column(Integer, primary_key=True, index=True)
    pipe_diameter = Column(String(60), nullable=False, index=True)
    pipe_length = Column(String(60), nullable=False, default="")
    stage = Column(String(40), nullable=False, index=True)  # threading, cnc, painting, ready_dispatch
    received_qty = Column(Float, nullable=False, default=0)
    processed_qty = Column(Float, nullable=False, default=0)
    accepted_qty = Column(Float, nullable=False, default=0)
    rejected_qty = Column(Float, nullable=False, default=0)
    dispatched_qty = Column(Float, nullable=False, default=0)
    pending_qty = Column(Float, nullable=False, default=0)
    updated_at = Column(DateTime, server_default=func.now(), onupdate=func.now())


class MPCuttingEntry(Base):
    __tablename__ = "mp_cutting_entries"

    id = Column(Integer, primary_key=True, index=True)
    production_date = Column(Date, nullable=False, index=True)
    shift_id = Column(Integer, ForeignKey("mp_shifts.id"), nullable=False, index=True)
    shift_name = Column(String(80), nullable=False)
    machine_id = Column(Integer, ForeignKey("mp_machines.id"), nullable=False, index=True)
    machine_name = Column(String(150), nullable=False)
    machine_code = Column(String(60), nullable=True)
    raw_material_id = Column(Integer, ForeignKey("mp_raw_materials.id"), nullable=False, index=True)
    batch_number = Column(String(100), nullable=True)
    pipe_diameter = Column(String(60), nullable=False, index=True)
    pipe_thickness = Column(String(60), nullable=True)
    pipe_length = Column(String(60), nullable=False, default="")
    required_cutting_length = Column(String(60), nullable=False)
    total_pipes_issued = Column(Float, nullable=False, default=0)
    total_weight_issued = Column(Float, nullable=False, default=0)
    total_pieces_cut = Column(Float, nullable=False, default=0)
    accepted_qty = Column(Float, nullable=False, default=0)
    rejected_qty = Column(Float, nullable=False, default=0)
    wastage = Column(Float, nullable=False, default=0)
    operator_id = Column(Integer, ForeignKey("hr_employees.id"), nullable=True)
    operator_name = Column(String(150), nullable=True)
    incharge_id = Column(Integer, ForeignKey("hr_employees.id"), nullable=True)
    incharge_name = Column(String(150), nullable=True)
    remarks = Column(Text, nullable=True)
    created_by = Column(String(150), nullable=True)
    created_at = Column(DateTime, server_default=func.now())






class MPThreadingEntry(Base):
    __tablename__ = "mp_threading_entries"

    id = Column(Integer, primary_key=True, index=True)
    production_date = Column(Date, nullable=False, index=True)
    shift_id = Column(Integer, ForeignKey("mp_shifts.id"), nullable=False, index=True)
    shift_name = Column(String(80), nullable=False)
    machine_id = Column(Integer, ForeignKey("mp_machines.id"), nullable=False, index=True)
    machine_name = Column(String(150), nullable=False)
    pipe_diameter = Column(String(60), nullable=False, index=True)
    pipe_length = Column(String(60), nullable=False, default="")
    thread_size = Column(String(80), nullable=True)
    thread_length = Column(String(80), nullable=True)
    total_received_qty = Column(Float, nullable=False, default=0)
    actual_threading_qty = Column(Float, nullable=False, default=0)
    accepted_qty = Column(Float, nullable=False, default=0)
    rejected_qty = Column(Float, nullable=False, default=0)
    rejection_reason = Column(String(250), nullable=True)
    operator_id = Column(Integer, ForeignKey("hr_employees.id"), nullable=True)
    operator_name = Column(String(150), nullable=True)
    incharge_id = Column(Integer, ForeignKey("hr_employees.id"), nullable=True)
    incharge_name = Column(String(150), nullable=True)
    remarks = Column(Text, nullable=True)
    created_by = Column(String(150), nullable=True)
    created_at = Column(DateTime, server_default=func.now())






class MPCNCEntry(Base):
    __tablename__ = "mp_cnc_entries"

    id = Column(Integer, primary_key=True, index=True)
    production_date = Column(Date, nullable=False, index=True)
    shift_id = Column(Integer, ForeignKey("mp_shifts.id"), nullable=False, index=True)
    shift_name = Column(String(80), nullable=False)
    machine_id = Column(Integer, ForeignKey("mp_machines.id"), nullable=False, index=True)
    machine_name = Column(String(150), nullable=False)
    machine_code = Column(String(60), nullable=True)
    pipe_size = Column(String(100), nullable=False)
    pipe_diameter = Column(String(60), nullable=False, index=True)
    pipe_length = Column(String(60), nullable=False, default="")
    total_pending_qty = Column(Float, nullable=False, default=0)
    actual_processed_qty = Column(Float, nullable=False, default=0)
    accepted_qty = Column(Float, nullable=False, default=0)
    rejected_qty = Column(Float, nullable=False, default=0)
    rejection_reason = Column(String(250), nullable=True)
    operator_id = Column(Integer, ForeignKey("hr_employees.id"), nullable=True)
    operator_name = Column(String(150), nullable=True)
    incharge_id = Column(Integer, ForeignKey("hr_employees.id"), nullable=True)
    incharge_name = Column(String(150), nullable=True)
    remarks = Column(Text, nullable=True)
    created_by = Column(String(150), nullable=True)
    created_at = Column(DateTime, server_default=func.now())






class MPPaintingEntry(Base):
    __tablename__ = "mp_painting_entries"

    id = Column(Integer, primary_key=True, index=True)
    painting_date = Column(Date, nullable=False, index=True)
    shift_id = Column(Integer, ForeignKey("mp_shifts.id"), nullable=False, index=True)
    shift_name = Column(String(80), nullable=False)
    product_size = Column(String(100), nullable=False)
    pipe_diameter = Column(String(60), nullable=False, index=True)
    pipe_length = Column(String(60), nullable=False, default="")
    paint_type = Column(String(100), nullable=True)
    paint_colour = Column(String(80), nullable=True)
    total_received_qty = Column(Float, nullable=False, default=0)
    actual_painted_qty = Column(Float, nullable=False, default=0)
    accepted_qty = Column(Float, nullable=False, default=0)
    rejected_qty = Column(Float, nullable=False, default=0)
    operator_id = Column(Integer, ForeignKey("hr_employees.id"), nullable=True)
    operator_name = Column(String(150), nullable=True)
    remarks = Column(Text, nullable=True)
    created_by = Column(String(150), nullable=True)
    created_at = Column(DateTime, server_default=func.now())





class MPDispatch(Base):
    __tablename__ = "mp_dispatches"

    id = Column(Integer, primary_key=True, index=True)
    dispatch_date = Column(Date, nullable=False, index=True)
    customer_name = Column(String(200), nullable=False)
    customer_po_number = Column(String(100), nullable=True)
    product_name = Column(String(200), nullable=False, default="Micropile")
    pipe_diameter = Column(String(60), nullable=False, index=True)
    pipe_length = Column(String(60), nullable=False, default="")
    dispatch_qty = Column(Float, nullable=False, default=0)
    pending_qty = Column(Float, nullable=False, default=0)
    vehicle_number = Column(String(60), nullable=True)
    transporter_name = Column(String(150), nullable=True)
    challan_number = Column(String(100), nullable=True)
    remarks = Column(Text, nullable=True)
    created_by = Column(String(150), nullable=True)
    created_at = Column(DateTime, server_default=func.now())








# ===========================================================================
# DCP ANCHOR PRODUCTION WORKSPACE MODELS (Separate from Coupler & Micropile)
# ===========================================================================

class DCPMachine(Base):
    __tablename__ = "dcp_machines"

    id = Column(Integer, primary_key=True, index=True)
    machine_name = Column(String(150), nullable=False)
    machine_code = Column(String(60), nullable=False, unique=True, index=True)
    category = Column(String(50), nullable=False, index=True)  # cutting, chemical_washing, zinc_coating, first_oven, green_epoxy, second_oven, pipe_filling, cement_grouting, packing
    capacity = Column(String(100), nullable=True)
    location = Column(String(150), nullable=True)
    installation_date = Column(Date, nullable=True)
    status = Column(String(40), nullable=False, default="Running")  # Running, Idle, Under Maintenance, Breakdown, Inactive
    maintenance_details = Column(Text, nullable=True)
    is_active = Column(Boolean, nullable=False, default=True)
    created_by = Column(String(150), nullable=True)
    updated_by = Column(String(150), nullable=True)
    created_at = Column(DateTime, server_default=func.now())
    updated_at = Column(DateTime, server_default=func.now(), onupdate=func.now())


class DCPMachineDailyActivity(Base):
    __tablename__ = "dcp_machine_daily_activities"

    id = Column(Integer, primary_key=True, index=True)
    machine_id = Column(Integer, ForeignKey("dcp_machines.id"), nullable=False, index=True)
    activity_date = Column(Date, nullable=False, index=True)
    shift = Column(String(30), nullable=False, default="Day Shift", index=True)
    start_time = Column(String(20), nullable=True)
    stop_time = Column(String(20), nullable=True)
    operator_name = Column(String(150), nullable=False)
    running_hours = Column(Float, nullable=False, default=0.0)
    breaktime_hours = Column(Float, nullable=False, default=0.0)
    production_qty = Column(Float, nullable=False, default=0.0)
    production_unit = Column(String(20), nullable=False, default="Nos")
    machine_status = Column(String(50), nullable=False, default="Running")
    downtime_reason = Column(Text, nullable=True)
    maintenance_details = Column(Text, nullable=True)
    remarks = Column(Text, nullable=True)
    created_by = Column(String(150), nullable=True)
    updated_by = Column(String(150), nullable=True)
    created_at = Column(DateTime, server_default=func.now())
    updated_at = Column(DateTime, server_default=func.now(), onupdate=func.now())


class DCPMachineMaintenance(Base):
    __tablename__ = "dcp_machine_maintenance"

    id = Column(Integer, primary_key=True, index=True)
    machine_id = Column(Integer, ForeignKey("dcp_machines.id"), nullable=False, index=True)
    machine_name = Column(String(150), nullable=False)
    maintenance_date = Column(Date, nullable=False, index=True)
    issue_description = Column(Text, nullable=False)
    action_taken = Column(Text, nullable=True)
    downtime_minutes = Column(Float, nullable=False, default=0)
    status = Column(String(40), nullable=False, default="Completed")
    performed_by = Column(String(150), nullable=True)
    remarks = Column(Text, nullable=True)
    created_by = Column(String(150), nullable=True)
    created_at = Column(DateTime, server_default=func.now())




class DCPShift(Base):
    __tablename__ = "dcp_shifts"

    id = Column(Integer, primary_key=True, index=True)
    shift_name = Column(String(80), nullable=False, unique=True)
    start_time = Column(String(20), nullable=False, default="08:00")
    end_time = Column(String(20), nullable=False, default="20:00")
    is_active = Column(Boolean, nullable=False, default=True)
    created_at = Column(DateTime, server_default=func.now())


class DCPShiftAssignment(Base):
    __tablename__ = "dcp_shift_assignments"

    id = Column(Integer, primary_key=True, index=True)
    machine_id = Column(Integer, ForeignKey("dcp_machines.id"), nullable=False, index=True)
    shift_id = Column(Integer, ForeignKey("dcp_shifts.id"), nullable=False, index=True)
    employee_id = Column(Integer, ForeignKey("hr_employees.id"), nullable=False, index=True)
    employee_name = Column(String(150), nullable=False)
    role = Column(String(50), nullable=False, default="Operator")  # Operator, Helper, Shift Incharge
    assigned_date = Column(Date, nullable=False)
    is_active = Column(Boolean, nullable=False, default=True)
    created_by = Column(String(150), nullable=True)
    created_at = Column(DateTime, server_default=func.now())



class DCPSettings(Base):
    __tablename__ = "dcp_settings"

    id = Column(Integer, primary_key=True, index=True)
    key = Column(String(80), nullable=False, unique=True, index=True)
    value_json = Column(Text, nullable=False, default="{}")
    updated_by = Column(String(150), nullable=True)
    updated_at = Column(DateTime, server_default=func.now(), onupdate=func.now())


class DCPAuditLog(Base):
    __tablename__ = "dcp_audit_logs"

    id = Column(Integer, primary_key=True, index=True)
    entity_type = Column(String(80), nullable=False, index=True)
    entity_id = Column(Integer, nullable=True, index=True)
    action = Column(String(40), nullable=False)
    details_json = Column(Text, nullable=True)
    performed_by = Column(String(150), nullable=False)
    performed_at = Column(DateTime, nullable=False, server_default=func.now())


class DCPRawMaterial(Base):
    __tablename__ = "dcp_raw_materials"

    id = Column(Integer, primary_key=True, index=True)
    material_name = Column(String(200), nullable=False)
    material_type = Column(String(100), nullable=True)
    material_grade = Column(String(100), nullable=True)
    material_diameter = Column(String(60), nullable=False, index=True)
    material_length = Column(String(60), nullable=False, default="6 mtr")
    material_thickness = Column(String(60), nullable=True)
    received_qty_nos = Column(Float, nullable=False, default=0)
    total_weight_kg = Column(Float, nullable=False, default=0)
    issued_qty_nos = Column(Float, nullable=False, default=0)
    issued_weight_kg = Column(Float, nullable=False, default=0)
    available_qty_nos = Column(Float, nullable=False, default=0)
    available_weight_kg = Column(Float, nullable=False, default=0)
    supplier_name = Column(String(200), nullable=True)
    received_date = Column(Date, nullable=False, index=True)
    batch_number = Column(String(100), nullable=False, unique=True, index=True)
    status = Column(String(40), nullable=False, default="Available")  # Available, Partially Issued, Complete
    remarks = Column(Text, nullable=True)
    created_by = Column(String(150), nullable=True)
    updated_by = Column(String(150), nullable=True)
    created_at = Column(DateTime, server_default=func.now())
    updated_at = Column(DateTime, server_default=func.now(), onupdate=func.now())


class DCPRawMaterialIssue(Base):
    __tablename__ = "dcp_raw_material_issues"

    id = Column(Integer, primary_key=True, index=True)
    raw_material_id = Column(Integer, ForeignKey("dcp_raw_materials.id"), nullable=False, index=True)
    machine_id = Column(Integer, ForeignKey("dcp_machines.id"), nullable=True)
    shift_id = Column(Integer, ForeignKey("dcp_shifts.id"), nullable=True)
    issue_date = Column(Date, nullable=False, index=True)
    issued_qty_nos = Column(Float, nullable=False, default=0)
    issued_weight_kg = Column(Float, nullable=False, default=0)
    issued_by = Column(String(150), nullable=True)
    remarks = Column(Text, nullable=True)
    created_at = Column(DateTime, server_default=func.now())


class DCPStageStock(Base):
    __tablename__ = "dcp_stage_stock"
    __table_args__ = (UniqueConstraint("product_size", "batch_number", "stage", name="uq_dcp_stage_size_batch"),)

    id = Column(Integer, primary_key=True, index=True)
    product_size = Column(String(100), nullable=False, index=True)
    batch_number = Column(String(100), nullable=False, default="", index=True)
    stage = Column(String(40), nullable=False, index=True)
    received_qty = Column(Float, nullable=False, default=0)
    processed_qty = Column(Float, nullable=False, default=0)
    accepted_qty = Column(Float, nullable=False, default=0)
    rejected_qty = Column(Float, nullable=False, default=0)
    pending_qty = Column(Float, nullable=False, default=0)
    updated_at = Column(DateTime, server_default=func.now(), onupdate=func.now())


class DCPStageEntry(Base):
    __tablename__ = "dcp_stage_entries"

    id = Column(Integer, primary_key=True, index=True)
    stage = Column(String(40), nullable=False, index=True)  # cutting, chemical_washing, zinc_coating, first_oven, green_epoxy, second_oven, pipe_filling, cement_grouting, packing
    production_date = Column(Date, nullable=False, index=True)
    shift_id = Column(Integer, ForeignKey("dcp_shifts.id"), nullable=False, index=True)
    shift_name = Column(String(80), nullable=False)
    machine_id = Column(Integer, ForeignKey("dcp_machines.id"), nullable=True, index=True)
    machine_name = Column(String(150), nullable=True)
    raw_material_id = Column(Integer, ForeignKey("dcp_raw_materials.id"), nullable=True, index=True)
    product_size = Column(String(100), nullable=False, index=True)
    batch_number = Column(String(100), nullable=False, default="", index=True)
    # Core qty tracking
    received_qty = Column(Float, nullable=False, default=0)
    processed_qty = Column(Float, nullable=False, default=0)
    accepted_qty = Column(Float, nullable=False, default=0)
    rejected_qty = Column(Float, nullable=False, default=0)
    wastage_kg = Column(Float, nullable=False, default=0)
    # Consumables tracking
    chemical_consumption = Column(Float, nullable=False, default=0)
    zinc_consumption_kg = Column(Float, nullable=False, default=0)
    epoxy_consumption_kg = Column(Float, nullable=False, default=0)
    cement_consumption_kg = Column(Float, nullable=False, default=0)
    # Stage-specific metadata (JSON)
    extra_json = Column(Text, nullable=True)
    # Employees
    operator_id = Column(Integer, ForeignKey("hr_employees.id"), nullable=True)
    operator_name = Column(String(150), nullable=True)
    incharge_id = Column(Integer, ForeignKey("hr_employees.id"), nullable=True)
    incharge_name = Column(String(150), nullable=True)
    remarks = Column(Text, nullable=True)
    created_by = Column(String(150), nullable=True)
    created_at = Column(DateTime, server_default=func.now())





class ProdDispatch(Base):
    __tablename__ = "prod_dispatches"

    id = Column(Integer, primary_key=True, index=True)
    dispatch_date = Column(Date, nullable=False, index=True)
    customer_name = Column(String(200), nullable=False)
    customer_po_number = Column(String(100), nullable=True)
    product_name = Column(String(200), nullable=False, default="Rebar Coupler")
    product_size_id = Column(Integer, ForeignKey("prod_product_sizes.id"), nullable=False, index=True)
    coupler_size = Column(String(80), nullable=False)
    dispatch_qty = Column(Float, nullable=False, default=0)
    pending_qty = Column(Float, nullable=False, default=0)
    vehicle_number = Column(String(60), nullable=True)
    transporter_name = Column(String(150), nullable=True)
    challan_number = Column(String(100), nullable=True)
    remarks = Column(Text, nullable=True)
    created_by = Column(String(150), nullable=True)
    created_at = Column(DateTime, server_default=func.now())



class ProdCouplerStockTx(Base):
    __tablename__ = "prod_coupler_stock_tx"

    id = Column(Integer, primary_key=True, index=True)
    tx_date = Column(Date, nullable=False, index=True)
    tx_type = Column(String(40), nullable=False, index=True)  # SF_OPENING, CNC_PRODUCTION, PUNCHING_TRANSFER, FF_OPENING, DISPATCH
    product_size_id = Column(Integer, ForeignKey("prod_product_sizes.id"), nullable=False, index=True)
    coupler_size = Column(String(80), nullable=False)
    quantity = Column(Float, nullable=False, default=0.0)
    issue_qty = Column(Float, nullable=False, default=0.0)
    final_qty = Column(Float, nullable=False, default=0.0)
    rejected_qty = Column(Float, nullable=False, default=0.0)
    unit = Column(String(20), nullable=False, default="Nos")
    machine_id = Column(Integer, ForeignKey("prod_machines.id"), nullable=True)
    machine_name = Column(String(150), nullable=True)
    customer_name = Column(String(200), nullable=True)
    challan_number = Column(String(100), nullable=True)
    vehicle_number = Column(String(60), nullable=True)
    dispatch_id = Column(Integer, nullable=True)
    remarks = Column(Text, nullable=True)
    created_by = Column(String(150), nullable=True)
    updated_by = Column(String(150), nullable=True)
    created_at = Column(DateTime, server_default=func.now())
    updated_at = Column(DateTime, server_default=func.now(), onupdate=func.now())



class DCPDispatch(Base):
    __tablename__ = "dcp_dispatches"

    id = Column(Integer, primary_key=True, index=True)
    dispatch_date = Column(Date, nullable=False, index=True)
    customer_name = Column(String(200), nullable=False)
    customer_po_number = Column(String(100), nullable=True)
    product_name = Column(String(200), nullable=False, default="DCP Anchor")
    product_size = Column(String(100), nullable=False, index=True)
    batch_number = Column(String(100), nullable=False, default="", index=True)
    dispatch_qty = Column(Float, nullable=False, default=0)
    pending_qty = Column(Float, nullable=False, default=0)
    vehicle_number = Column(String(60), nullable=True)
    transporter_name = Column(String(150), nullable=True)
    challan_number = Column(String(100), nullable=True)
    remarks = Column(Text, nullable=True)
    created_by = Column(String(150), nullable=True)
    created_at = Column(DateTime, server_default=func.now())


# ---------------------------------------------------------------------------
# GATE PASS MANAGEMENT (Store Purchase / Work Orders Workspace)
# ---------------------------------------------------------------------------

class GatePass(Base):
    __tablename__ = "gate_passes"

    id = Column(Integer, primary_key=True, index=True)
    gate_pass_no = Column(String(80), nullable=False, unique=True, index=True)
    gate_pass_date = Column(Date, nullable=False, index=True)
    company_name = Column(String(250), nullable=False)
    gate_pass_type = Column(String(30), nullable=False, index=True)  # Returnable | Non-Returnable

    # Sending details
    party_company_name = Column(String(250), nullable=True)
    party_gstin = Column(String(30), nullable=True)
    reason_for_sending = Column(Text, nullable=True)
    purchase_ref_no = Column(String(120), nullable=True)
    reference_date = Column(Date, nullable=True)
    vehicle_no = Column(String(60), nullable=True)
    contact_number = Column(String(60), nullable=True)
    material_received_by = Column(String(150), nullable=True)
    prepared_by_signature = Column(Text, nullable=True)  # Data URI (drawn/uploaded signature)

    # Exit details
    exit_through = Column(String(60), nullable=False, default="Hand Carry")
    courier_company_name = Column(String(150), nullable=True)
    awb_tracking_no = Column(String(120), nullable=True)
    parcel_dispatch_date = Column(Date, nullable=True)

    # Returnable workflow fields
    expected_return_date = Column(Date, nullable=True, index=True)
    return_within_days = Column(Integer, nullable=True)
    return_remarks = Column(Text, nullable=True)
    actual_return_date = Column(Date, nullable=True)

    # Non-Returnable / Closing fields
    dispatch_date = Column(Date, nullable=True)
    dispatch_remarks = Column(Text, nullable=True)
    closed_at = Column(DateTime, nullable=True)
    closed_by = Column(String(150), nullable=True)

    # Quantities & status
    total_qty = Column(Float, nullable=False, default=0)
    total_returned_qty = Column(Float, nullable=False, default=0)
    pending_qty = Column(Float, nullable=False, default=0)
    status = Column(String(40), nullable=False, default="Issued / Return Pending", index=True)
    is_locked = Column(Boolean, nullable=False, default=False)

    # Separate Approval Workflow (configured by Super Admin)
    approval_status = Column(String(30), nullable=False, default="Pending", index=True)  # Pending | Approved | Rejected
    store_manager_user_id = Column(Integer, ForeignKey("users.id"), nullable=True)
    store_manager_name = Column(String(150), nullable=True)
    store_manager_status = Column(String(30), nullable=False, default="Pending")  # Pending | Approved | Rejected
    store_manager_approved_at = Column(DateTime, nullable=True)
    store_manager_signature = Column(Text, nullable=True)

    authorized_user_id = Column(Integer, ForeignKey("users.id"), nullable=True)
    authorized_name = Column(String(150), nullable=True)
    authorized_status = Column(String(30), nullable=False, default="Pending")  # Pending | Approved | Rejected
    authorized_approved_at = Column(DateTime, nullable=True)
    authorized_signature = Column(Text, nullable=True)

    # Ownership & timestamps (IST managed in application layer)
    created_by_id = Column(Integer, ForeignKey("users.id"), nullable=True)
    created_by_name = Column(String(150), nullable=True)
    updated_by_name = Column(String(150), nullable=True)
    created_at = Column(DateTime, server_default=func.now())
    updated_at = Column(DateTime, server_default=func.now(), onupdate=func.now())


class GatePassItem(Base):
    __tablename__ = "gate_pass_items"

    id = Column(Integer, primary_key=True, index=True)
    gate_pass_id = Column(Integer, ForeignKey("gate_passes.id", ondelete="CASCADE"), nullable=False, index=True)
    s_no = Column(Integer, nullable=False, default=1)
    material_description = Column(Text, nullable=False)
    quantity = Column(Float, nullable=False, default=0)
    unit = Column(String(40), nullable=False, default="Nos")
    approx_value = Column(Float, nullable=False, default=0)
    remarks = Column(Text, nullable=True)


class GatePassReturn(Base):
    __tablename__ = "gate_pass_returns"

    id = Column(Integer, primary_key=True, index=True)
    gate_pass_id = Column(Integer, ForeignKey("gate_passes.id", ondelete="CASCADE"), nullable=False, index=True)
    return_date = Column(Date, nullable=False, index=True)
    returned_qty = Column(Float, nullable=False, default=0)
    pending_after_return = Column(Float, nullable=False, default=0)
    material_received_by = Column(String(150), nullable=True)
    remarks = Column(Text, nullable=True)
    created_by_id = Column(Integer, ForeignKey("users.id"), nullable=True)
    created_by_name = Column(String(150), nullable=True)
    created_at = Column(DateTime, server_default=func.now())


class GatePassApprovalConfig(Base):
    __tablename__ = "gate_pass_approval_config"

    id = Column(Integer, primary_key=True, index=True)
    number_prefix = Column(String(30), nullable=False, default="GP")
    next_sequence_override = Column(Integer, nullable=True)
    prepared_by_1_user_id = Column(Integer, ForeignKey("users.id"), nullable=True)
    prepared_by_1_name = Column(String(150), nullable=True)
    prepared_by_1_signature = Column(Text, nullable=True)
    prepared_by_2_user_id = Column(Integer, ForeignKey("users.id"), nullable=True)
    prepared_by_2_name = Column(String(150), nullable=True)
    prepared_by_2_signature = Column(Text, nullable=True)
    store_manager_user_id = Column(Integer, ForeignKey("users.id"), nullable=True)
    store_manager_name = Column(String(150), nullable=True)
    store_manager_signature = Column(Text, nullable=True)
    authorized_user_id = Column(Integer, ForeignKey("users.id"), nullable=True)
    authorized_name = Column(String(150), nullable=True)
    authorized_signature = Column(Text, nullable=True)
    updated_by_name = Column(String(150), nullable=True)
    updated_at = Column(DateTime, server_default=func.now(), onupdate=func.now())


class GatePassAuditLog(Base):
    __tablename__ = "gate_pass_audit_logs"

    id = Column(Integer, primary_key=True, index=True)
    gate_pass_id = Column(Integer, ForeignKey("gate_passes.id", ondelete="CASCADE"), nullable=False, index=True)
    action = Column(String(60), nullable=False)
    summary = Column(Text, nullable=True)
    old_values_json = Column(Text, nullable=True)
    new_values_json = Column(Text, nullable=True)
    reason = Column(Text, nullable=True)
    performed_by = Column(String(150), nullable=True)
    created_at = Column(DateTime, server_default=func.now())


