"""
Compare the two receipt OCR engines (Tesseract vs RapidOCR) on receipts
people already saved in Finance -> Expenses. Each expense's saved supplier,
invoice #, invoice date and total were typed or corrected by a person, so
they are the answer key: for every receipt and engine this checks whether
the text read off the photo contains them.

Changes nothing. Run on the server (it reads the photos from uploads/):

    python -m scripts.compare_ocr_engines                # newest 30 receipts
    python -m scripts.compare_ocr_engines --limit 60
    python -m scripts.compare_ocr_engines --folder path/to/photos   # no answer key: text only

Writes, in --out (default ocr_compare/):
    results.csv  one row per receipt: each engine's hits, seconds, top supplier guess
    text/        what each engine read, <expense id>_<engine>.txt, to look at by eye
and prints a summary. Switch the app with OCR_ENGINE=rapidocr in .env
(restart the backend) when RapidOCR wins.
"""

import argparse
import csv
import os
import re
import sys
import urllib.request
from datetime import date
from difflib import SequenceMatcher
from pathlib import Path

ENGINES = ("tesseract", "rapidocr")
IMAGE_EXT = {".jpg", ".jpeg", ".png", ".webp", ".bmp", ".tif", ".tiff"}


# ---------- loading photos ----------

def _read_url(url: str) -> bytes | None:
    """Local /uploads/... file when it's on this machine, else download."""
    from app.services.photo_orientation import local_path

    if "/uploads/" in url:
        try:
            local = Path(local_path(url))
            if local.is_file():
                return local.read_bytes()
        except Exception:
            pass
    try:
        with urllib.request.urlopen(url, timeout=30) as res:
            return res.read()
    except Exception as exc:
        print(f"  can't load {url}: {exc}", file=sys.stderr)
        return None


# ---------- checks ----------

def _alnum(text: str) -> str:
    return re.sub(r"[^a-z0-9]", "", (text or "").lower())


def has_invoice_no(text: str, invoice_no: str | None) -> bool | None:
    key = _alnum(invoice_no)
    if len(key) < 3:
        return None
    body = _alnum(text)
    # Leading zeros are often dropped / added on receipts.
    return key in body or key.lstrip("0") in body


_NUM = re.compile(r"\d{1,3}(?:[,\s]\d{3})+(?:\.\d{1,2})?|\d+(?:\.\d{1,2})?")


def has_total(text: str, total: float | None) -> bool | None:
    if not total:
        return None
    for match in _NUM.findall(text or ""):
        try:
            value = float(re.sub(r"[,\s]", "", match))
        except ValueError:
            continue
        if abs(value - total) < 0.01:
            return True
    return False


_MONTHS = {m: i for i, m in enumerate(
    ["jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"], 1)}


def _dates_in(text: str) -> set[date]:
    found: set[date] = set()

    def add(y, m, d):
        try:
            y = int(y)
            y = y + 2000 if y < 100 else y
            found.add(date(y, int(m), int(d)))
        except (ValueError, TypeError):
            pass

    for y, m, d in re.findall(r"\b(\d{4})[-/.](\d{1,2})[-/.](\d{1,2})\b", text):
        add(y, m, d)
    for a, b, y in re.findall(r"\b(\d{1,2})[-/.](\d{1,2})[-/.](\d{2,4})\b", text):
        add(y, a, b)  # MM/DD/YYYY (PH receipts)
        add(y, b, a)  # DD/MM/YYYY
    for mon, d, y in re.findall(r"\b([A-Za-z]{3,9})[\s.,-]*(\d{1,2})(?:st|nd|rd|th)?[\s.,-]+(\d{2,4})\b", text):
        if mon[:3].lower() in _MONTHS:
            add(y, _MONTHS[mon[:3].lower()], d)
    for d, mon, y in re.findall(r"\b(\d{1,2})[\s.-]*([A-Za-z]{3,9})[\s.,-]+(\d{2,4})\b", text):
        if mon[:3].lower() in _MONTHS:
            add(y, _MONTHS[mon[:3].lower()], d)
    return found


def has_date(text: str, when: date | None) -> bool | None:
    if not when:
        return None
    return when in _dates_in(text or "")


def supplier_match(lines: list[str], supplier: str | None) -> float | None:
    """Best similarity (0-1) of the saved supplier to any line, or two
    lines joined (names often wrap)."""
    key = _alnum(supplier)
    if len(key) < 3:
        return None
    best = 0.0
    candidates = list(lines) + [a + " " + b for a, b in zip(lines, lines[1:])]
    for line in candidates[:60]:
        value = _alnum(line)
        if not value:
            continue
        if key in value:
            return 1.0
        best = max(best, SequenceMatcher(None, key, value).ratio())
    return round(best, 2)


# ---------- run ----------

def _rows_from_db(limit: int):
    import app.models  # noqa: F401
    from app.core.database import SessionLocal
    from app.models.finance_expense import FinanceExpense

    db = SessionLocal()
    try:
        rows = (
            db.query(FinanceExpense)
            .filter(FinanceExpense.receipt_image_url.isnot(None), FinanceExpense.receipt_image_url != "")
            .order_by(FinanceExpense.id.desc())
            .limit(limit)
            .all()
        )
        out = []
        for e in rows:
            items = list(getattr(e, "items", None) or [])
            total = sum(float(i.amount or 0) for i in items) if items else float(e.amount or 0)
            out.append(
                {
                    "id": str(e.id),
                    "url": e.receipt_image_url,
                    "supplier": e.supplier,
                    "invoice_no": e.receipt_number,
                    "date": e.date,
                    "total": round(total, 2) or None,
                }
            )
        return out
    finally:
        db.close()


def _rows_from_folder(folder: str, limit: int):
    files = sorted(p for p in Path(folder).rglob("*") if p.suffix.lower() in IMAGE_EXT)[:limit]
    return [{"id": p.stem, "path": str(p)} for p in files]


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--limit", type=int, default=30)
    parser.add_argument("--folder", help="photos to read without an answer key")
    parser.add_argument("--out", default="ocr_compare")
    args = parser.parse_args()

    from app.services.expense_ocr_service import ExpenseOCRService

    rows = _rows_from_folder(args.folder, args.limit) if args.folder else _rows_from_db(args.limit)
    if not rows:
        print("No receipts found.")
        return
    out = Path(args.out)
    (out / "text").mkdir(parents=True, exist_ok=True)

    checks = ("supplier", "invoice_no", "date", "total")
    tally = {e: {c: [0, 0] for c in checks} | {"seconds": 0.0, "lines": 0, "read": 0} for e in ENGINES}
    records = []

    for n, row in enumerate(rows, 1):
        data = Path(row["path"]).read_bytes() if "path" in row else _read_url(row["url"])
        if not data:
            continue
        print(f"[{n}/{len(rows)}] {row['id']}", flush=True)
        record = {"id": row["id"], "saved_supplier": row.get("supplier"), "saved_invoice_no": row.get("invoice_no"),
                  "saved_date": row.get("date"), "saved_total": row.get("total")}
        for engine in ENGINES:
            try:
                result = ExpenseOCRService.extract_receipt(data, engine)
            except Exception as exc:
                print(f"  {engine}: failed: {exc}", file=sys.stderr)
                continue
            used = result.get("engine", engine)
            lines = result["lines"]
            text = result["raw_text"]
            (out / "text" / f"{row['id']}_{engine}.txt").write_text(text, encoding="utf-8")
            t = tally[engine]
            t["seconds"] += result.get("seconds") or 0
            t["lines"] += len(lines)
            t["read"] += 1
            score = supplier_match(lines, row.get("supplier"))
            hits = {
                "supplier": None if score is None else score >= 0.8,
                "invoice_no": has_invoice_no(text, row.get("invoice_no")),
                "date": has_date(text, row.get("date")),
                "total": has_total(text, row.get("total")),
            }
            for c in checks:
                if hits[c] is not None:
                    t[c][1] += 1
                    t[c][0] += int(hits[c])
            record.update({
                f"{engine}_used": used,
                f"{engine}_seconds": result.get("seconds"),
                f"{engine}_lines": len(lines),
                f"{engine}_supplier_similarity": score,
                f"{engine}_supplier_guess": (result.get("supplier_candidates") or [""])[0],
                **{f"{engine}_{c}": hits[c] for c in checks},
            })
        records.append(record)

    if records:
        fields = list(dict.fromkeys(k for r in records for k in r))
        with open(out / "results.csv", "w", newline="", encoding="utf-8") as f:
            writer = csv.DictWriter(f, fieldnames=fields)
            writer.writeheader()
            writer.writerows(records)

    print("\nFound on the receipt (saved value appears in the text read):")
    print(f"{'':12}" + "".join(f"{e:>16}" for e in ENGINES))
    for c in checks:
        cells = []
        for e in ENGINES:
            hit, total = tally[e][c]
            cells.append(f"{hit}/{total} ({100 * hit // total}%)" if total else "-")
        print(f"{c:12}" + "".join(f"{x:>16}" for x in cells))
    for label, key in (("avg seconds", "seconds"), ("avg lines", "lines")):
        cells = [f"{tally[e][key] / tally[e]['read']:.1f}" if tally[e]["read"] else "-" for e in ENGINES]
        print(f"{label:12}" + "".join(f"{x:>16}" for x in cells))
    print(f"\nDetails: {os.path.abspath(out / 'results.csv')}  ·  text read: {os.path.abspath(out / 'text')}")
    if args.folder:
        print("(Folder mode has no answer key -- compare the text files by eye.)")


if __name__ == "__main__":
    main()
