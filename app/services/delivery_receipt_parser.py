# app/services/delivery_receipt_parser.py
#
# Inventory -> Receiving -> Scan: turn the text read from a supplier's
# delivery receipt photo (app/services/expense_ocr_service.py) into a
# draft -- header fields, item lines (with the "Cash Discount" line under
# each), empties on deposit and the printed total. Nothing here is
# trusted: anything not found, or that doesn't add up, is listed in
# `flagged` and shown yellow for the person to check before Confirm.
#
# Written against the bottler delivery receipt layout (Article No /
# Description / Qty / UOM / Unit price / Amount, then EMPTIES DEL RET NET
# DEPOSIT AMOUNT, then a Transaction Summary), tolerant of OCR noise.

import re
from datetime import date

MONEY = r"-?\(?[\d,]+\.\d{2}\)?"
UOMS = r"CS|CA|CASE|CASES|PC|PCS|PK|PACK|BX|BOX|EA|BTL|BOT|KG|L"


def _money(s):
    if s is None:
        return None
    s = s.replace(",", "").replace("(", "-").replace(")", "")
    try:
        return round(float(s), 2)
    except ValueError:
        return None


def _fix(text: str) -> str:
    """Common OCR slips inside numbers: O->0, l/I->1, S->5 between digits."""
    def num(m):
        return m.group(0).translate(str.maketrans({"O": "0", "o": "0", "l": "1", "I": "1", "S": "5"}))
    return re.sub(r"(?<=\d)[OolIS]+(?=[\d.,])|(?<=[\d.,])[OolIS]+(?=\d)", num, text)


def _field(text, *patterns, group=1):
    for p in patterns:
        m = re.search(p, text, re.I)
        if m and m.group(group):
            return m.group(group).strip()
    return None


def _uom(token):
    t = token.upper()
    if t in ("CS", "CA", "CASE", "CASES", "PK", "PACK", "BX", "BOX"):
        return "case"
    return "pc"


def parse(lines: list[str]) -> dict:
    rows = [_fix(re.sub(r"\s+", " ", (ln or "")).strip()) for ln in lines]
    rows = [r for r in rows if r]
    text = "\n".join(rows)
    flagged: list[str] = []

    header = {
        "dr_no": _field(text, r"Delivery\s*(?:Receipt\s*)?No\.?\s*[:.]?\s*([0-9]{6,})", r"\bDR\s*No\.?\s*[:.]?\s*([0-9A-Z-]{5,})"),
        "order_no": _field(text, r"Ord(?:er)?\s*\.?\s*No\.?\s*[:.]?\s*([0-9]{6,})"),
        "po_no": _field(text, r"P\.?\s*O\.?\s*No\.?\s*[:.]?\s*([A-Z0-9][A-Z0-9-]{3,})"),
        "load_no": _field(text, r"L[oa]{2}d\s*No\.?\s*[:.]?\s*([0-9]{5,})"),
        "sales_route": _field(text, r"Sales\s*Route\s*[:.]?[ \t]*([A-Z][A-Z0-9]{2,7})\b", r"Sales\s*Route\s*[:.]?\s*\n[^\n]*?\b([A-Z]{3,6})\s*(?:\n|$)"),
        "payment_terms": _field(text, r"Payment\s*terms?\s*[:.]?\s*([^\n]{3,60}?)(?:\s+Delivery\b|\s*$)"),
        "doc_date": None,
    }
    m = re.search(r"\bDate\s*[:.]?\s*(\d{1,2})[/-](\d{1,2})[/-](\d{4})", text, re.I)
    if m:
        mm, dd, yy = int(m.group(1)), int(m.group(2)), int(m.group(3))
        try:
            header["doc_date"] = date(yy, mm, dd).isoformat()
        except ValueError:
            pass
    for k in ("dr_no", "doc_date"):
        if not header[k]:
            flagged.append(k)

    # Item rows. OCR often splits one printed row in two: "120 CS 398.00
    # 47,760.00" on one line and "102496 1LGL... Royal Tru -16.00 -1,920.00"
    # on the next (or the other way round), so each article line is paired
    # with the qty / UOM / price / amount found on it or on a line next to
    # it, preferring the pair where qty x price = amount.
    art_re = re.compile(r"^(?:\S+\s+)?(\d{5,8})\s+([A-Za-z0-9].*?)\s*((?:-\s*[\d,]+\.\d{2}\s*){0,2})$")
    qty_re = re.compile(r"(\d{1,5})\s*([A-Za-z][A-Za-z0-9]{0,3})\.?\s+([\d,]+\.\d{2})\s+([\d,]+\.\d{2})")
    neg_re = re.compile(r"-\s*([\d,]+\.\d{2})")
    cont_re = re.compile(rf"^(\d{{2,6}})\s+(.+?)\s+(\d+)\s+(\d+)\s+(\d+)\s+({MONEY})\s+({MONEY})\s*$")
    items, containers, used = [], [], set()

    def qty_on(i):
        if i < 0 or i >= len(rows) or i in used:
            return None
        m = qty_re.search(rows[i])
        if not m:
            return None
        qty, price, amount = float(m.group(1)), _money(m.group(3)), _money(m.group(4))
        good = price is not None and amount is not None and abs(qty * price - amount) <= 0.5
        return i, m, qty, price, amount, good

    for idx, r in enumerate(rows):
        mc = cont_re.match(r)
        if mc and "TOTAL" not in r.upper():
            deliv, ret, net = int(mc.group(3)), int(mc.group(4)), int(mc.group(5))
            deposit, amount = _money(mc.group(6)), _money(mc.group(7))
            containers.append({
                "kind": "container", "article_no": mc.group(1), "description": mc.group(2).strip(),
                "qty": net, "uom": "pc", "unit_price": deposit, "discount": None, "amount": amount,
                "note": f"Delivered {deliv}, returned {ret}",
                "flagged": (deliv - ret != net) or (deposit is not None and amount is not None and abs(net * deposit - amount) > 0.5),
            })
            used.add(idx)
            continue
        ma = art_re.match(r)
        if not ma or idx in used:
            continue
        desc = qty_re.sub("", ma.group(2)).strip(" .-")
        if not re.search(r"[A-Za-z]{3}", desc):
            continue
        tries = [t for t in (qty_on(idx), qty_on(idx - 1), qty_on(idx + 1)) if t]
        pick = next((t for t in tries if t[5]), tries[0] if tries else None)
        line = {"kind": "item", "article_no": ma.group(1), "description": desc, "qty": 0, "uom": "case",
                "unit_price": None, "discount": None, "amount": None, "flagged": True}
        if pick:
            i, m, qty, price, amount, good = pick
            used.add(i)
            token = m.group(2).upper()
            line.update(qty=qty, unit_price=price, amount=amount,
                        uom="pc" if token.startswith("P") or token in ("EA", "BTL", "BOT") else "case",
                        flagged=not good or not (token.startswith("C") or token.startswith("P")))
        # Discount: the negative pair on this line or the one below.
        for j in (idx, idx + 1):
            if j < len(rows) and (j == idx or "discount" in rows[j].lower() or neg_re.search(rows[j])):
                negs = [_money(x) for x in neg_re.findall(rows[j])]
                if len(negs) >= 2 and line["discount"] is None:
                    line["discount"] = negs[0]
                    if line["qty"] and abs(negs[0] * line["qty"] - negs[1]) > 0.5:
                        line["flagged"] = True
                    break
        used.add(idx)
        items.append(line)

    # Printed total: the Transaction Summary "Total", else the largest amount.
    total = None
    for r in rows:
        mt = re.match(rf"^Total\b[^\d-]*({MONEY})\s*$", r, re.I)
        if mt:
            total = _money(mt.group(1))
    if total is None:
        amounts = [_money(x) for x in re.findall(MONEY, text)]
        amounts = [a for a in amounts if a is not None]
        total = max(amounts) if amounts else None
        flagged.append("receipt_total")

    computed = round(
        sum((i["qty"] * ((i["unit_price"] or 0) - (i["discount"] or 0))) for i in items)
        + sum(c["amount"] or 0 for c in containers),
        2,
    )
    if total is not None and abs(computed - total) > 0.5 and "receipt_total" not in flagged:
        flagged.append("receipt_total")
    if not items:
        flagged.append("lines")

    return {
        "header": header,
        "lines": items + containers,
        "receipt_total": total,
        "computed_total": computed,
        "flagged": flagged,
    }


def match_supplier(text: str, suppliers) -> tuple[int | None, str | None]:
    """The supplier whose name (or TIN) shows on the receipt; longest name wins."""
    low = re.sub(r"[^a-z0-9]+", " ", (text or "").lower())
    digits = re.sub(r"\D", "", text or "")
    best = None
    for s in suppliers:
        name = re.sub(r"[^a-z0-9]+", " ", (s.name or "").lower()).strip()
        tin = re.sub(r"\D", "", s.tin or "")
        hit = (len(name) >= 4 and f" {name} " in f" {low} ") or (len(tin) >= 9 and tin[:9] in digits)
        if hit and (best is None or len(name) > len(best[1])):
            best = (s.id, s.name)
    return best if best else (None, None)
