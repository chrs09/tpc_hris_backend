import base64
import io
import os
import re
import shutil

import cv2
import numpy as np
import pytesseract
from PIL import Image, ImageOps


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
    def _generate_ocr_variants(image: Image.Image):
        """Receipt-specific OCR inputs: the paper cropped out and flattened,
        straightened, sized for small print, light evened out; then plain,
        Otsu, adaptive and sharpened versions (faded / glossy / dark photos
        each read best in a different one)."""
        rgb = ImageOps.exif_transpose(image).convert("RGB")
        gray = cv2.cvtColor(np.array(rgb), cv2.COLOR_RGB2GRAY)
        gray = ExpenseOCRService._crop_receipt(gray)
        gray = ExpenseOCRService._to_target_width(gray)
        gray = ExpenseOCRService._deskew(gray)
        gray = cv2.fastNlMeansDenoising(gray, None, h=7, templateWindowSize=7, searchWindowSize=21)

        even = ExpenseOCRService._normalize_light(gray)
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
                lines.append({"text": text, "confidence": round(confidence, 1), "top": min(w["top"] for w in row)})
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

    @staticmethod
    def _supplier_candidates(lines):
        """Return likely merchant names near the receipt header for user review."""
        blocked = re.compile(
            r"\b(receipt|invoice|official|date|time|tin|vat|tel|phone|"
            r"mobile|address|cashier|transaction|subtotal|total|change|"
            r"payment|qty|quantity|description|unit price|amount|thank)\b",
            re.I,
        )
        labeled = re.compile(
            r"^(?:supplier|vendor|merchant|company|sold\s+by|from)\s*[:#.-]?\s*(.+)$",
            re.I,
        )

        candidates = []
        seen = set()
        for index, line in enumerate(lines[:12]):
            text = line["text"]
            match = labeled.match(text)
            value = ExpenseOCRService._clean_line(match.group(1) if match else text)
            letters = len(re.findall(r"[A-Za-z]", value))
            digits = len(re.findall(r"\d", value))

            if (
                not value
                or value.lower() in seen
                or letters < 3
                or digits > max(2, letters // 2)
                or (blocked.search(value) and not match)
            ):
                continue

            score = 100 if match else 30 - index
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
    def extract_receipt(file_bytes: bytes) -> dict:
        if not file_bytes:
            return {
                "raw_text": "",
                "lines": [],
                "supplier_candidates": [],
                "enhanced_image": None,
            }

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
            best_lines = ExpenseOCRService._dedupe_lines(best_lines)
            text_lines = [line["text"] for line in best_lines]

            return {
                "raw_text": "\n".join(text_lines),
                "lines": text_lines,
                "supplier_candidates": ExpenseOCRService._supplier_candidates(best_lines),
                "enhanced_image": ExpenseOCRService._encode_image(best_variant),
            }
        except Exception as exc:
            raise RuntimeError(f"Failed to process receipt image: {exc}") from exc

    @staticmethod
    def extract_text(file_bytes: bytes) -> str:
        """Compatibility wrapper for consumers that only need receipt text."""
        return ExpenseOCRService.extract_receipt(file_bytes)["raw_text"]
