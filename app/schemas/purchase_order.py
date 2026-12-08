from pydantic import BaseModel, computed_field
from datetime import datetime
from typing import Optional, List
from app.schemas.base import UTCDatetime, OptUTCDatetime

class POLineItemBase(BaseModel):
    item: str
    quantity: float = 0
    delivered_quantity: float = 0
    uom: str = "Nos"
    unit_price: float = 0
    gst: Optional[str] = "0"
    freight: float = 0

class POLineItemCreate(POLineItemBase):
    id: Optional[int] = None

class POLineItemOut(POLineItemBase):
    id: int
    
    @computed_field
    @property
    def pending_quantity(self) -> float:
        return round(max(0, self.quantity - self.delivered_quantity), 10)

    @computed_field
    @property
    def subtotal(self) -> float:
        return self.quantity * self.unit_price

    @computed_field
    @property
    def gst_rate(self) -> float:
        if self.gst is None or self.gst.strip() in ("", "0"):
            return 0.0
        if self.gst.startswith("₹"):
            return 0.0
        cleaned = self.gst.replace("%", "").strip()
        try:
            return float(cleaned)
        except ValueError:
            return 0.0

    @computed_field
    @property
    def gst_amount(self) -> float:
        if self.gst and self.gst.startswith("₹"):
            cleaned = self.gst.replace("₹", "").replace(",", "").strip()
            try:
                return float(cleaned)
            except ValueError:
                return 0.0
        return self.subtotal * self.gst_rate / 100

    @computed_field
    @property
    def grand_total(self) -> float:
        return self.subtotal + self.gst_amount + self.freight

    model_config = {"from_attributes": True}

class PurchaseOrderBase(BaseModel):
    client_name: str
    po_number: str
    project: Optional[str] = None
    project_id: Optional[int] = None
    location: Optional[str] = None
    gst: Optional[str] = "0"
    freight: float = 0
    freight_gst_type: Optional[str] = "Without GST"
    payment_terms: Optional[str] = None
    po_date: Optional[datetime] = None
    validity_date: Optional[datetime] = None
    ship_to: Optional[str] = None
    bill_to: Optional[str] = None
    file_url: Optional[str] = None
    remark: Optional[str] = None

class PurchaseOrderCreate(PurchaseOrderBase):
    created_by: Optional[str] = None
    line_items: List[POLineItemCreate] = []

class PurchaseOrderUpdate(BaseModel):
    client_name: Optional[str] = None
    po_number: Optional[str] = None
    project: Optional[str] = None
    project_id: Optional[int] = None
    location: Optional[str] = None
    gst: Optional[str] = None
    freight: Optional[float] = None
    freight_gst_type: Optional[str] = None
    payment_terms: Optional[str] = None
    po_date: Optional[datetime] = None
    validity_date: Optional[datetime] = None
    ship_to: Optional[str] = None
    bill_to: Optional[str] = None
    file_url: Optional[str] = None
    remark: Optional[str] = None
    last_updated_by: Optional[str] = None
    line_items: Optional[List[POLineItemCreate]] = None


class PurchaseOrderShortClose(BaseModel):
    remark: Optional[str] = None
    user: Optional[str] = None

class PurchaseOrderOut(PurchaseOrderBase):
    id: int
    created_at: UTCDatetime
    created_by: Optional[str] = None
    last_opened_at: Optional[UTCDatetime] = None
    last_opened_by: Optional[str] = None
    last_updated_at: Optional[UTCDatetime] = None
    last_updated_by: Optional[str] = None
    line_items: List[POLineItemOut] = []
    short_closed: bool = False
    short_closed_at: Optional[datetime] = None
    short_closed_by: Optional[str] = None
    short_closed_remark: Optional[str] = None
    # True only on the response to PUT /{po_id} when nothing actually
    # differed from what was already stored — lets the frontend show "No
    # changes to save" instead of a misleading "Updated" toast. Always
    # False on every other response (GET, POST, etc).
    no_changes: bool = False

    @computed_field
    @property
    def item(self) -> str:
        if self.line_items:
            return ", ".join(li.item for li in self.line_items)
        return ""

    @computed_field
    @property
    def uom(self) -> str:
        return self.line_items[0].uom if self.line_items else "Nos"

    @computed_field
    @property
    def total_quantity(self) -> float:
        if self.line_items:
            return sum(li.quantity for li in self.line_items)
        return 0

    @computed_field
    @property
    def delivered_quantity(self) -> float:
        if self.line_items:
            return sum(li.delivered_quantity for li in self.line_items)
        return 0

    @computed_field
    @property
    def pending_quantity(self) -> float:
        if getattr(self, "short_closed", False):
            return 0.0
        return round(max(0, self.total_quantity - self.delivered_quantity), 10)

    @computed_field
    @property
    def gst_rate(self) -> float:
        if self.gst is None or self.gst.strip() in ("", "0"):
            return 0.0
        if self.gst.startswith("₹"):
            return 0.0
        cleaned = self.gst.replace("%", "").strip()
        try:
            return float(cleaned)
        except ValueError:
            return 0.0

    @computed_field
    @property
    def delivery_status(self) -> str:
        if self.short_closed:
            return "Short Closed"
        if self.delivered_quantity <= 0:
            return "Not Delivered"
        elif self.delivered_quantity >= self.total_quantity:
            return "Delivered"
        return "Partial"

    @computed_field
    @property
    def subtotal(self) -> float:
        if self.line_items:
            return sum(li.quantity * li.unit_price for li in self.line_items)
        return 0

    freight_gst_type: str = "Without GST"

    @computed_field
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

    @computed_field
    @property
    def freight_gst_amount(self) -> float:
        if (self.freight_gst_type or "").strip() == "With GST" and (self.freight or 0) > 0:
            return (self.freight or 0) * self.effective_freight_gst_rate / 100
        return 0.0

    @computed_field
    @property
    def gst_amount(self) -> float:
        base_gst = 0.0
        # 1. Global GST explicitly set to "0" → no GST at all (ignore line items)
        if self.gst is not None and self.gst.strip() == "0":
            base_gst = 0.0
        # 2. Global GST set to a non-zero value
        elif self.gst and self.gst.strip() != "":
            if self.gst.startswith("₹"):
                cleaned = self.gst.replace("₹", "").replace(",", "").strip()
                try:
                    base_gst = float(cleaned)
                except ValueError:
                    base_gst = 0.0
            else:
                base_gst = self.subtotal * self.gst_rate / 100
        # 3. Global GST not set at all → sum line item GST
        elif self.line_items:
            base_gst = sum(li.gst_amount for li in self.line_items)
        else:
            base_gst = 0.0
            
        return base_gst + self.freight_gst_amount

    @computed_field
    @property
    def grand_total(self) -> float:
        items_freight = sum(li.freight for li in self.line_items) if self.line_items else 0.0
        return self.subtotal + self.gst_amount + (self.freight or 0) + items_freight

    all_dispatches_marked: bool = False

    model_config = {"from_attributes": True}

