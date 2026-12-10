import base64
import io
import os
import logging
import re
import shutil
import threading
import time

import cv2
import numpy as np
import pytesseract
from PIL import Image, ImageOps

log = logging.getLogger(__name__)

# Which engine reads the receipt text (env OCR_ENGINE):
#   "tesseract" -- Tesseract, as before (default)
#   "rapidocr"  -- RapidOCR (PaddleOCR models on ONNX Runtime): better on
#                  phone photos / faint thermal print; Tesseract is used
#                  if it isn't installed, fails, or reads nothing
# Compare both on saved receipts with scripts/compare_ocr_engines.py.
ENGINES = ("tesseract", "rapidocr")


def configured_engine() -> str:
    value = (os.environ.get("OCR_ENGINE") or "tesseract").strip().lower()
    return value if value in ENGINES else "tesseract"


_rapid = None
_rapid_lock = threading.Lock()
_rapid_failed = False
# RapidOCR keeps use_det / use_cls / use_rec from the last call on the
# instance, so every call passes all three, one call at a time.
_rapid_call_lock = threading.Lock()


def _rapid_read(engine, image, *, detect: bool):
    with _rapid_call_lock:
        return engine(image, use_det=detect, use_cls=detect, use_rec=True)


def _rapid_engine():
    """One RapidOCR instance per process (loading the models takes a
    moment); None when the package isn't installed."""
    global _rapid, _rapid_failed
    if _rapid is not None or _rapid_failed:
        return _rapid
    with _rapid_lock:
        if _rapid is None and not _rapid_failed:
            try:
                from rapidocr import RapidOCR

                _rapid = RapidOCR(params={"Global.log_level": "warning"})
            except Exception as exc:  # not installed / models missing
                log.warning("RapidOCR unavailable, using Tesseract: %s", exc)
                _rapid_failed = True
    return _rapid


class ExpenseOCRService:
    """Extract clean, readable lines from an expense receipt image."""

    # Faint thermal print reads at low confidence -- keep more words and
    # let the line checks below drop the junk.
    MIN_WORD_CONFIDENCE = 15
    MIN_LINE_CONFIDENCE = 30
    # Receipt width after cropping: small print needs ~1600px to read.
    TARGET_WIDTH = 1700

    @staticmethod
    def _resolve_tesseract_path():
        configured_path = os.environ.get("TESSERACT_CMD")
        if configured_path and os.path.exists(configured_path):
            return configured_path

        path_from_shell = shutil.which("tesseract")
        if path_from_shell:
            return path_from_shell

        windows_candidates = [
            r"C:\Program Files\Tesseract-OCR\tesseract.exe",
            r"C:\Program Files (x86)\Tesseract-OCR\tesseract.exe",
        ]

        for candidate in windows_candidates:
            if os.path.exists(candidate):
                return candidate

        return None

    @staticmethod
    def _resize_for_ocr(gray):
        height, width = gray.shape
        largest_dimension = max(width, height)

        if largest_dimension > 2400:
            scale = 2400 / largest_dimension
        elif largest_dimension < 1200:
            scale = min(2, 1200 / largest_dimension)
        else:
            return gray

        return cv2.resize(
            gray,
            None,
            fx=scale,
            fy=scale,
            interpolation=cv2.INTER_CUBIC,
        )

    @staticmethod
    def _deskew(gray):
        """Straighten a photographed receipt so line detection lines up with the true rows of text.

        A receipt photographed even a few degrees off-axis makes Tesseract's own
        row/line segmentation unreliable - a word from one physical line can get
        attached to the line above or below it. Estimating the dominant text
        angle and rotating it out keeps each detected "line" matching an actual
        line printed on the receipt.
        """
        inverted = cv2.bitwise_not(gray)
        _, thresh = cv2.threshold(inverted, 0, 255, cv2.THRESH_BINARY + cv2.THRESH_OTSU)
        coords = np.column_stack(np.where(thresh > 0))

        if coords.shape[0] < 20:
            return gray

        angle = cv2.minAreaRect(coords)[-1]
        if angle < -45:
            angle = -(90 + angle)
        else:
            angle = -angle

        # Ignore near-zero angles (already straight) and outliers (a bad
        # estimate from sparse/noisy text) rather than risk rotating a
        # perfectly good image based on a spurious reading.
        if abs(angle) < 0.5 or abs(angle) > 15:
            return gray

        height, width = gray.shape
        center = (width // 2, height // 2)
        matrix = cv2.getRotationMatrix2D(center, angle, 1.0)
        return cv2.warpAffine(
            gray,
            matrix,
            (width, height),
            flags=cv2.INTER_CUBIC,
            borderMode=cv2.BORDER_REPLICATE,
        )

    @staticmethod
    def _order_corners(pts):
        pts = pts.reshape(4, 2).astype("float32")
        s = pts.sum(axis=1)
        d = np.diff(pts, axis=1).ravel()
        return np.array(
            [pts[np.argmin(s)], pts[np.argmin(d)], pts[np.argmax(s)], pts[np.argmax(d)]],
            dtype="float32",
        )

    # How much darker (0-255) the surroundings must be than the paper for
    # an outline to count as the paper's edge.
    BACKGROUND_DARKER = 35

    @staticmethod
    def _crop_receipt(gray):
        """Find the paper in a photo (receipt on a desk / in a hand) and
        flatten it: a 4-corner outline -> perspective-corrected; otherwise
        the bounding box of the biggest bright area. Returns the input when
        nothing receipt-like is found (e.g. a scan that's already cropped)."""
        height, width = gray.shape
        scale = 900 / max(height, width) if max(height, width) > 900 else 1.0
        small = cv2.resize(gray, None, fx=scale, fy=scale) if scale != 1.0 else gray
        blur = cv2.GaussianBlur(small, (5, 5), 0)
        edges = cv2.Canny(blur, 40, 120)
        edges = cv2.dilate(edges, np.ones((5, 5), np.uint8), iterations=2)
        contours, _ = cv2.findContours(edges, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
        area_total = small.shape[0] * small.shape[1]
        for contour in sorted(contours, key=cv2.contourArea, reverse=True)[:5]:
            area = cv2.contourArea(contour)
            if area < area_total * 0.15:
                break
            if area > area_total * 0.97:
                continue  # the photo's own border
            # Paper on a desk / in a hand: what's around it is darker than
            # the paper. On a scan or a photo filling the frame, the
            # biggest outline is the printed form's own box (table,
            # border) with the same white paper around it -- cropping to
            # it would cut off the header (store name) and footer.
            mask = np.zeros(small.shape, np.uint8)
            cv2.drawContours(mask, [contour], -1, 255, -1)
            inside = cv2.mean(blur, mask=mask)[0]
            outside = cv2.mean(blur, mask=cv2.bitwise_not(mask))[0]
            if outside > inside - ExpenseOCRService.BACKGROUND_DARKER:
                continue
            approx = cv2.approxPolyDP(contour, 0.02 * cv2.arcLength(contour, True), True)
            if len(approx) == 4:
                corners = ExpenseOCRService._order_corners(approx) / scale
                tl, tr, br, bl = corners
                w = int(max(np.linalg.norm(br - bl), np.linalg.norm(tr - tl)))
                h = int(max(np.linalg.norm(tr - br), np.linalg.norm(tl - bl)))
                if w < 100 or h < 100:
                    continue
                dst = np.array([[0, 0], [w - 1, 0], [w - 1, h - 1], [0, h - 1]], dtype="float32")
                matrix = cv2.getPerspectiveTransform(corners, dst)
                return cv2.warpPerspective(gray, matrix, (w, h), flags=cv2.INTER_CUBIC)
            x, y, w, h = cv2.boundingRect(contour)
            pad = 10
            x0, y0 = max(0, int(x / scale) - pad), max(0, int(y / scale) - pad)
            x1 = min(width, int((x + w) / scale) + pad)
            y1 = min(height, int((y + h) / scale) + pad)
            if (x1 - x0) > 100 and (y1 - y0) > 100:
                return gray[y0:y1, x0:x1]
        return gray

    @staticmethod
    def _normalize_light(gray):
        """Even out shadows / uneven light and lift faded thermal print:
        divide by a blurred copy of the background."""
        background = cv2.morphologyEx(
            gray, cv2.MORPH_CLOSE, cv2.getStructuringElement(cv2.MORPH_RECT, (31, 31))
        )
        background = cv2.medianBlur(background, 21)
        return cv2.divide(gray, background, scale=255)

    @staticmethod
    def _to_target_width(gray):
        width = gray.shape[1]
        target = ExpenseOCRService.TARGET_WIDTH
        if abs(width - target) < 150:
            return gray
        scale = min(3.0, target / width)
        return cv2.resize(
            gray,
            None,
            fx=scale,
            fy=scale,
            interpolation=cv2.INTER_CUBIC if scale > 1 else cv2.INTER_AREA,
        )

    @staticmethod
    def _prepare_gray(image: Image.Image):
        """The paper cropped out and flattened, straightened, sized for
        small print and denoised -> (gray, light-evened gray)."""
        rgb = ImageOps.exif_transpose(image).convert("RGB")
        gray = cv2.cvtColor(np.array(rgb), cv2.COLOR_RGB2GRAY)
        gray = ExpenseOCRService._crop_receipt(gray)
        gray = ExpenseOCRService._to_target_width(gray)
        gray = ExpenseOCRService._deskew(gray)
        gray = cv2.fastNlMeansDenoising(gray, None, h=7, templateWindowSize=7, searchWindowSize=21)
        return gray, ExpenseOCRService._normalize_light(gray)

    @staticmethod
    def _generate_ocr_variants(image: Image.Image):
        """Receipt-specific OCR inputs: the paper cropped out and flattened,
        straightened, sized for small print, light evened out; then plain,
        Otsu, adaptive and sharpened versions (faded / glossy / dark photos
        each read best in a different one)."""
        _, even = ExpenseOCRService._prepare_gray(image)
        contrast = cv2.createCLAHE(clipLimit=2.0, tileGridSize=(8, 8)).apply(even)
        _, otsu = cv2.threshold(contrast, 0, 255, cv2.THRESH_BINARY + cv2.THRESH_OTSU)
        adaptive = cv2.adaptiveThreshold(
            contrast, 255, cv2.ADAPTIVE_THRESH_GAUSSIAN_C, cv2.THRESH_BINARY, 31, 9
        )
        blurred = cv2.GaussianBlur(even, (0, 0), 3)
        sharp = cv2.addWeighted(even, 1.6, blurred, -0.6, 0)
        _, sharp_otsu = cv2.threshold(sharp, 0, 255, cv2.THRESH_BINARY + cv2.THRESH_OTSU)

        return [even, otsu, adaptive, sharp_otsu]

    # Common OCR slips inside numbers: O->0, l/I->1, S->5, B->8 (only in
    # tokens that are mostly digits, so words aren't touched).
    _DIGIT_FIX = str.maketrans({"O": "0", "o": "0", "D": "0", "l": "1", "I": "1", "|": "1", "S": "5", "B": "8"})

    @staticmethod
    def _fix_numbers(text: str) -> str:
        def fix(match):
            token = match.group(0)
            digits = sum(c.isdigit() for c in token)
            if digits >= 2 and digits >= len(re.sub(r"[.,/:-]", "", token)) * 0.6:
                return token.translate(ExpenseOCRService._DIGIT_FIX)
            return token

        text = re.sub(r"[0-9OolIDSB|][0-9OolIDSB|.,/:-]*[0-9OolIDSB|]", fix, text)
        # "P 1,234.50" / "PHP1234" -> peso sign kept readable.
        return re.sub(r"\b(?:PHP|Php)\s?(?=\d)", "₱", text)

    @staticmethod
    def _clean_line(text: str) -> str:
        text = (text or "").replace("\u00a0", " ")
        text = re.sub(r"\s+", " ", text).strip()
        text = re.sub(r"([:;])\s*", r"\1 ", text)
        return text.strip(" |_")

    @staticmethod
    def _is_noise_line(text: str) -> bool:
        if len(text) < 2 or re.fullmatch(r"[\W_]+", text):
            return True

        alphanumeric = len(re.findall(r"[A-Za-z0-9]", text))
        unusual = len(re.findall(r"[^A-Za-z0-9\s.,:/#()&+'%\-]", text))
        compact = re.sub(r"\s+", "", text)

        if alphanumeric < 2:
            return True
        if unusual > max(1, len(compact) * 0.2):
            return True
        return bool(re.fullmatch(r"(.)\1{3,}", compact))

    @staticmethod
    def _ocr_lines_by_row(processed, config: str):
        """Group Tesseract words by their physical receipt row, not by token."""
        data = pytesseract.image_to_data(
            processed,
            config=config,
            output_type=pytesseract.Output.DICT,
        )

        # Words, then grouped by their height on the page (not Tesseract's
        # block/line ids): a receipt's right-hand amount column is often
        # read as its own block, which split "2 Bolt ... 100.00" into two
        # lines. Words whose vertical centers are close share a row.
        words_found = []
        for index, word in enumerate(data.get("text", [])):
            word = ExpenseOCRService._clean_line(word)
            if not word:
                continue
            try:
                confidence = float(data["conf"][index])
                left = int(data["left"][index])
                top = int(data["top"][index])
                height = max(1, int(data["height"][index]))
            except (KeyError, IndexError, TypeError, ValueError):
                continue
            if confidence < ExpenseOCRService.MIN_WORD_CONFIDENCE:
                continue
            words_found.append(
                {
                    "word": ExpenseOCRService._fix_numbers(word),
                    "conf": confidence,
                    "left": left,
                    "top": top,
                    "mid": top + height / 2,
                    "h": height,
                    "poly": ExpenseOCRService._rect_poly(left, top, data["width"][index], height),
                }
            )

        if not words_found:
            return []
        median_h = sorted(w["h"] for w in words_found)[len(words_found) // 2]
        rows_by_y: list[list[dict]] = []
        for w in sorted(words_found, key=lambda w: w["mid"]):
            if rows_by_y and abs(w["mid"] - rows_by_y[-1][-1]["mid"]) <= median_h * 0.55:
                rows_by_y[-1].append(w)
            else:
                rows_by_y.append([w])

        lines = []
        for row in rows_by_y:
            text = ExpenseOCRService._clean_line(" ".join(w["word"] for w in sorted(row, key=lambda w: w["left"])))
            confidence = sum(w["conf"] for w in row) / len(row)
            if (
                confidence >= ExpenseOCRService.MIN_LINE_CONFIDENCE
                and not ExpenseOCRService._is_noise_line(text)
            ):
                lines.append(
                    {
                        "text": text,
                        "confidence": round(confidence, 1),
                        "top": min(w["top"] for w in row),
                        "boxes": [(w["poly"], w["conf"]) for w in row],
                    }
                )
        lines.sort(key=lambda line: line["top"])
        return lines

    # Line-by-line re-read (RapidOCR): text boxes read with less confidence
    # than this are cut out, straightened, given a margin and read again
    # on their own (plain / contrast-boosted / sharpened); the better
    # reading is kept. At most REREAD_MAX boxes per receipt.
    REREAD_BELOW = 0.93
    REREAD_MAX = 80

    @staticmethod
    def _line_crop(image, box):
        """The text box cut out of `image`, straightened along its own
        angle, with a margin; at least 48 px tall."""
        pts = np.asarray(box, dtype="float32").reshape(4, 2)
        tl, tr, br, bl = pts
        w = max(np.linalg.norm(tr - tl), np.linalg.norm(br - bl))
        h = max(np.linalg.norm(bl - tl), np.linalg.norm(br - tr))
        if w < 4 or h < 4:
            return None
        ux = (tr - tl) / max(np.linalg.norm(tr - tl), 1e-6)
        uy = (bl - tl) / max(np.linalg.norm(bl - tl), 1e-6)
        pad_x, pad_y = h * 0.25, h * 0.18
        src = np.array(
            [
                tl - ux * pad_x - uy * pad_y,
                tr + ux * pad_x - uy * pad_y,
                br + ux * pad_x + uy * pad_y,
                bl - ux * pad_x + uy * pad_y,
            ],
            dtype="float32",
        )
        out_w, out_h = int(round(w + 2 * pad_x)), int(round(h + 2 * pad_y))
        dst = np.array([[0, 0], [out_w - 1, 0], [out_w - 1, out_h - 1], [0, out_h - 1]], dtype="float32")
        crop = cv2.warpPerspective(
            image, cv2.getPerspectiveTransform(src, dst), (out_w, out_h),
            flags=cv2.INTER_CUBIC, borderMode=cv2.BORDER_REPLICATE,
        )
        if out_h < 48:
            scale = 48 / out_h
            crop = cv2.resize(crop, None, fx=scale, fy=scale, interpolation=cv2.INTER_CUBIC)
        return crop

    @staticmethod
    def _reread(engine, image, box, text, score):
        """Read one line again on its own; returns (text, score), the
        better of the first read and the re-reads."""
        crop = ExpenseOCRService._line_crop(image, box)
        if crop is None:
            return text, score
        gray = cv2.cvtColor(crop, cv2.COLOR_BGR2GRAY) if crop.ndim == 3 else crop
        clahe = cv2.createCLAHE(clipLimit=2.5, tileGridSize=(4, 4)).apply(gray)
        blurred = cv2.GaussianBlur(gray, (0, 0), 1.5)
        sharp = cv2.addWeighted(gray, 1.7, blurred, -0.7, 0)
        best = (text, score)
        for variant in (crop, clahe, sharp):
            if variant.ndim == 2:
                variant = cv2.cvtColor(variant, cv2.COLOR_GRAY2BGR)
            try:
                out = _rapid_read(engine, variant, detect=False)
            except Exception:
                continue
            if out is None or not out.txts:
                continue
            new_text, new_score = (out.txts[0] or "").strip(), float(out.scores[0])
            # Must be clearly surer, and about as long (not a fragment).
            if (
                new_text
                and new_score > best[1] + 0.02
                and len(new_text) >= len(text) * 0.7
            ):
                best = (new_text, new_score)
        return best

    @staticmethod
    def _rapid_lines(gray, reread: bool = False):
        """RapidOCR on a grayscale receipt -> rows like _ocr_lines_by_row.
        It returns phrases with boxes; phrases whose vertical centres are
        close share a row (so "2 Bolt ... 100.00" stays one line). Each
        row also keeps its letter height ("h")."""
        engine = _rapid_engine()
        if engine is None:
            return None
        image = cv2.cvtColor(gray, cv2.COLOR_GRAY2BGR) if gray.ndim == 2 else gray
        result = _rapid_read(engine, image, detect=True)
        if result is None or result.boxes is None or not result.txts:
            return []

        boxes, txts, scores = list(result.boxes), list(result.txts), [float(x) for x in result.scores]
        if reread:
            # Weak reads, plus big print (the store name -- read wrong
            # with high confidence costs the most).
            def side(b):
                b = np.asarray(b, dtype="float32").reshape(4, 2)
                return (np.linalg.norm(b[3] - b[0]) + np.linalg.norm(b[2] - b[1])) / 2

            sizes = [side(b) for b in boxes]
            usual = sorted(sizes)[len(sizes) // 2] if sizes else 0
            big = {i for i, h in enumerate(sizes) if usual and h >= usual * ExpenseOCRService.BIG_PRINT}
            weak = sorted(
                (i for i, sc in enumerate(scores) if sc < ExpenseOCRService.REREAD_BELOW or i in big),
                key=lambda i: scores[i],
            )[: ExpenseOCRService.REREAD_MAX]
            for i in weak:
                txts[i], scores[i] = ExpenseOCRService._reread(engine, image, boxes[i], txts[i], scores[i])

        pieces = []
        for box, text, score in zip(boxes, txts, scores):
            text = ExpenseOCRService._clean_line(text)
            if not text:
                continue
            pts = np.asarray(box, dtype="float32").reshape(4, 2)
            ys = pts[:, 1]
            top, bottom = float(ys.min()), float(ys.max())
            # Letter height = the box's left / right sides (corners go
            # TL, TR, BR, BL), not its top-to-bottom spread -- a tilted
            # photo makes a long line's spread look much taller.
            letter_h = (float(np.linalg.norm(pts[3] - pts[0])) + float(np.linalg.norm(pts[2] - pts[1]))) / 2
            pieces.append(
                {
                    # Not _fix_numbers: that O->0 / I->1 clean-up is for
                    # Tesseract's slips; RapidOCR rarely mixes them, and
                    # it turned "5/32INX" into "5/321NX". Peso sign only.
                    "word": re.sub(r"\b(?:PHP|Php)\s?(?=\d)", "₱", text),
                    "conf": float(score) * 100,
                    "left": float(pts[:, 0].min()),
                    "top": top,
                    "mid": (top + bottom) / 2,
                    "h": max(1.0, letter_h),
                    "poly": pts.tolist(),
                }
            )
        if not pieces:
            return []
        # A piece joins a row when its centre is close to the row's average
        # centre (not just the last piece's -- that let rows creep down and
        # swallow the next printed line) relative to its own height.
        rows: list[list[dict]] = []
        for piece in sorted(pieces, key=lambda p: p["mid"]):
            if rows:
                row = rows[-1]
                row_mid = sum(p["mid"] for p in row) / len(row)
                row_h = sum(p["h"] for p in row) / len(row)
                if abs(piece["mid"] - row_mid) <= min(piece["h"], row_h) * 0.45:
                    row.append(piece)
                    continue
            rows.append([piece])

        lines = []
        for row in rows:
            row.sort(key=lambda p: p["left"])
            text = ExpenseOCRService._clean_line(" ".join(p["word"] for p in row))
            confidence = sum(p["conf"] for p in row) / len(row)
            if confidence >= ExpenseOCRService.MIN_LINE_CONFIDENCE and not ExpenseOCRService._is_noise_line(text):
                lines.append(
                    {
                        "text": text,
                        "confidence": round(confidence, 1),
                        "top": min(p["top"] for p in row),
                        "h": round(sum(p["h"] for p in row) / len(row), 1),
                        "boxes": [(p["poly"], p["conf"]) for p in row],
                    }
                )
        lines.sort(key=lambda line: line["top"])
        return lines

    @staticmethod
    def _score_lines(lines):
        if not lines:
            return -1

        score = 0
        for line in lines:
            text = line["text"]
            words = re.findall(r"[A-Za-z0-9]+", text)
            letters = len(re.findall(r"[A-Za-z]", text))

            score += line["confidence"] / 25
            score += min(len(words), 6)
            if letters >= 3:
                score += 2
            if re.search(r"\b(total|invoice|receipt|date|tin|vat)\b", text, re.I):
                score += 2

        return score

    @staticmethod
    def _dedupe_lines(lines):
        deduped = []
        seen = set()

        for line in lines:
            normalized = re.sub(r"[^a-z0-9]", "", line["text"].lower())
            if not normalized or normalized in seen:
                continue
            seen.add(normalized)
            deduped.append(line)

        return deduped

    # Letter-height supplier detection (RapidOCR lines carry "h"): a store
    # prints its name bigger than the rest. Header lines this much taller
    # than the receipt's usual line count as "big print".
    BIG_PRINT = 1.25

    @staticmethod
    def _big_print_names(lines, median_h):
        """Header lines in big print, with neighbouring lines of about the
        same letter height joined (a name wrapped over two lines, e.g.
        "CEBU ATLANTIC" / "HARDWARE") -> [(text, size ratio, index)]."""
        header = [
            (i, line) for i, line in enumerate(lines[:12])
            if line.get("h") and line["h"] >= median_h * ExpenseOCRService.BIG_PRINT
        ]
        names = []
        group: list = []
        for i, line in header:
            if group:
                prev_i, prev = group[-1]
                same_size = abs(line["h"] - prev["h"]) <= max(line["h"], prev["h"]) * 0.2
                gap = line["top"] - (prev["top"] + prev["h"])
                if i == prev_i + 1 and same_size and gap <= prev["h"] * 0.9:
                    group.append((i, line))
                    continue
                names.append(group)
            group = [(i, line)]
        if group:
            names.append(group)
        out = []
        for g in names:
            text = ExpenseOCRService._clean_line(" ".join(line["text"] for _, line in g))
            ratio = sum(line["h"] for _, line in g) / len(g) / median_h
            out.append((text, ratio, g[0][0]))
        return out

    @staticmethod
    def _supplier_candidates(lines):
        """Return likely merchant names near the receipt header for user
        review. With letter heights (RapidOCR), names printed bigger than
        the rest rank first, and a big name wrapped over two lines is
        offered joined."""
        blocked = re.compile(
            r"\b(receipt|invoice|official|date|time|tin|vat|tel|phone|"
            r"mobile|address|cashier|transaction|subtotal|total|change|"
            r"payment|qty|quantity|description|unit price|amount|thank|"
            r"franchisee|franchise|operated\s+by|owned\s+by|proprietor|"
            # The buyer's block ("Registered Name : TYTAN PRIME CORP.").
            r"registered\s+name|sold\s+to|customer|business\s+style|"
            r"(?:cash|charge|credit)\s+sales)\b",
            re.I,
        )
        labeled = re.compile(
            r"^(?:supplier|vendor|merchant|company|sold\s+by|from)\s*[:#.-]?\s*(.+)$",
            re.I,
        )

        heights = sorted(line["h"] for line in lines if line.get("h"))
        median_h = heights[len(heights) // 2] if heights else None
        extra = []
        if median_h:
            for text, ratio, index in ExpenseOCRService._big_print_names(lines, median_h):
                if " " in text and text not in (line["text"] for line in lines[:12]):
                    extra.append((index, {"text": text, "h": ratio * median_h, "joined": True}))

        candidates = []
        seen = set()
        header = [(i, line) for i, line in enumerate(lines[:12])] + extra
        for index, line in header:
            text = line["text"]
            match = labeled.match(text)
            value = ExpenseOCRService._clean_line(match.group(1) if match else text)
            # The receipt type printed on the same line as the name
            # ("YASCO MOTOR PARTS CORPORATION  CHARGE SALES INVOICE").
            value = re.sub(
                r"\s+(?:(?:charge|cash|credit)\s+sales(?:\s+invoice)?|sales\s+invoice|"
                r"official\s+receipt|delivery\s+receipt|acknowledgement\s+receipt)\s*$",
                "",
                value,
                flags=re.I,
            ).strip()
            letters = len(re.findall(r"[A-Za-z]", value))
            digits = len(re.findall(r"\d", value))

            if (
                not value
                or re.fullmatch(r"\(.*\)", value)  # "(FRANCHISEE)", "(MAIN)"
                or value.lower() in seen
                or letters < 3
                or digits > max(2, letters // 2)
                or (blocked.search(value) and not match)
            ):
                continue

            score = 100 if match else 30 - index
            # Bigger print than the receipt's usual line: up to +30.
            ratio = (line.get("h") or 0) / median_h if median_h else 0
            if ratio >= ExpenseOCRService.BIG_PRINT:
                score += min(30, round(25 * (ratio - 1)))
            if line.get("joined"):
                score += 5  # the whole wrapped name beats its first half
            if re.search(r"\b(inc|corp|corporation|ltd|llc|co\.?|trading)\b", value, re.I):
                score += 8
            if value.isupper():
                score += 3

            seen.add(value.lower())
            candidates.append((score, value))

        return [value for _, value in sorted(candidates, reverse=True)[:3]]

    @staticmethod
    def _encode_image(variant) -> str | None:
        """Encode a processed OCR image (numpy array) as a data URI for preview only."""
        if variant is None:
            return None

        success, buffer = cv2.imencode(".png", variant)
        if not success:
            return None

        encoded = base64.b64encode(buffer).decode("ascii")
        return f"data:image/png;base64,{encoded}"

    @staticmethod
    def _rect_poly(left, top, width, height):
        left, top, width, height = int(left), int(top), int(width), int(height)
        return [[left, top], [left + width, top], [left + width, top + height], [left, top + height]]

    @staticmethod
    def _draw_boxes(variant, lines):
        """The preview with a box around each piece of text that was read
        (kept lines only): green = sure, amber = so-so, red = unsure."""
        if variant is None:
            return None
        image = cv2.cvtColor(variant, cv2.COLOR_GRAY2BGR) if variant.ndim == 2 else variant.copy()
        thickness = max(1, round(max(image.shape[:2]) / 900))
        def letter_h(poly):
            # Left / right sides (TL, TR, BR, BL): a tilted line's
            # top-to-bottom spread would look much taller.
            p = np.asarray(poly, dtype="float32")
            return (np.linalg.norm(p[3] - p[0]) + np.linalg.norm(p[2] - p[1])) / 2

        boxes = [box for line in lines for box in line.get("boxes") or []]
        heights = sorted(letter_h(poly) for poly, _ in boxes)
        # Empty table cells Tesseract mistakes for a "word" come out as
        # big boxes -- left out.
        tallest = heights[len(heights) // 2] * 2.5 if heights else None
        for line in lines:
            for poly, conf in line.get("boxes") or []:
                if tallest and letter_h(poly) > tallest:
                    continue
                color = (60, 170, 30) if conf >= 90 else (0, 165, 235) if conf >= 70 else (40, 40, 220)  # BGR
                pts = np.asarray(poly, dtype=np.int32).reshape(-1, 1, 2)
                cv2.polylines(image, [pts], True, color, thickness, cv2.LINE_AA)
        return image

    @staticmethod
    def _result(lines, variant, engine: str, started: float) -> dict:
        lines = ExpenseOCRService._dedupe_lines(lines)
        text_lines = [line["text"] for line in lines]
        return {
            "raw_text": "\n".join(text_lines),
            "lines": text_lines,
            "supplier_candidates": ExpenseOCRService._supplier_candidates(lines),
            "enhanced_image": ExpenseOCRService._encode_image(ExpenseOCRService._draw_boxes(variant, lines)),
            "engine": engine,
            "seconds": round(time.perf_counter() - started, 2),
        }

    # RapidOCR reads the photo as taken; it only gets the cropped / evened
    # copy when the first read finds fewer lines than this.
    RAPID_MIN_LINES = 8
    RAPID_MAX_SIDE = 2000

    @staticmethod
    def _extract_rapid(file_bytes: bytes) -> dict | None:
        """RapidOCR on the photo as taken (it copes with angle, light and
        colour itself -- our Tesseract clean-up costs it letters), then on
        the cleaned-up copy only if that read was thin; the better read
        wins. None = unavailable / failed / empty."""
        started = time.perf_counter()
        try:
            image = ImageOps.exif_transpose(Image.open(io.BytesIO(file_bytes))).convert("RGB")
            scale = ExpenseOCRService.RAPID_MAX_SIDE / max(image.size)
            if scale < 1:
                image = image.resize((round(image.width * scale), round(image.height * scale)), Image.LANCZOS)
            photo = cv2.cvtColor(np.array(image), cv2.COLOR_RGB2BGR)
            lines = ExpenseOCRService._rapid_lines(photo, reread=True)
            if lines is None:
                return None
            attempts = [(lines, cv2.cvtColor(photo, cv2.COLOR_BGR2GRAY))]
            if len(lines) < ExpenseOCRService.RAPID_MIN_LINES:
                _, even = ExpenseOCRService._prepare_gray(image)
                attempts.append((ExpenseOCRService._rapid_lines(even, reread=True) or [], even))
            lines, variant = max(attempts, key=lambda a: ExpenseOCRService._score_lines(a[0]))
            if not lines:
                return None
            return ExpenseOCRService._result(lines, variant, "rapidocr", started)
        except Exception as exc:
            log.warning("RapidOCR failed, falling back to Tesseract: %s", exc)
            return None

    @staticmethod
    def extract_receipt(file_bytes: bytes, engine: str | None = None) -> dict:
        """Receipt lines + supplier suggestions. `engine` overrides
        OCR_ENGINE ("tesseract" / "rapidocr")."""
        if not file_bytes:
            return {
                "raw_text": "",
                "lines": [],
                "supplier_candidates": [],
                "enhanced_image": None,
            }

        engine = engine if engine in ENGINES else configured_engine()
        if engine == "rapidocr":
            result = ExpenseOCRService._extract_rapid(file_bytes)
            if result is not None:
                return result

        return ExpenseOCRService._extract_tesseract(file_bytes)

    @staticmethod
    def _extract_tesseract(file_bytes: bytes) -> dict:
        started = time.perf_counter()
        tesseract_path = ExpenseOCRService._resolve_tesseract_path()
        if not tesseract_path:
            raise RuntimeError(
                "Tesseract OCR is not installed or is not available in PATH. "
                "Please install Tesseract OCR and ensure the 'tesseract' binary is available."
            )

        pytesseract.pytesseract.tesseract_cmd = tesseract_path

        try:
            image = Image.open(io.BytesIO(file_bytes))
            # Pair each attempt's lines with the processed image that produced
            # them, so whichever attempt scores best can also be shown back to
            # the user as a "for reading clarity" preview - this never touches
            # the original file, it only reuses an image already held in memory.
            attempts = []
            base = "--oem 1 -c preserve_interword_spaces=1"
            for variant in ExpenseOCRService._generate_ocr_variants(image):
                for psm in ("4", "6"):
                    lines = ExpenseOCRService._ocr_lines_by_row(variant, f"{base} --psm {psm}")
                    attempts.append((lines, variant))
            # Sparse text (odd layouts, stamps) on the best image so far.
            best_so_far = max(attempts, key=lambda a: ExpenseOCRService._score_lines(a[0]))[1]
            attempts.append(
                (ExpenseOCRService._ocr_lines_by_row(best_so_far, f"{base} --psm 11"), best_so_far)
            )

            best_lines, best_variant = max(
                attempts,
                key=lambda attempt: ExpenseOCRService._score_lines(attempt[0]),
                default=([], None),
            )
            return ExpenseOCRService._result(best_lines, best_variant, "tesseract", started)
        except Exception as exc:
            raise RuntimeError(f"Failed to process receipt image: {exc}") from exc

    @staticmethod
    def extract_text(file_bytes: bytes) -> str:
        """Compatibility wrapper for consumers that only need receipt text."""
        return ExpenseOCRService.extract_receipt(file_bytes)["raw_text"]
