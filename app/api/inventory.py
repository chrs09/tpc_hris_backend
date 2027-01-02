# app/api/inventory.py
#
# Inventory (phase 1: stock in). Models: app/models/inventory.py.
#
#   Setup      items (case pack, supplier article no., container +
#              deposit, selling price, reorder level) and locations
#              (warehouse / branch / store / truck)
#   Receiving  a supplier delivery receipt -- scan the photo
#              (app/services/delivery_receipt_parser.py) or type it,
#              save as a draft, Confirm posts the stock. Confirm needs a
#              location, every line matched to an item, and the lines to
#              add up to the printed total. Superadmin can void a
#              confirmed one (posts the reverse).
#   Moves      transfer, release to owner, return to supplier: post at
#              once. Count adjustment: waits for a superadmin.
#   Stock      on hand per item x location x owner x purpose, average
#              cost, movement history
#   Empties    containers on deposit per supplier: + received, - returned
#
# Quantities are stored in pieces; a case is pack_size pieces. Owner:
# a company in Administrator -> Companies, none = TPC's own stock.
# Storage-only stock can't be moved to sale; it leaves by release.
# Access: inventory.<page> module ticks (superadmin always).

from datetime import date, datetime, timedelta
from decimal import Decimal

from fastapi import APIRouter, Depends, File, HTTPException, Query, UploadFile
from pydantic import BaseModel
from sqlalchemy import func
from sqlalchemy.orm import Session

from app.core.database import get_db
from app.core.dependencies import require_role_or_module
from app.models.company import Company
from app.models.inventory import (
    LOCATION_KINDS, PURPOSES, InvDoc, InvDocLine, InvEmpty, InvItem, InvLocation, InvMovement,
    InvReceiving, InvReceivingLine,
)
from app.models.supplier import Supplier
from app.models.user import User
from app.models.vehicle_unit import VehicleUnit
from app.services import closing_period as closing
from app.utils.user_display import display_name

router = APIRouter(prefix="/inventory", tags=["Inventory"])

KEYS = ["inventory.stock", "inventory.receiving", "inventory.moves", "inventory.empties", "inventory.setup"]
_any = require_role_or_module(roles=[], module_key=KEYS)
_stock = require_role_or_module(roles=[], module_key="inventory.stock")
_receiving = require_role_or_module(roles=[], module_key="inventory.receiving")
_moves = require_role_or_module(roles=[], module_key="inventory.moves")
_empties = require_role_or_module(roles=[], module_key="inventory.empties")
_setup = require_role_or_module(roles=[], module_key="inventory.setup")

DOC_KINDS = {"transfer": "TR", "release": "RL", "return": "RT", "adjust": "ADJ"}
DOC_LABELS = {"transfer": "Transfer", "release": "Release to owner", "return": "Return to supplier",
              "adjust": "Count adjustment"}
PH = timedelta(hours=8)
TOTAL_TOLERANCE = 1.0  # pesos


def _today() -> date:
    return (datetime.utcnow() + PH).date()


def _is_super(user) -> bool:
    return str(getattr(user.role, "value", user.role)).lower() == "superadmin"


def _require_super(user):
    if not _is_super(user):
        raise HTTPException(status_code=403, detail="Only a superadmin can do this.")


def _f(v):
    return float(v) if v is not None else None


def rcv_no(r) -> str:
    return f"RCV-{r.id:05d}"


def doc_no(d) -> str:
    return f"{DOC_KINDS.get(d.kind, 'DOC')}-{d.id:05d}"


def _names(db, ids) -> dict:
    ids = {i for i in ids if i}
    if not ids:
        return {}
    return {u.id: display_name(u) for u in db.query(User).filter(User.id.in_(ids)).all()}


def _companies(db) -> dict:
    return {c.id: c.name for c in db.query(Company.id, Company.name)}


def owner_label(company_id, companies) -> str:
    return companies.get(company_id, f"Company #{company_id}") if company_id else "TPC (own)"


def _pieces(qty, uom, item) -> int:
    pcs = float(qty or 0) * (item.pack_size or 1) if uom == "case" else float(qty or 0)
    if abs(pcs - round(pcs)) > 1e-6:
        raise HTTPException(status_code=400, detail=f"{item.name}: the quantity must come to whole pieces.")
    return int(round(pcs))


def balance(db, item_id, location_id, owner_company_id, purpose) -> int:
    q = db.query(func.coalesce(func.sum(InvMovement.qty), 0)).filter(
        InvMovement.item_id == item_id, InvMovement.location_id == location_id,
        InvMovement.purpose == purpose,
    )
    q = q.filter(InvMovement.owner_company_id.is_(None)) if owner_company_id is None else q.filter(
        InvMovement.owner_company_id == owner_company_id)
    return int(q.scalar() or 0)


def average_costs(db, item_ids=None) -> dict:
    """(item_id, owner_company_id) -> average cost per piece over its
    stock-in (voids take theirs back out)."""
    q = db.query(
        InvMovement.item_id, InvMovement.owner_company_id,
        func.sum(InvMovement.qty * InvMovement.unit_cost), func.sum(InvMovement.qty),
    ).filter(InvMovement.unit_cost.isnot(None))
    if item_ids:
        q = q.filter(InvMovement.item_id.in_(list(item_ids)))
    out = {}
    for item_id, owner, value, qty in q.group_by(InvMovement.item_id, InvMovement.owner_company_id):
        if qty:
            out[(item_id, owner)] = float(value or 0) / float(qty)
    return out


def _post(db, user, *, item_id, location_id, owner, purpose, qty, kind, source, source_id, ref_no,
          day, unit_cost=None):
    db.add(InvMovement(
        item_id=item_id, location_id=location_id, owner_company_id=owner, purpose=purpose, qty=qty,
        unit_cost=unit_cost, kind=kind, source=source, source_id=source_id, ref_no=ref_no, day=day,
        created_by_user_id=user.id,
    ))


def _check_purpose(p):
    if p not in PURPOSES:
        raise HTTPException(status_code=400, detail="Purpose must be for sale or storage only.")


def _qty_text(pcs, item) -> str:
    pack = item.pack_size or 1
    if pack <= 1:
        return f"{pcs:,} {item.piece_label}"
    cases, rest = divmod(abs(pcs), pack)
    sign = "-" if pcs < 0 else ""
    parts = [f"{cases:,} {item.case_label}"] if cases else []
    if rest:
        parts.append(f"{rest} {item.piece_label}")
    return sign + (" + ".join(parts) or f"0 {item.piece_label}")


# ------------------------------------------------------------------ meta

@router.get("/meta")
def meta(db: Session = Depends(get_db), user=Depends(_any)):
    return {
        "is_superadmin": _is_super(user),
        "purposes": [{"value": "sale", "label": "For sale"}, {"value": "storage", "label": "Storage only"}],
        "location_kinds": list(LOCATION_KINDS),
        "locations": [_location(loc) for loc in db.query(InvLocation).order_by(InvLocation.name)],
        "items": [_item(i) for i in db.query(InvItem).order_by(InvItem.name)],
        "companies": [{"id": c.id, "name": c.name} for c in db.query(Company).filter(Company.is_active.is_(True)).order_by(Company.name)],
        "suppliers": [{"id": s.id, "name": s.name} for s in db.query(Supplier).filter(Supplier.is_active.is_(True)).order_by(Supplier.name)],
        "vehicles": [{"id": v.id, "plate_number": v.plate_number} for v in db.query(VehicleUnit).filter(VehicleUnit.is_active.is_(True)).order_by(VehicleUnit.plate_number)],
    }


# ----------------------------------------------------------------- setup

def _item(i: InvItem) -> dict:
    return {
        "id": i.id, "code": i.code, "name": i.name, "category": i.category,
        "supplier_id": i.supplier_id, "supplier_name": i.supplier.name if i.supplier else None,
        "supplier_article_no": i.supplier_article_no, "pack_size": i.pack_size or 1,
        "case_label": i.case_label, "piece_label": i.piece_label,
        "is_container": bool(i.is_container), "deposit_amount": _f(i.deposit_amount),
        "container_item_id": i.container_item_id, "selling_price": _f(i.selling_price),
        "reorder_level": i.reorder_level, "is_active": bool(i.is_active),
    }


def _location(loc: InvLocation) -> dict:
    return {
        "id": loc.id, "name": loc.name, "kind": loc.kind, "vehicle_unit_id": loc.vehicle_unit_id,
        "plate_number": loc.vehicle_unit.plate_number if loc.vehicle_unit else None,
        "address": loc.address, "is_active": bool(loc.is_active),
    }


class ItemIn(BaseModel):
    code: str | None = None
    name: str
    category: str | None = None
    supplier_id: int | None = None
    supplier_article_no: str | None = None
    pack_size: int = 1
    case_label: str = "case"
    piece_label: str = "pc"
    is_container: bool = False
    deposit_amount: float | None = None
    container_item_id: int | None = None
    selling_price: float | None = None
    reorder_level: int | None = None
    is_active: bool = True


def _apply_item(db, item: InvItem, p: ItemIn):
    name = (p.name or "").strip()
    if not name:
        raise HTTPException(status_code=400, detail="Give the item a name.")
    if p.pack_size < 1:
        raise HTTPException(status_code=400, detail="Pieces per case must be 1 or more.")
    code = (p.code or "").strip() or None
    if code and db.query(InvItem.id).filter(InvItem.code == code, InvItem.id != (item.id or 0)).first():
        raise HTTPException(status_code=400, detail=f"Item code {code} is already used.")
    if p.container_item_id and p.container_item_id == item.id:
        raise HTTPException(status_code=400, detail="An item can't be its own container.")
    item.code, item.name, item.category = code, name, (p.category or "").strip() or None
    item.supplier_id = p.supplier_id
    item.supplier_article_no = (p.supplier_article_no or "").strip() or None
    item.pack_size = p.pack_size
    item.case_label = (p.case_label or "case").strip() or "case"
    item.piece_label = (p.piece_label or "pc").strip() or "pc"
    item.is_container = p.is_container
    item.deposit_amount = p.deposit_amount if p.is_container else None
    item.container_item_id = None if p.is_container else p.container_item_id
    item.selling_price = p.selling_price
    item.reorder_level = p.reorder_level
    item.is_active = p.is_active


@router.post("/items")
def create_item(p: ItemIn, db: Session = Depends(get_db), user=Depends(_setup)):
    item = InvItem(created_by_user_id=user.id)
    _apply_item(db, item, p)
    db.add(item)
    db.commit()
    db.refresh(item)
    return _item(item)


@router.put("/items/{item_id}")
def update_item(item_id: int, p: ItemIn, db: Session = Depends(get_db), _user=Depends(_setup)):
    item = db.get(InvItem, item_id)
    if item is None:
        raise HTTPException(status_code=404, detail="Item not found.")
    moved = db.query(InvMovement.id).filter(InvMovement.item_id == item.id).first() is not None
    if moved and p.pack_size != (item.pack_size or 1):
        raise HTTPException(status_code=400, detail="Pieces per case can't change once the item has stock records.")
    _apply_item(db, item, p)
    db.commit()
    db.refresh(item)
    return _item(item)


class LocationIn(BaseModel):
    name: str
    kind: str = "warehouse"
    vehicle_unit_id: int | None = None
    address: str | None = None
    is_active: bool = True


def _apply_location(db, loc: InvLocation, p: LocationIn):
    name = (p.name or "").strip()
    if not name:
        raise HTTPException(status_code=400, detail="Give the location a name.")
    if p.kind not in LOCATION_KINDS:
        raise HTTPException(status_code=400, detail="Pick warehouse, branch, store or truck.")
    if p.kind == "truck" and not p.vehicle_unit_id:
        raise HTTPException(status_code=400, detail="Pick the truck.")
    if db.query(InvLocation.id).filter(InvLocation.name == name, InvLocation.id != (loc.id or 0)).first():
        raise HTTPException(status_code=400, detail=f"There's already a location named {name}.")
    loc.name, loc.kind = name, p.kind
    loc.vehicle_unit_id = p.vehicle_unit_id if p.kind == "truck" else None
    loc.address = (p.address or "").strip() or None
    loc.is_active = p.is_active


@router.post("/locations")
def create_location(p: LocationIn, db: Session = Depends(get_db), _user=Depends(_setup)):
    loc = InvLocation()
    _apply_location(db, loc, p)
    db.add(loc)
    db.commit()
    db.refresh(loc)
    return _location(loc)


@router.put("/locations/{location_id}")
def update_location(location_id: int, p: LocationIn, db: Session = Depends(get_db), _user=Depends(_setup)):
    loc = db.get(InvLocation, location_id)
    if loc is None:
        raise HTTPException(status_code=404, detail="Location not found.")
    _apply_location(db, loc, p)
    db.commit()
    db.refresh(loc)
    return _location(loc)


# ------------------------------------------------------------- receiving

class RcvLineIn(BaseModel):
    kind: str = "item"  # item / container / return
    item_id: int | None = None
    article_no: str | None = None
    description: str | None = None
    qty: float = 0
    uom: str = "case"
    unit_price: float | None = None
    discount: float | None = None
    note: str | None = None
    flagged: bool = False


class RcvIn(BaseModel):
    supplier_id: int | None = None
    supplier_name: str | None = None
    dr_no: str | None = None
    order_no: str | None = None
    po_no: str | None = None
    load_no: str | None = None
    sales_route: str | None = None
    doc_date: date | None = None
    payment_terms: str | None = None
    location_id: int | None = None
    owner_company_id: int | None = None
    purpose: str = "sale"
    receipt_total: float | None = None
    photo_url: str | None = None
    scan_text: str | None = None
    flagged: list[str] = []
    notes: str | None = None
    lines: list[RcvLineIn] = []


def _line_amount(ln) -> float | None:
    """What the line adds to the total: qty x (price - discount)."""
    if ln.unit_price is None:
        return None
    return round(float(ln.qty or 0) * (float(ln.unit_price) - float(ln.discount or 0)), 2)


def _rcv_total(r: InvReceiving) -> float:
    return round(sum(float(ln.amount or 0) for ln in r.lines if ln.kind in ("item", "container")), 2)


def _serialize_rcv(db, r: InvReceiving, companies=None, users=None, full=False) -> dict:
    companies = companies if companies is not None else _companies(db)
    users = users if users is not None else _names(db, [r.created_by_user_id, r.confirmed_by_user_id, r.voided_by_user_id])
    loc = db.get(InvLocation, r.location_id) if r.location_id else None
    out = {
        "id": r.id, "number": rcv_no(r), "status": r.status,
        "supplier_id": r.supplier_id, "supplier_name": r.supplier_name, "dr_no": r.dr_no,
        "order_no": r.order_no, "po_no": r.po_no, "load_no": r.load_no, "sales_route": r.sales_route,
        "doc_date": r.doc_date.isoformat() if r.doc_date else None, "payment_terms": r.payment_terms,
        "location_id": r.location_id, "location_name": loc.name if loc else None,
        "owner_company_id": r.owner_company_id, "owner_name": owner_label(r.owner_company_id, companies),
        "purpose": r.purpose, "receipt_total": _f(r.receipt_total), "total": _rcv_total(r),
        "photo_url": r.photo_url, "flagged": [x for x in (r.flagged or "").split(",") if x],
        "notes": r.notes, "line_count": len(r.lines),
        "created_by": users.get(r.created_by_user_id), "created_at": r.created_at.isoformat() if r.created_at else None,
        "confirmed_by": users.get(r.confirmed_by_user_id),
        "confirmed_at": r.confirmed_at.isoformat() if r.confirmed_at else None,
        "voided_by": users.get(r.voided_by_user_id), "void_reason": r.void_reason,
    }
    if full:
        out["scan_text"] = r.scan_text
        out["lines"] = [{
            "id": ln.id, "kind": ln.kind, "item_id": ln.item_id,
            "item_name": ln.item.name if ln.item else None,
            "pack_size": (ln.item.pack_size or 1) if ln.item else 1,
            "article_no": ln.article_no, "description": ln.description, "qty": _f(ln.qty), "uom": ln.uom,
            "unit_price": _f(ln.unit_price), "discount": _f(ln.discount), "amount": _f(ln.amount),
            "note": ln.note, "flagged": bool(ln.flagged),
        } for ln in r.lines]
    return out


def _apply_rcv(db, r: InvReceiving, p: RcvIn):
    _check_purpose(p.purpose)
    closing.ensure_open(db, p.doc_date, "a receiving")
    if p.supplier_id and not db.get(Supplier, p.supplier_id):
        raise HTTPException(status_code=400, detail="Supplier not found.")
    sup = db.get(Supplier, p.supplier_id) if p.supplier_id else None
    for attr in ("dr_no", "order_no", "po_no", "load_no", "sales_route", "payment_terms", "notes", "photo_url", "scan_text"):
        val = getattr(p, attr)
        setattr(r, attr, (val.strip() or None) if isinstance(val, str) else val)
    r.supplier_id = p.supplier_id
    r.supplier_name = sup.name if sup else ((p.supplier_name or "").strip() or None)
    r.doc_date, r.location_id, r.owner_company_id = p.doc_date, p.location_id, p.owner_company_id
    r.purpose, r.receipt_total = p.purpose, p.receipt_total
    r.flagged = ",".join(p.flagged) or None
    r.lines.clear()
    for n, ln in enumerate(p.lines):
        if ln.kind not in ("item", "container", "return"):
            raise HTTPException(status_code=400, detail="Unknown line kind.")
        r.lines.append(InvReceivingLine(
            kind=ln.kind, item_id=ln.item_id, article_no=(ln.article_no or "").strip() or None,
            description=(ln.description or "").strip()[:255] or None, qty=ln.qty or 0,
            uom="pc" if ln.uom == "pc" else "case", unit_price=ln.unit_price, discount=ln.discount,
            amount=_line_amount(ln) if ln.kind != "return" else None, note=(ln.note or "").strip()[:255] or None,
            flagged=ln.flagged, sort=n,
        ))


@router.get("/receivings")
def list_receivings(
    status: str | None = None,
    db: Session = Depends(get_db),
    _user=Depends(_receiving),
):
    q = db.query(InvReceiving)
    if status:
        q = q.filter(InvReceiving.status == status)
    rows = q.order_by(InvReceiving.id.desc()).limit(500).all()
    companies = _companies(db)
    users = _names(db, [x for r in rows for x in (r.created_by_user_id, r.confirmed_by_user_id, r.voided_by_user_id)])
    return [_serialize_rcv(db, r, companies, users) for r in rows]


@router.get("/receivings/{rcv_id}")
def get_receiving(rcv_id: int, db: Session = Depends(get_db), _user=Depends(_receiving)):
    r = db.get(InvReceiving, rcv_id)
    if r is None:
        raise HTTPException(status_code=404, detail="Receiving not found.")
    return _serialize_rcv(db, r, full=True)


@router.post("/receivings")
def create_receiving(p: RcvIn, db: Session = Depends(get_db), user=Depends(_receiving)):
    r = InvReceiving(status="draft", created_by_user_id=user.id)
    _apply_rcv(db, r, p)
    db.add(r)
    db.commit()
    db.refresh(r)
    return _serialize_rcv(db, r, full=True)


@router.put("/receivings/{rcv_id}")
def update_receiving(rcv_id: int, p: RcvIn, db: Session = Depends(get_db), _user=Depends(_receiving)):
    r = db.get(InvReceiving, rcv_id)
    if r is None:
        raise HTTPException(status_code=404, detail="Receiving not found.")
    if r.status != "draft":
        raise HTTPException(status_code=400, detail="Only a draft can be changed.")
    _apply_rcv(db, r, p)
    db.commit()
    db.refresh(r)
    return _serialize_rcv(db, r, full=True)


@router.delete("/receivings/{rcv_id}")
def delete_receiving(rcv_id: int, db: Session = Depends(get_db), _user=Depends(_receiving)):
    r = db.get(InvReceiving, rcv_id)
    if r is None:
        raise HTTPException(status_code=404, detail="Receiving not found.")
    if r.status != "draft":
        raise HTTPException(status_code=400, detail="Only a draft can be deleted. Void a confirmed one.")
    db.delete(r)
    db.commit()
    return {"ok": True}


def confirm_problems(db, r: InvReceiving) -> list[str]:
    problems = []
    if not r.location_id:
        problems.append("Pick where the stock goes (location).")
    if not r.supplier_id and not r.supplier_name:
        problems.append("Pick the supplier.")
    goods = [ln for ln in r.lines if ln.kind == "item"]
    if not goods:
        problems.append("Add at least one item line.")
    for ln in r.lines:
        if ln.kind in ("item", "container") and not ln.item_id:
            problems.append(f"Match line {ln.article_no or ln.description or ln.sort + 1} to an item.")
        if ln.kind in ("item", "container") and float(ln.qty or 0) <= 0:
            problems.append(f"Line {ln.article_no or ln.sort + 1}: quantity must be more than 0.")
        if ln.kind == "container" and ln.item and not ln.item.is_container:
            problems.append(f"Line {ln.article_no or ln.sort + 1}: {ln.item.name} isn't set up as a container.")
    if r.receipt_total is not None and abs(_rcv_total(r) - float(r.receipt_total)) > TOTAL_TOLERANCE:
        problems.append(
            f"Lines add up to ₱{_rcv_total(r):,.2f} but the receipt says ₱{float(r.receipt_total):,.2f}."
        )
    if r.dr_no:
        dup = db.query(InvReceiving.id).filter(
            InvReceiving.id != r.id, InvReceiving.status == "confirmed", InvReceiving.dr_no == r.dr_no,
            (InvReceiving.supplier_id == r.supplier_id) if r.supplier_id else (InvReceiving.supplier_name == r.supplier_name),
        ).first()
        if dup:
            problems.append(f"Delivery receipt {r.dr_no} from this supplier is already received ({rcv_no(db.get(InvReceiving, dup[0]))}).")
    return problems


@router.post("/receivings/{rcv_id}/confirm")
def confirm_receiving(rcv_id: int, db: Session = Depends(get_db), user=Depends(_receiving)):
    r = db.get(InvReceiving, rcv_id)
    if r is None:
        raise HTTPException(status_code=404, detail="Receiving not found.")
    if r.status != "draft":
        raise HTTPException(status_code=400, detail="This receiving is already confirmed.")
    problems = confirm_problems(db, r)
    if problems:
        raise HTTPException(status_code=400, detail=" ".join(problems))
    day = r.doc_date or _today()
    closing.ensure_open(db, day, "a receiving")
    ref = rcv_no(r)
    for ln in r.lines:
        if ln.kind == "item":
            item = ln.item
            pcs = _pieces(ln.qty, ln.uom, item)
            per = None
            if ln.unit_price is not None:
                each = float(ln.unit_price) - float(ln.discount or 0)  # net of cash discount
                per = Decimal(str(each / ((item.pack_size or 1) if ln.uom == "case" else 1))).quantize(Decimal("0.0001"))
            _post(db, user, item_id=item.id, location_id=r.location_id, owner=r.owner_company_id,
                  purpose=r.purpose, qty=pcs, kind="receive", source="receiving", source_id=r.id,
                  ref_no=ref, day=day, unit_cost=per)
        elif ln.kind == "container":
            db.add(InvEmpty(
                supplier_id=r.supplier_id, supplier_name=r.supplier_name, item_id=ln.item_id,
                qty=int(round(float(ln.qty or 0))), deposit_each=ln.unit_price, source="receiving",
                source_id=r.id, ref_no=ref, note=ln.note, day=day, created_by_user_id=user.id,
            ))
    r.status, r.confirmed_by_user_id, r.confirmed_at = "confirmed", user.id, datetime.utcnow()
    db.commit()
    db.refresh(r)
    return _serialize_rcv(db, r, full=True)


class ReasonIn(BaseModel):
    reason: str | None = None


@router.post("/receivings/{rcv_id}/void")
def void_receiving(rcv_id: int, p: ReasonIn, db: Session = Depends(get_db), user=Depends(_receiving)):
    _require_super(user)
    r = db.get(InvReceiving, rcv_id)
    if r is None:
        raise HTTPException(status_code=404, detail="Receiving not found.")
    if r.status != "confirmed":
        raise HTTPException(status_code=400, detail="Only a confirmed receiving can be voided.")
    closing.ensure_open(db, r.doc_date or r.confirmed_at, "a receiving")
    reason = (p.reason or "").strip()
    if not reason:
        raise HTTPException(status_code=400, detail="Say why it's voided.")
    posted = db.query(InvMovement).filter(InvMovement.source == "receiving", InvMovement.source_id == r.id,
                                          InvMovement.kind == "receive").all()
    for m in posted:
        have = balance(db, m.item_id, m.location_id, m.owner_company_id, m.purpose)
        if have < m.qty:
            item = db.get(InvItem, m.item_id)
            raise HTTPException(status_code=400, detail=(
                f"Can't void: only {_qty_text(have, item)} of {item.name} is left there "
                f"(this receiving added {_qty_text(m.qty, item)}). Move it back first."))
    given = db.query(InvEmpty).filter(InvEmpty.source == "receiving", InvEmpty.source_id == r.id).all()
    for e in given:
        key = _sup_key(e.supplier_id, e.supplier_name)
        owed = sum(x.qty for x in db.query(InvEmpty).filter(InvEmpty.item_id == e.item_id).all()
                   if _sup_key(x.supplier_id, x.supplier_name) == key)
        if owed < e.qty:
            raise HTTPException(status_code=400, detail=(
                f"Can't void: some of its {e.qty} empties were already returned (only {owed} still owed)."))
    day = _today()
    for m in posted:
        _post(db, user, item_id=m.item_id, location_id=m.location_id, owner=m.owner_company_id,
              purpose=m.purpose, qty=-m.qty, kind="receive_void", source="receiving", source_id=r.id,
              ref_no=rcv_no(r), day=day, unit_cost=m.unit_cost)
    for e in given:
        db.add(InvEmpty(supplier_id=e.supplier_id, supplier_name=e.supplier_name, item_id=e.item_id, qty=-e.qty,
                        deposit_each=e.deposit_each, source="void", source_id=r.id, ref_no=rcv_no(r),
                        note=f"Voided: {reason}"[:255], day=day, created_by_user_id=user.id))
    r.status, r.voided_by_user_id, r.voided_at, r.void_reason = "voided", user.id, datetime.utcnow(), reason
    db.commit()
    db.refresh(r)
    return _serialize_rcv(db, r, full=True)


@router.post("/receivings/scan")
async def scan_receiving(photo: UploadFile = File(...), db: Session = Depends(get_db), _user=Depends(_receiving)):
    """Read a delivery receipt photo into a draft (not saved): header,
    lines matched to items by the supplier's article no., flagged fields."""
    if photo.content_type not in ("image/jpeg", "image/png", "image/webp"):
        raise HTTPException(status_code=400, detail="Use a JPEG, PNG or WebP photo.")
    data = await photo.read()
    if not data:
        raise HTTPException(status_code=400, detail="The photo is empty.")
    from app.services.delivery_receipt_parser import match_supplier, parse
    from app.services.expense_ocr_service import ExpenseOCRService
    from app.services.file_service import FileService

    try:
        read = ExpenseOCRService.extract_receipt(data)
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(status_code=500, detail=f"Couldn't read the photo: {exc}") from exc
    parsed = parse(read.get("lines") or [])
    text = read.get("raw_text") or ""
    sup_id, sup_name = match_supplier(text, db.query(Supplier).filter(Supplier.is_active.is_(True)).all())
    flagged = list(parsed["flagged"])
    if not sup_id:
        flagged.append("supplier_id")

    items = db.query(InvItem).filter(InvItem.is_active.is_(True)).all()
    by_article = {}
    for i in items:
        if i.supplier_article_no:
            by_article.setdefault(i.supplier_article_no.strip(), []).append(i)
    lines = []
    for ln in parsed["lines"]:
        cands = by_article.get(ln["article_no"] or "", [])
        if sup_id and len(cands) > 1:
            cands = [i for i in cands if i.supplier_id == sup_id] or cands
        hit = cands[0] if cands else None
        lines.append({**ln, "item_id": hit.id if hit else None, "item_name": hit.name if hit else None,
                      "pack_size": (hit.pack_size or 1) if hit else 1,
                      "flagged": ln["flagged"] or hit is None})

    await photo.seek(0)
    try:
        url = FileService().upload(photo, "inventory/receiving")
    except Exception:  # noqa: BLE001 -- the draft still works without the photo
        url = None
    return {
        **parsed["header"],
        "supplier_id": sup_id, "supplier_name": sup_name,
        "receipt_total": parsed["receipt_total"], "computed_total": parsed["computed_total"],
        "lines": lines, "flagged": flagged, "photo_url": url, "scan_text": text,
        "engine": read.get("engine"),
    }


# ----------------------------------------------------------------- moves

class DocLineIn(BaseModel):
    item_id: int
    qty: int  # pieces


class DocIn(BaseModel):
    kind: str
    from_location_id: int
    to_location_id: int | None = None
    owner_company_id: int | None = None
    purpose: str = "sale"
    ref_no: str | None = None
    doc_date: date | None = None
    note: str | None = None
    lines: list[DocLineIn]


def _serialize_doc(d: InvDoc, locs, companies, users) -> dict:
    return {
        "id": d.id, "number": doc_no(d), "kind": d.kind, "kind_label": DOC_LABELS.get(d.kind, d.kind),
        "status": d.status, "from_location_id": d.from_location_id, "from_location": locs.get(d.from_location_id),
        "to_location_id": d.to_location_id, "to_location": locs.get(d.to_location_id),
        "owner_company_id": d.owner_company_id, "owner_name": owner_label(d.owner_company_id, companies),
        "purpose": d.purpose, "ref_no": d.ref_no, "doc_date": d.doc_date.isoformat() if d.doc_date else None,
        "note": d.note, "created_by": users.get(d.created_by_user_id),
        "created_at": d.created_at.isoformat() if d.created_at else None,
        "decided_by": users.get(d.decided_by_user_id), "decision_note": d.decision_note,
        "lines": [{"item_id": ln.item_id, "item_name": ln.item.name if ln.item else None, "qty": ln.qty,
                   "qty_text": _qty_text(ln.qty, ln.item) if ln.item else str(ln.qty)} for ln in d.lines],
    }


def _post_doc(db, user, d: InvDoc):
    """Check stock, then post the doc's movements."""
    day = d.doc_date or _today()
    closing.ensure_open(db, day, "a stock move")
    ref = doc_no(d)
    for ln in d.lines:
        out = ln.qty if d.kind != "adjust" else -ln.qty  # pieces leaving the from-location
        if out > 0:
            have = balance(db, ln.item_id, d.from_location_id, d.owner_company_id, d.purpose)
            if have < out:
                raise HTTPException(status_code=400, detail=(
                    f"Only {_qty_text(have, ln.item)} of {ln.item.name} there for this owner and purpose."))
    for ln in d.lines:
        base = dict(item_id=ln.item_id, owner=d.owner_company_id, purpose=d.purpose, source="doc",
                    source_id=d.id, ref_no=ref, day=day)
        if d.kind == "transfer":
            _post(db, user, location_id=d.from_location_id, qty=-ln.qty, kind="transfer_out", **base)
            _post(db, user, location_id=d.to_location_id, qty=ln.qty, kind="transfer_in", **base)
        elif d.kind == "adjust":
            _post(db, user, location_id=d.from_location_id, qty=ln.qty, kind="adjust", **base)
        else:
            _post(db, user, location_id=d.from_location_id, qty=-ln.qty, kind=d.kind, **base)


@router.get("/moves")
def list_moves(
    kind: str | None = None,
    status: str | None = None,
    db: Session = Depends(get_db),
    _user=Depends(_moves),
):
    q = db.query(InvDoc)
    if kind:
        q = q.filter(InvDoc.kind == kind)
    if status:
        q = q.filter(InvDoc.status == status)
    docs = q.order_by(InvDoc.id.desc()).limit(500).all()
    locs = {loc.id: loc.name for loc in db.query(InvLocation)}
    users = _names(db, [x for d in docs for x in (d.created_by_user_id, d.decided_by_user_id)])
    return [_serialize_doc(d, locs, _companies(db), users) for d in docs]


@router.post("/moves")
def create_move(p: DocIn, db: Session = Depends(get_db), user=Depends(_moves)):
    if p.kind not in DOC_KINDS:
        raise HTTPException(status_code=400, detail="Unknown kind of move.")
    _check_purpose(p.purpose)
    if not db.get(InvLocation, p.from_location_id):
        raise HTTPException(status_code=400, detail="Pick the location.")
    if p.kind == "transfer":
        if not p.to_location_id or p.to_location_id == p.from_location_id:
            raise HTTPException(status_code=400, detail="Pick a different location to move it to.")
        if not db.get(InvLocation, p.to_location_id):
            raise HTTPException(status_code=400, detail="Destination not found.")
    if p.kind == "release" and p.owner_company_id is None and p.purpose == "sale":
        raise HTTPException(status_code=400, detail="Release is for another company's stock or storage-only stock.")
    lines = [ln for ln in p.lines if ln.qty]
    if not lines:
        raise HTTPException(status_code=400, detail="Add at least one item with a quantity.")
    if p.kind != "adjust" and any(ln.qty < 0 for ln in lines):
        raise HTTPException(status_code=400, detail="Quantities must be more than 0.")
    if p.kind == "adjust" and not (p.note or "").strip():
        raise HTTPException(status_code=400, detail="Say why the count is adjusted.")
    closing.ensure_open(db, p.doc_date, "a stock move")
    d = InvDoc(
        kind=p.kind, status="pending" if p.kind == "adjust" else "posted",
        from_location_id=p.from_location_id, to_location_id=p.to_location_id if p.kind == "transfer" else None,
        owner_company_id=p.owner_company_id, purpose=p.purpose, ref_no=(p.ref_no or "").strip() or None,
        doc_date=p.doc_date or _today(), note=(p.note or "").strip() or None, created_by_user_id=user.id,
    )
    for ln in lines:
        item = db.get(InvItem, ln.item_id)
        if item is None:
            raise HTTPException(status_code=400, detail="Item not found.")
        d.lines.append(InvDocLine(item_id=item.id, qty=ln.qty, item=item))
    db.add(d)
    db.flush()
    if d.status == "posted":
        _post_doc(db, user, d)
    db.commit()
    db.refresh(d)
    locs = {loc.id: loc.name for loc in db.query(InvLocation)}
    return _serialize_doc(d, locs, _companies(db), _names(db, [d.created_by_user_id]))


@router.post("/moves/{doc_id}/approve")
def approve_move(doc_id: int, p: ReasonIn, db: Session = Depends(get_db), user=Depends(_moves)):
    _require_super(user)
    d = db.get(InvDoc, doc_id)
    if d is None or d.status != "pending":
        raise HTTPException(status_code=400, detail="Nothing waiting to approve.")
    _post_doc(db, user, d)
    d.status, d.decided_by_user_id, d.decided_at = "posted", user.id, datetime.utcnow()
    d.decision_note = (p.reason or "").strip() or None
    db.commit()
    return {"ok": True}


@router.post("/moves/{doc_id}/reject")
def reject_move(doc_id: int, p: ReasonIn, db: Session = Depends(get_db), user=Depends(_moves)):
    _require_super(user)
    d = db.get(InvDoc, doc_id)
    if d is None or d.status != "pending":
        raise HTTPException(status_code=400, detail="Nothing waiting to reject.")
    if not (p.reason or "").strip():
        raise HTTPException(status_code=400, detail="Say why it's rejected.")
    d.status, d.decided_by_user_id, d.decided_at = "rejected", user.id, datetime.utcnow()
    d.decision_note = p.reason.strip()
    db.commit()
    return {"ok": True}


# ----------------------------------------------------------------- stock

@router.get("/stock")
def stock(
    location_id: int | None = None,
    purpose: str | None = None,
    owner: str | None = Query(None, description="company id, or 'own' for TPC"),
    include_zero: bool = False,
    db: Session = Depends(get_db),
    _user=Depends(_stock),
):
    q = db.query(
        InvMovement.item_id, InvMovement.location_id, InvMovement.owner_company_id, InvMovement.purpose,
        func.sum(InvMovement.qty),
    )
    if location_id:
        q = q.filter(InvMovement.location_id == location_id)
    if purpose:
        q = q.filter(InvMovement.purpose == purpose)
    if owner == "own":
        q = q.filter(InvMovement.owner_company_id.is_(None))
    elif owner:
        q = q.filter(InvMovement.owner_company_id == int(owner))
    groups = q.group_by(InvMovement.item_id, InvMovement.location_id, InvMovement.owner_company_id,
                        InvMovement.purpose).all()
    items = {i.id: i for i in db.query(InvItem)}
    locs = {loc.id: loc for loc in db.query(InvLocation)}
    companies = _companies(db)
    costs = average_costs(db, {g[0] for g in groups})
    # Reorder: all for-sale pieces of the item, every location and owner.
    for_sale = {}
    for item_id, _l, _o, purp, qty in groups:
        if purp == "sale":
            for_sale[item_id] = for_sale.get(item_id, 0) + int(qty or 0)
    rows = []
    for item_id, loc_id, owner_id, purp, qty in groups:
        qty = int(qty or 0)
        if not qty and not include_zero:
            continue
        item, loc = items.get(item_id), locs.get(loc_id)
        cost = costs.get((item_id, owner_id))
        rows.append({
            "item_id": item_id, "item_name": item.name if item else f"#{item_id}",
            "code": item.code if item else None, "category": item.category if item else None,
            "pack_size": (item.pack_size or 1) if item else 1, "qty": qty,
            "qty_text": _qty_text(qty, item) if item else str(qty),
            "location_id": loc_id, "location_name": loc.name if loc else None,
            "location_kind": loc.kind if loc else None,
            "owner_company_id": owner_id, "owner_name": owner_label(owner_id, companies), "purpose": purp,
            "avg_cost": round(cost, 4) if cost is not None else None,
            "value": round(cost * qty, 2) if cost is not None else None,
            "low": bool(item and item.reorder_level is not None and purp == "sale"
                        and for_sale.get(item_id, 0) <= item.reorder_level),
        })
    rows.sort(key=lambda r: (r["item_name"].lower(), r["location_name"] or ""))
    return rows


@router.get("/movements")
def movements(
    item_id: int | None = None,
    location_id: int | None = None,
    limit: int = Query(300, le=2000),
    db: Session = Depends(get_db),
    _user=Depends(_stock),
):
    q = db.query(InvMovement)
    if item_id:
        q = q.filter(InvMovement.item_id == item_id)
    if location_id:
        q = q.filter(InvMovement.location_id == location_id)
    rows = q.order_by(InvMovement.id.desc()).limit(limit).all()
    items = {i.id: i for i in db.query(InvItem)}
    locs = {loc.id: loc.name for loc in db.query(InvLocation)}
    companies = _companies(db)
    users = _names(db, [m.created_by_user_id for m in rows])
    return [{
        "id": m.id, "day": m.day.isoformat(), "kind": m.kind, "ref_no": m.ref_no, "source": m.source,
        "source_id": m.source_id, "item_id": m.item_id, "item_name": items[m.item_id].name if m.item_id in items else None,
        "qty": m.qty, "qty_text": _qty_text(m.qty, items[m.item_id]) if m.item_id in items else str(m.qty),
        "location_name": locs.get(m.location_id), "owner_name": owner_label(m.owner_company_id, companies),
        "purpose": m.purpose, "unit_cost": _f(m.unit_cost), "by": users.get(m.created_by_user_id),
    } for m in rows]


# --------------------------------------------------------------- empties

class EmptyReturnIn(BaseModel):
    supplier_id: int | None = None
    supplier_name: str | None = None
    item_id: int
    qty: int
    ref_no: str | None = None
    day: date | None = None
    note: str | None = None


def _sup_key(supplier_id, supplier_name):
    return ("id", supplier_id) if supplier_id else ("name", (supplier_name or "").strip().lower())


@router.get("/empties")
def empties(db: Session = Depends(get_db), _user=Depends(_empties)):
    rows = db.query(InvEmpty).order_by(InvEmpty.id.desc()).all()
    items = {i.id: i for i in db.query(InvItem)}
    sups = {s.id: s.name for s in db.query(Supplier.id, Supplier.name)}
    users = _names(db, [e.created_by_user_id for e in rows])
    bal = {}
    for e in rows:
        key = (_sup_key(e.supplier_id, e.supplier_name), e.item_id)
        b = bal.setdefault(key, {
            "supplier_id": e.supplier_id, "supplier_name": sups.get(e.supplier_id) or e.supplier_name,
            "item_id": e.item_id, "item_name": items[e.item_id].name if e.item_id in items else None,
            "received": 0, "returned": 0, "net": 0,
            "deposit_each": _f(items[e.item_id].deposit_amount) if e.item_id in items else None,
        })
        if e.source == "return":
            b["returned"] += -e.qty
        else:  # received, less any voided receiving
            b["received"] += e.qty
        b["net"] += e.qty
    balances = list(bal.values())
    for b in balances:
        b["deposit_value"] = round(b["net"] * b["deposit_each"], 2) if b["deposit_each"] is not None else None
    balances.sort(key=lambda b: ((b["supplier_name"] or "").lower(), (b["item_name"] or "").lower()))
    return {
        "balances": balances,
        "log": [{
            "id": e.id, "day": e.day.isoformat(), "supplier_name": sups.get(e.supplier_id) or e.supplier_name,
            "item_name": items[e.item_id].name if e.item_id in items else None, "qty": e.qty,
            "deposit_each": _f(e.deposit_each), "source": e.source, "ref_no": e.ref_no, "note": e.note,
            "by": users.get(e.created_by_user_id),
        } for e in rows[:500]],
    }


@router.post("/empties/return")
def return_empties(p: EmptyReturnIn, db: Session = Depends(get_db), user=Depends(_empties)):
    item = db.get(InvItem, p.item_id)
    if item is None or not item.is_container:
        raise HTTPException(status_code=400, detail="Pick a container item.")
    closing.ensure_open(db, p.day, "an empties return")
    if p.qty <= 0:
        raise HTTPException(status_code=400, detail="Quantity must be more than 0.")
    if not p.supplier_id and not (p.supplier_name or "").strip():
        raise HTTPException(status_code=400, detail="Pick the supplier.")
    key = _sup_key(p.supplier_id, p.supplier_name)
    owed = sum(e.qty for e in db.query(InvEmpty).filter(InvEmpty.item_id == item.id).all()
               if _sup_key(e.supplier_id, e.supplier_name) == key)
    if p.qty > owed:
        raise HTTPException(status_code=400, detail=f"Only {owed} of {item.name} are owed to this supplier.")
    sup = db.get(Supplier, p.supplier_id) if p.supplier_id else None
    db.add(InvEmpty(
        supplier_id=p.supplier_id, supplier_name=sup.name if sup else p.supplier_name.strip(), item_id=item.id,
        qty=-p.qty, deposit_each=item.deposit_amount, source="return", ref_no=(p.ref_no or "").strip() or None,
        note=(p.note or "").strip()[:255] or None, day=p.day or _today(), created_by_user_id=user.id,
    ))
    db.commit()
    return {"ok": True}
