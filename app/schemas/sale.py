from pydantic import BaseModel, computed_field
from datetime import datetime, date
from typing import Optional, List
from app.models.models import PaymentStatus
from app.schemas.base import UTCDatetime, OptUTCDatetime
from app.utils.helpers import compute_line_taxable_and_gst, compute_sale_taxable_and_gst, compute_sale_grand_total


class SaleActivityCreate(BaseModel):
    action: str
    note: Optional[str] = None
    payment_status: Optional[str] = None
    by: Optional[str] = None


class SaleActivityOut(BaseModel):
    id: int
    sale_id: int
    action: str
    note: Optional[str] = None
    payment_status: Optional[str] = None
    at: UTCDatetime
    by: Optional[str] = None

    model_config = {"from_attributes": True}


class SaleDispatchItemCreate(BaseModel):
    item: str
    uom: str = "Nos"
    quantity: float
    subtotal: float = 0
    gst_amount: float = 0
    amount: float = 0


class SaleDispatchItemOut(BaseModel):
    id: int
    dispatch_id: int
    item: str
    uom: str
    quantity: float
    subtotal: float
    gst_amount: float
    amount: float

    model_config = {"from_attributes": True}


class SaleDispatchCreate(BaseModel):
    quantity: float
    uom: str = "Nos"
    subtotal: float = 0
    gst_amount: float = 0
    amount: float = 0
    invoice_number: Optional[str] = None
    e_way_bill_no: Optional[str] = None
    by: Optional[str] = None
    items: List[SaleDispatchItemCreate] = []


class SaleDispatchOut(BaseModel):
    id: int
    sale_id: int
    dispatched_at: UTCDatetime
    quantity: float
    uom: str
    subtotal: float
    gst_amount: float
    amount: float
    invoice_number: Optional[str] = None
    e_way_bill_no: Optional[str] = None
    by: Optional[str] = None
    items: List[SaleDispatchItemOut] = []

    model_config = {"from_attributes": True}


class SaleItemCreate(BaseModel):
    line_item_id: Optional[int] = None
    item: str
    uom: str = "Nos"
    quantity: float
    unit_price: float
    gst_rate: float = 0
    subtotal: float = 0.0
    gst_amount: float = 0.0
    total_amount: float = 0.0

class SaleItemOut(BaseModel):
    id: int
    line_item_id: Optional[int] = None
    item: str
    uom: str
    quantity: float
    unit_price: float
    gst_rate: float

    model_config = {"from_attributes": True}

    @computed_field
    @property
    def subtotal(self) -> float:
        taxable_amount, _ = compute_line_taxable_and_gst(self.quantity, self.unit_price, self.gst_rate)
        return taxable_amount

    @computed_field
    @property
    def gst_amount(self) -> float:
        _, gst_amount = compute_line_taxable_and_gst(self.quantity, self.unit_price, self.gst_rate)
        return gst_amount

    @computed_field
    @property
    def total_amount(self) -> float:
        taxable_amount, gst_amount = compute_line_taxable_and_gst(self.quantity, self.unit_price, self.gst_rate)
        return round(taxable_amount + gst_amount, 2)

class SaleCreate(BaseModel):
    po_id: int
    po_number: str
    invoice_number: Optional[str] = None
    invoice_date: Optional[date] = None
    client_name: str
    project: Optional[str] = None
    items: List[SaleItemCreate]
    subtotal: float
    gst_amount: float
    freight: float = 0
    freight_gst_type: Optional[str] = "Without GST"
    discounting_charges: float = 0
    discounting_gst_type: Optional[str] = "Without GST"
    grand_total: float
    payment_status: PaymentStatus = PaymentStatus.PENDING
    payment_note: Optional[str] = None
    invoice_url: Optional[str] = None
    e_way_bill_url: Optional[str] = None
    dispatch_from: Optional[str] = None
    ship_to: Optional[str] = None
    bill_to: Optional[str] = None
    dispatched_through: Optional[str] = None
    e_way_bill_no: Optional[str] = None
    buyers_order_no: Optional[str] = None
    payment_terms: Optional[str] = None
    hsn_code: Optional[str] = None
    created_by: Optional[str] = None

class SaleUpdate(BaseModel):
    invoice_number: Optional[str] = None
    invoice_date: Optional[date] = None
    payment_status: Optional[PaymentStatus] = None
    payment_note: Optional[str] = None
    invoice_url: Optional[str] = None
    e_way_bill_url: Optional[str] = None
    dispatch_from: Optional[str] = None
    ship_to: Optional[str] = None
    bill_to: Optional[str] = None
    dispatched_through: Optional[str] = None
    e_way_bill_no: Optional[str] = None
    buyers_order_no: Optional[str] = None
    payment_terms: Optional[str] = None
    delivery_status: Optional[str] = None
    delivery_challan_url: Optional[str] = None
    hsn_code: Optional[str] = None
    items: Optional[List[SaleItemCreate]] = None
    subtotal: Optional[float] = None
    gst_amount: Optional[float] = None
    freight: Optional[float] = None
    freight_gst_type: Optional[str] = None
    discounting_charges: Optional[float] = None
    discounting_gst_type: Optional[str] = None
    grand_total: Optional[float] = None
    updated_by: Optional[str] = None

class SaleOut(BaseModel):
    id: int
    po_id: int
    po_number: str
    invoice_number: Optional[str] = None
    invoice_date: Optional[date] = None
    client_name: str
    project: Optional[str] = None
    freight: float
    freight_gst_type: str = "Without GST"
    discounting_charges: float = 0
    discounting_gst_type: str = "Without GST"
    payment_status: PaymentStatus
    payment_note: Optional[str] = None
    created_at: UTCDatetime
    created_by: Optional[str] = None
    updated_at: Optional[UTCDatetime] = None
    updated_by: Optional[str] = None
    invoice_url: Optional[str] = None
    e_way_bill_url: Optional[str] = None
    dispatch_from: Optional[str] = None
    ship_to: Optional[str] = None
    bill_to: Optional[str] = None
    dispatched_through: Optional[str] = None
    e_way_bill_no: Optional[str] = None
    buyers_order_no: Optional[str] = None
    payment_terms: Optional[str] = None
    delivery_status: str = "Not Delivered"
    delivery_challan_url: Optional[str] = None
    hsn_code: Optional[str] = None
    items: List[SaleItemOut] = []
    activities: List[SaleActivityOut] = []
    dispatches: List[SaleDispatchOut] = []

    model_config = {"from_attributes": True}

    @computed_field
    @property
    def subtotal(self) -> float:
        taxable_amount, _ = compute_sale_taxable_and_gst(self.items)
        return taxable_amount

    @computed_field
    @property
    def effective_freight_gst_rate(self) -> float:
        if (self.freight_gst_type or "").strip() != "With GST":
            return 0.0
        if self.items:
            for item in self.items:
                if (item.gst_rate or 0) > 0:
                    return float(item.gst_rate)
        return 18.0

    @computed_field
    @property
    def freight_gst_amount(self) -> float:
        if (self.freight_gst_type or "").strip() == "With GST" and (self.freight or 0) > 0:
            return round((self.freight or 0) * self.effective_freight_gst_rate / 100, 2)
        return 0.0

    @computed_field
    @property
    def effective_discounting_gst_rate(self) -> float:
        if (self.discounting_gst_type or "").strip() != "With GST":
            return 0.0
        if self.items:
            for item in self.items:
                if (item.gst_rate or 0) > 0:
                    return float(item.gst_rate)
        return 18.0

    @computed_field
    @property
    def discounting_gst_amount(self) -> float:
        if (self.discounting_gst_type or "").strip() == "With GST" and (self.discounting_charges or 0) > 0:
            return round((self.discounting_charges or 0) * self.effective_discounting_gst_rate / 100, 2)
        return 0.0

    @computed_field
    @property
    def gst_amount(self) -> float:
        _, gst_amount = compute_sale_taxable_and_gst(self.items)
        return round(gst_amount + self.freight_gst_amount + self.discounting_gst_amount, 2)

    @computed_field
    @property
    def grand_total(self) -> float:
        return compute_sale_grand_total(self.subtotal, self.gst_amount, self.freight, self.discounting_charges)

    @computed_field
    @property
    def item(self) -> str:
        if self.items:
            return ", ".join(i.item for i in self.items)
        return ""

    @computed_field
    @property
    def dispatched_qty(self) -> float:
        return sum(i.quantity for i in self.items)

    @computed_field
    @property
    def invoice_urls(self) -> List[str]:
        return [url for url in (self.invoice_url or "").split(";") if url]

    @computed_field
    @property
    def e_way_bill_urls(self) -> List[str]:
        return [url for url in (self.e_way_bill_url or "").split(";") if url]

    @computed_field
    @property
    def delivery_challan_urls(self) -> List[str]:
        return [url for url in (self.delivery_challan_url or "").split(";") if url]

    @computed_field
    @property
    def unit_price(self) -> float:
        return self.items[0].unit_price if self.items else 0

    @computed_field
    @property
    def gst_rate(self) -> float:
        return self.items[0].gst_rate if self.items else 0

    @computed_field
    @property
    def uom(self) -> str:
        return self.items[0].uom if self.items else "Nos"
