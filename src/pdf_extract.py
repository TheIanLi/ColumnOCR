# SPDX-License-Identifier: GPL-3.0-only
"""PDF integrity verification, text-layer inspection, and raw image extraction."""

from __future__ import annotations

import hashlib
import io
from dataclasses import dataclass
from pathlib import Path
from typing import Iterator, Optional

import cv2
import numpy as np
from PIL import Image
from pypdf import PdfReader
from pypdf.generic import ContentStream
import pypdfium2 as pdfium

DEFAULT_MAX_IMAGE_PIXELS = 25_000_000
HARD_MAX_IMAGE_PIXELS = 100_000_000


class OversizedImageError(ValueError):
    """Raised when an input image exceeds hard memory-protection pixel limits."""


@dataclass
class PdfExtractionResult:
    source_path: str
    sha256: str
    page_index: int
    page_count: int
    has_text_layer: bool
    text_layer_reliable: bool
    text_layer_reason: str
    text_char_count: int
    extraction_method: str
    image_width: int
    image_height: int
    embedded_image_count: int
    image_bgr: np.ndarray
    scale_applied: float = 1.0
    memory_guard_warning: Optional[str] = None


def compute_sha256(file_path: Path) -> str:
    """Compute SHA-256 hex digest of a file without modifying it."""
    hasher = hashlib.sha256()
    with file_path.open("rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            hasher.update(chunk)
    return hasher.hexdigest()


def verify_sha256(file_path: Path, expected_sha256: Optional[str]) -> str:
    """Verify file SHA-256 if expected hash is provided; always return actual hash."""
    actual = compute_sha256(file_path)
    if expected_sha256:
        if actual.lower() != expected_sha256.strip().lower():
            raise ValueError(
                f"SHA-256 mismatch for {file_path.name}: "
                f"expected={expected_sha256}, actual={actual}"
            )
    return actual


def _assess_text_layer_reliability(text: str, embedded_image_count: int) -> tuple[bool, bool, str]:
    """Heuristically judge whether a PDF page has a usable native text layer.

    Scanned PDFs sometimes contain an invisible, low-quality OCR text layer overlaid
    on top of a full-page scan image. We flag that case cautiously instead of blindly
    trusting any non-empty text stream.
    """
    cleaned = "".join(text.split())
    if not cleaned:
        return False, False, "no_text_layer"

    # Count printable CJK / ASCII alnum vs replacement/private-use/garbled chars
    garbled = sum(
        1
        for ch in cleaned
        if ch == "\ufffd" or (0xE000 <= ord(ch) <= 0xF8FF) or ord(ch) < 32
    )
    garbled_ratio = garbled / max(len(cleaned), 1)
    if garbled_ratio > 0.05:
        return True, False, f"high_garbled_char_ratio({garbled_ratio:.2%})"

    if len(cleaned) < 10:
        return True, False, "too_few_characters"

    # Presence of a large scan image alongside a text layer warrants caution (possible hidden OCR layer)
    if embedded_image_count > 0:
        return True, True, "text_present_with_embedded_images_verify_coordinates"

    return True, True, "native_text_layer_detected"


def extract_text_layer_in_roi(
    pdf_path: Path,
    page_index: int,
    norm_roi: tuple[float, float, float, float],
) -> list[dict]:
    """Extract characters/words inside a normalized ROI (x0, y0, x1, y1 in top-down [0, 1])
    when a PDF has a reliable native text layer.

    Uses pypdfium2 textpage coordinates so electronic PDFs do not require forced OCR.
    """
    doc = pdfium.PdfDocument(str(pdf_path))
    try:
        page = doc[page_index]
        page_w, page_h = page.get_size()
        textpage = page.get_textpage()
        n_chars = textpage.count_chars()
        if n_chars <= 0:
            return []

        rx0, ry0, rx1, ry1 = norm_roi
        items: list[dict] = []
        for idx in range(n_chars):
            ch = textpage.get_text_range(idx, 1)
            if not ch or ch.isspace():
                continue
            left, bottom, right, top = textpage.get_charbox(idx)
            # Convert PDF bottom-left coordinates to top-down normalized coordinates
            nx0 = left / page_w
            nx1 = right / page_w
            ny0 = 1.0 - (top / page_h)
            ny1 = 1.0 - (bottom / page_h)
            cx = 0.5 * (nx0 + nx1)
            cy = 0.5 * (ny0 + ny1)
            if rx0 <= cx <= rx1 and ry0 <= cy <= ry1:
                items.append(
                    {
                        "char": ch,
                        "nx0": nx0,
                        "ny0": ny0,
                        "nx1": nx1,
                        "ny1": ny1,
                        "cy": cy,
                    }
                )
        return items
    finally:
        doc.close()


def _pil_to_bgr(pil_img: Image.Image) -> np.ndarray:
    rgb = pil_img.convert("RGB")
    arr = np.array(rgb)
    return cv2.cvtColor(arr, cv2.COLOR_RGB2BGR)


def _apply_pixel_guard(
    bgr: np.ndarray,
    max_image_pixels: int = DEFAULT_MAX_IMAGE_PIXELS,
    hard_max_pixels: int = HARD_MAX_IMAGE_PIXELS,
) -> tuple[np.ndarray, float, Optional[str]]:
    """Protect low-RAM machines from extreme image dimensions."""
    h, w = bgr.shape[:2]
    pixels = h * w
    if pixels > hard_max_pixels:
        raise OversizedImageError(
            f"Image pixel count {w}x{h} ({pixels:,}) exceeds hard safety limit ({hard_max_pixels:,})."
        )
    if pixels <= max_image_pixels:
        return bgr, 1.0, None
    scale = (max_image_pixels / float(pixels)) ** 0.5
    new_w = max(1, int(round(w * scale)))
    new_h = max(1, int(round(h * scale)))
    resized = cv2.resize(bgr, (new_w, new_h), interpolation=cv2.INTER_AREA)
    warn = f"downscaled_for_memory_guard({w}x{h}->{new_w}x{new_h},scale={scale:.4f})"
    return resized, scale, warn


def get_page_count(input_path: Path) -> int:
    """Return number of pages without loading page images into memory."""
    if input_path.suffix.lower() != ".pdf":
        return 1
    reader = PdfReader(str(input_path))
    return len(reader.pages)


def iter_source_pages(
    input_path: Path,
    page_indices: Optional[list[int]] = None,
    expected_sha256: Optional[str] = None,
    render_dpi: int = 300,
    max_image_pixels: int = DEFAULT_MAX_IMAGE_PIXELS,
) -> Iterator[PdfExtractionResult]:
    """Yield one page at a time so multi-page PDFs never hold all pages in RAM simultaneously."""
    total = get_page_count(input_path)
    indices = page_indices if page_indices is not None else list(range(total))
    for i, pidx in enumerate(indices):
        yield load_source_image(
            input_path=input_path,
            page_index=pidx,
            expected_sha256=expected_sha256 if i == 0 else None,
            render_dpi=render_dpi,
            max_image_pixels=max_image_pixels,
        )


def _mat_mul_3x3(m1: tuple[float, ...], m2: tuple[float, ...]) -> tuple[float, ...]:
    """Multiply two 2D affine matrices represented as 6-tuples (a, b, c, d, e, f).

    PDF CTM concatenation is M_new = M_op * M_cur (row-vector convention [x, y, 1] * M).
    """
    a1, b1, c1, d1, e1, f1 = m1
    a2, b2, c2, d2, e2, f2 = m2
    return (
        a1 * a2 + b1 * c2,
        a1 * b2 + b1 * d2,
        c1 * a2 + d1 * c2,
        c1 * b2 + d1 * d2,
        e1 * a2 + f1 * c2 + e2,
        e1 * b2 + f1 * d2 + f2,
    )


def _count_page_image_xobjects(page) -> int:
    """Count Image XObjects from PDF page resources without decoding raster pixel data."""
    resources = page.get("/Resources")
    if resources is None:
        return 0
    xobjects = resources.get_object().get("/XObject")
    if xobjects is None:
        return 0
    count = 0
    for ref in xobjects.get_object().values():
        try:
            if ref.get_object().get("/Subtype") == "/Image":
                count += 1
        except Exception:
            continue
    return count


def _can_safely_extract_single_embedded_image(
    reader: PdfReader,
    page,
    raw_text: str,
    image_xobject_count: int,
) -> tuple[bool, str]:
    """Rigorously prove whether a PDF page consists solely of one uncropped, unrotated,
    unmasked image covering the full visible page with no other meaningful content.

    Inspects PDF metadata & content stream BEFORE decoding any raster bitmap so
    multi-image PDFs avoid wasting memory decoding unused embedded JPEGs.
    """
    if image_xobject_count == 0:
        return False, "no_embedded_images"
    if image_xobject_count > 1:
        return False, f"multiple_embedded_images({image_xobject_count})"
    if len("".join(raw_text.split())) > 0:
        return False, "mixed_text_and_image"
    if int(getattr(page, "rotation", 0) or 0) % 360 != 0:
        return False, f"page_rotated({page.rotation})"

    mb = page.mediabox
    cb = page.cropbox
    mb_coords = (float(mb.left), float(mb.bottom), float(mb.right), float(mb.top))
    cb_coords = (float(cb.left), float(cb.bottom), float(cb.right), float(cb.top))
    if any(abs(a - b) > 0.5 for a, b in zip(mb_coords, cb_coords)):
        return False, "page_cropped"

    # Reject if page carries annotations, stamps, comments, or AcroForm widgets
    annots = page.get("/Annots")
    if annots is not None:
        annot_obj = annots.get_object()
        if hasattr(annot_obj, "__len__") and len(annot_obj) > 0:
            return False, f"page_has_annotations({len(annot_obj)})"

    page_w = mb_coords[2] - mb_coords[0]
    page_h = mb_coords[3] - mb_coords[1]
    if page_w <= 0 or page_h <= 0:
        return False, "invalid_page_dimensions"

    # Inspect Resources: forbid extra visual layers (Fonts, Patterns, Shadings, transparent ExtGState)
    resources = page.get("/Resources")
    if resources is None:
        return False, "missing_page_resources"
    res_obj = resources.get_object()
    for overlay_key in ("/Pattern", "/Shading", "/Font"):
        val = res_obj.get(overlay_key)
        if val is not None and len(val.get_object()) > 0:
            return False, f"page_has_overlay_resource({overlay_key})"

    ext_gs = res_obj.get("/ExtGState")
    if ext_gs is not None:
        gs_dict = ext_gs.get_object()
        for gs_ref in gs_dict.values():
            gs = gs_ref.get_object()
            for alpha_key in ("/ca", "/CA"):
                if alpha_key in gs and float(gs[alpha_key]) < 0.999:
                    return False, "transparent_extgstate"
            bm = gs.get("/BM")
            if bm is not None and str(bm) != "/Normal":
                return False, f"non_normal_blend_mode({bm})"

    xobjects = res_obj.get("/XObject")
    if xobjects is None:
        return False, "missing_xobject_dict"
    xobj_dict = xobjects.get_object()
    if len(xobj_dict) != 1:
        return False, f"unexpected_xobject_count({len(xobj_dict)})"

    xobj_key, xobj_ref = next(iter(xobj_dict.items()))
    xobj = xobj_ref.get_object()
    if xobj.get("/Subtype") != "/Image":
        return False, f"non_image_xobject({xobj.get('/Subtype')})"
    if xobj.get("/SMask") is not None or xobj.get("/Mask") is not None:
        return False, "image_has_mask_or_smask"

    # Parse content stream to verify exact placement CTM and absence of overlays/vectors/clips
    contents = page.get_contents()
    if contents is None:
        return False, "missing_content_stream"
    try:
        stream = ContentStream(contents, reader)
    except Exception:
        return False, "unparseable_content_stream"

    allowed_ops = {b"q", b"Q", b"cm", b"Do", b"ri", b"gs", b"w", b"J", b"j", b"M", b"d", b"i"}
    ctm = (1.0, 0.0, 0.0, 1.0, 0.0, 0.0)
    stack: list[tuple[float, ...]] = []
    placements: list[tuple[str, tuple[float, ...]]] = []

    for operands, operator in stream.operations:
        op = operator if isinstance(operator, bytes) else str(operator).encode("ascii", "ignore")
        if op not in allowed_ops:
            return False, f"extra_drawing_operator({op.decode('ascii', 'ignore')})"
        if op == b"q":
            stack.append(ctm)
        elif op == b"Q":
            ctm = stack.pop() if stack else (1.0, 0.0, 0.0, 1.0, 0.0, 0.0)
        elif op == b"cm" and len(operands) == 6:
            vals = tuple(float(v) for v in operands)
            ctm = _mat_mul_3x3(vals, ctm)
        elif op == b"Do" and len(operands) == 1:
            placements.append((str(operands[0]), ctm))

    if len(placements) != 1:
        return False, f"unexpected_do_count({len(placements)})"
    placed_name, placed_ctm = placements[0]
    if placed_name != str(xobj_key):
        return False, "xobject_name_mismatch"

    a, b, c, d, e, f = placed_ctm
    # Must be axis-aligned without rotation/skew/flip
    if abs(b) > 1e-2 or abs(c) > 1e-2 or a <= 0 or d <= 0:
        return False, "non_axis_aligned_or_flipped_ctm"

    # Must match full visible MediaBox (>= 98% width & height, <= 1.5pt edge margin)
    w_cov = a / page_w
    h_cov = d / page_h
    if w_cov < 0.98 or h_cov < 0.98:
        return False, f"incomplete_page_coverage({w_cov:.3f}x{h_cov:.3f})"
    if (
        abs(e - mb_coords[0]) > 1.5
        or abs(f - mb_coords[1]) > 1.5
        or abs((e + a) - mb_coords[2]) > 1.5
        or abs((f + d) - mb_coords[3]) > 1.5
    ):
        return False, "image_bounds_do_not_match_mediabox"

    return True, "proven_single_fullpage_image"


def _render_pdf_page_safely(
    input_path: Path,
    page_index: int,
    render_dpi: int,
    max_image_pixels: int,
    fallback_reason: str,
) -> tuple[np.ndarray, float, Optional[str], str]:
    """Render full visible PDF page via pypdfium2, computing scale BEFORE bitmap allocation."""
    doc = pdfium.PdfDocument(str(input_path))
    try:
        p = doc[page_index]
        page_w_pt, page_h_pt = p.get_size()
        desired_scale = render_dpi / 72.0
        est_pixels = (page_w_pt * desired_scale) * (page_h_pt * desired_scale)
        warn: Optional[str] = None
        if est_pixels > max_image_pixels and page_w_pt > 0 and page_h_pt > 0:
            render_scale = (max_image_pixels / (page_w_pt * page_h_pt)) ** 0.5
            eff_dpi = int(round(render_scale * 72.0))
            warn = (
                f"render_scale_capped_before_alloc("
                f"page_pt={page_w_pt:.0f}x{page_h_pt:.0f},req_dpi={render_dpi},eff_dpi={eff_dpi})"
            )
            scale_ratio = render_scale / desired_scale
        else:
            render_scale = desired_scale
            eff_dpi = render_dpi
            scale_ratio = 1.0

        bitmap = p.render(scale=render_scale)
        pil_img = bitmap.to_pil()
        bgr = _pil_to_bgr(pil_img)
        pil_img.close()
        bitmap.close()
        method = f"pdfium_render_{eff_dpi}dpi({fallback_reason})"
        return bgr, scale_ratio, warn, method
    finally:
        doc.close()


def load_source_image(
    input_path: Path,
    page_index: int = 0,
    expected_sha256: Optional[str] = None,
    render_dpi: int = 300,
    max_image_pixels: int = DEFAULT_MAX_IMAGE_PIXELS,
) -> PdfExtractionResult:
    """Load an image file or extract/render a PDF page without losing visible content.

    For PDFs, directly extracts an embedded raw image ONLY when it is reliably proven
    that a single unmasked, unrotated, uncropped image covers the complete visible page
    with no other content. All other PDFs (stitched multi-image, logo+scan, mixed
    text+image, rotated, cropped, masked, or uncertain) are rendered in full via
    pypdfium2 with scale pre-calculated against `max_image_pixels`.
    """
    if not input_path.exists():
        raise FileNotFoundError(f"Input file not found: {input_path}")

    actual_sha = verify_sha256(input_path, expected_sha256)
    suffix = input_path.suffix.lower()

    if suffix != ".pdf":
        with Image.open(input_path) as pil_img:
            if pil_img.width * pil_img.height > HARD_MAX_IMAGE_PIXELS:
                raise OversizedImageError(
                    f"Image dimensions {pil_img.width}x{pil_img.height} exceed hard limit."
                )
            bgr = _pil_to_bgr(pil_img)
        bgr, scale, warn = _apply_pixel_guard(bgr, max_image_pixels=max_image_pixels)
        h, w = bgr.shape[:2]
        return PdfExtractionResult(
            source_path=str(input_path),
            sha256=actual_sha,
            page_index=0,
            page_count=1,
            has_text_layer=False,
            text_layer_reliable=False,
            text_layer_reason="raster_image_input",
            text_char_count=0,
            extraction_method="direct_image_load",
            image_width=w,
            image_height=h,
            embedded_image_count=1,
            image_bgr=bgr,
            scale_applied=scale,
            memory_guard_warning=warn,
        )

    reader = PdfReader(str(input_path))
    page_count = len(reader.pages)
    if page_index < 0 or page_index >= page_count:
        raise IndexError(f"page_index {page_index} out of range (pages={page_count})")

    page = reader.pages[page_index]
    raw_text = page.extract_text() or ""

    image_xobj_count = _count_page_image_xobjects(page)
    has_text, reliable, reason = _assess_text_layer_reliability(
        raw_text, image_xobj_count
    )

    can_lossless, lossless_reason = _can_safely_extract_single_embedded_image(
        reader, page, raw_text, image_xobj_count
    )

    if can_lossless:
        # Decode the single proven full-page image only when lossless extraction is actually used
        page_imgs = list(page.images)
        if len(page_imgs) == 1:
            img_obj = page_imgs[0]
            best_pil = img_obj.image
            if best_pil is None and img_obj.data:
                best_pil = Image.open(io.BytesIO(img_obj.data))
            if best_pil is not None:
                if best_pil.width * best_pil.height > HARD_MAX_IMAGE_PIXELS:
                    raise OversizedImageError(
                        f"Embedded PDF image {best_pil.width}x{best_pil.height} exceeds hard limit."
                    )
                bgr = _pil_to_bgr(best_pil)
                best_pil.close()
                bgr, scale, warn = _apply_pixel_guard(bgr, max_image_pixels=max_image_pixels)
                method = f"pdf_embedded_raw_image:{img_obj.name}"
            else:
                can_lossless = False
                lossless_reason = "embedded_image_decode_failed"
        else:
            can_lossless = False
            lossless_reason = f"page_images_count_mismatch({len(page_imgs)})"

    if not can_lossless:
        bgr, scale, warn, method = _render_pdf_page_safely(
            input_path=input_path,
            page_index=page_index,
            render_dpi=render_dpi,
            max_image_pixels=max_image_pixels,
            fallback_reason=lossless_reason,
        )

    h, w = bgr.shape[:2]
    return PdfExtractionResult(
        source_path=str(input_path),
        sha256=actual_sha,
        page_index=page_index,
        page_count=page_count,
        has_text_layer=has_text,
        text_layer_reliable=reliable,
        text_layer_reason=reason,
        text_char_count=len("".join(raw_text.split())),
        extraction_method=method,
        image_width=w,
        image_height=h,
        embedded_image_count=image_xobj_count,
        image_bgr=bgr,
        scale_applied=scale,
        memory_guard_warning=warn,
    )
