#!/usr/bin/env python3
"""
Tomato Leaf & Affected-Area Analyzer (OpenCV)

Processes tomato leaf photos (e.g., uploaded from a cellphone) to:
1. Accurately segment the foreground leaf (healthy + diseased tissue) from the background.
2. Detect visibly affected areas (yellowing/chlorosis, brown/black spots, necrosis)
   strictly within the segmented leaf.
3. Count affected pixels vs. total leaf pixels and compute affected-area percentage.
4. Save annotated verification images and a CSV summary report.
"""

from __future__ import annotations

import argparse
import csv
from dataclasses import dataclass
from pathlib import Path

import cv2
import numpy as np

IMAGE_EXTENSIONS = {".jpg", ".jpeg", ".png", ".bmp", ".webp", ".tif", ".tiff"}
_REMBG_SESSION = None


def is_ai_available() -> bool:
    try:
        import rembg  # noqa: F401
        return True
    except ImportError:
        return False


def get_rembg_session():
    global _REMBG_SESSION
    if _REMBG_SESSION is None:
        import rembg
        _REMBG_SESSION = rembg.new_session("u2net")
    return _REMBG_SESSION


@dataclass
class LeafAnalysisResult:
    image_path: Path
    total_leaf_pixels: int
    healthy_pixels: int
    affected_pixels: int
    affected_percentage: float
    severity: str
    output_image_path: Path


def classify_severity(percentage: float) -> str:
    if percentage < 1.0:
        return "Healthy"
    if percentage < 10.0:
        return "Mild"
    if percentage < 25.0:
        return "Moderate"
    if percentage < 50.0:
        return "Severe"
    return "Critical"


def resize_for_processing(image: np.ndarray, max_dim: int = 1024) -> np.ndarray:
    h, w = image.shape[:2]
    longest = max(h, w)
    if longest <= max_dim:
        return image
    scale = max_dim / float(longest)
    new_w = max(1, int(round(w * scale)))
    new_h = max(1, int(round(h * scale)))
    return cv2.resize(image, (new_w, new_h), interpolation=cv2.INTER_AREA)


def auto_white_balance(bgr: np.ndarray) -> np.ndarray:
    """Gentle clamped Gray-World white balance to reduce warm/cool lighting cast."""
    img_f = bgr.astype(np.float32)
    means = img_f.mean(axis=(0, 1)) + 1e-6
    gray_mean = float(means.mean())
    gains = np.clip(gray_mean / means, 0.85, 1.18)
    # Blend 35% toward balanced to avoid desaturating close-up green leaves
    gains = 1.0 + 0.35 * (gains - 1.0)
    balanced = np.clip(img_f * gains, 0, 255).astype(np.uint8)
    return balanced


def normalize_lighting(bgr: np.ndarray) -> np.ndarray:
    """Reduce scanline/sensor noise, then apply gentle white-balance + CLAHE."""
    denoised = cv2.bilateralFilter(bgr, d=5, sigmaColor=25, sigmaSpace=25)
    balanced = auto_white_balance(denoised)
    lab = cv2.cvtColor(balanced, cv2.COLOR_BGR2LAB)
    l_chan, a_chan, b_chan = cv2.split(lab)
    clahe = cv2.createCLAHE(clipLimit=2.0, tileGridSize=(8, 8))
    l_norm = clahe.apply(l_chan)
    merged = cv2.merge((l_norm, a_chan, b_chan))
    return cv2.cvtColor(merged, cv2.COLOR_LAB2BGR)


def fill_enclosed_holes(mask: np.ndarray, max_hole_ratio: float = 0.015) -> np.ndarray:
    """
    Fill only small-to-medium interior lesion holes surrounded by foreground,
    ignoring large background pockets trapped between separate leaves.
    """
    h, w = mask.shape[:2]
    padded = np.zeros((h + 2, w + 2), dtype=np.uint8)
    padded[1:-1, 1:-1] = mask
    flood = padded.copy()
    cv2.floodFill(flood, np.zeros((h + 4, w + 4), dtype=np.uint8), (0, 0), 255)
    holes = cv2.bitwise_not(flood)[1:-1, 1:-1]

    fg_area = max(1, int(np.count_nonzero(mask)))
    max_hole_area = max(250, int(fg_area * max_hole_ratio))

    contours, _ = cv2.findContours(holes, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
    small_holes = np.zeros_like(mask)
    for c in contours:
        if cv2.contourArea(c) <= max_hole_area:
            cv2.drawContours(small_holes, [c], -1, 255, thickness=cv2.FILLED)

    return cv2.bitwise_or(mask, small_holes)


def _filter_to_center_leaf(mask: np.ndarray) -> np.ndarray:
    """Keep only the single main leaf contour closest to / overlapping the center ROI."""
    h, w = mask.shape[:2]
    x1, x2 = int(w * 0.22), int(w * 0.78)
    y1, y2 = int(h * 0.16), int(h * 0.84)
    center_roi = np.zeros((h, w), dtype=np.uint8)
    center_roi[y1:y2, x1:x2] = 255

    contours, _ = cv2.findContours(mask, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
    if not contours:
        return mask

    cx_img, cy_img = w * 0.5, h * 0.5
    best_contour = None
    best_score = -1.0
    for c in contours:
        area = cv2.contourArea(c)
        if area < 0.005 * (h * w):
            continue
        c_mask = np.zeros((h, w), dtype=np.uint8)
        cv2.drawContours(c_mask, [c], -1, 255, thickness=cv2.FILLED)
        overlap = int(np.count_nonzero(cv2.bitwise_and(c_mask, center_roi)))
        if overlap == 0:
            continue
        m = cv2.moments(c)
        if m["m00"] > 0:
            cx, cy = m["m10"] / m["m00"], m["m01"] / m["m00"]
        else:
            cx, cy = cx_img, cy_img
        dist_norm = np.hypot((cx - cx_img) / w, (cy - cy_img) / h)
        score = overlap / (1.0 + 2.5 * dist_norm)
        if score > best_score:
            best_score = score
            best_contour = c

    if best_contour is None:
        return mask

    out = np.zeros((h, w), dtype=np.uint8)
    cv2.drawContours(out, [best_contour], -1, 255, thickness=cv2.FILLED)
    return cv2.bitwise_and(mask, out)


def segment_leaf(
    bgr: np.ndarray, use_grabcut: bool = False, focus_center: bool = False
) -> np.ndarray:
    """
    Segment the foreground leaf (both green tissue and internal/edge lesions)
    while rejecting out-of-focus or non-leaf backgrounds.
    When `focus_center=True`, keeps only the single main leaf inside the center guide area.
    Returns a binary uint8 mask (0 or 255).
    """
    hsv = cv2.cvtColor(bgr, cv2.COLOR_BGR2HSV)
    lab = cv2.cvtColor(bgr, cv2.COLOR_BGR2LAB)
    h, s, v = cv2.split(hsv)
    _, a_chan, b_chan = cv2.split(lab)

    b_f, g_f, r_f = cv2.split(bgr.astype(np.float32))
    exg = (2.0 * g_f - r_f - b_f) / (r_f + g_f + b_f + 1e-6)

    # 1. Seed with confident green leaf pixels (stricter in center-focus farm mode)
    if focus_center:
        green_seed = (
            (h >= 30) & (h <= 95) & (s >= 30) & (v >= 28) & ((a_chan < 123) & (exg > 0.03))
        ).astype(np.uint8) * 255
    else:
        green_seed = (
            (h >= 30) & (h <= 95) & (s >= 25) & (v >= 25) & ((a_chan < 124) | (exg > 0.02))
        ).astype(np.uint8) * 255

    # Local sharpness map to help separate sharp foreground leaves from blurry bokeh
    gray = cv2.cvtColor(bgr, cv2.COLOR_BGR2GRAY)
    lap = np.abs(cv2.Laplacian(gray, cv2.CV_32F, ksize=3))
    sharpness = cv2.GaussianBlur(lap, (7, 7), 0)
    if np.any(green_seed > 0):
        sharp_thresh = max(5.5, float(np.percentile(sharpness[green_seed > 0], 25)))
    else:
        sharp_thresh = 5.5
    is_sharp = sharpness >= sharp_thresh

    kernel_tiny = cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (3, 3))
    kernel_small = cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (5, 5))
    kernel_med = cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (11, 11))

    # Keep sharp green regions (fallback to all green_seed if image is uniformly soft)
    sharp_green = cv2.bitwise_and(green_seed, (is_sharp.astype(np.uint8) * 255))
    if np.count_nonzero(sharp_green) > 0.02 * bgr.shape[0] * bgr.shape[1]:
        seed_clean = sharp_green
    else:
        seed_clean = green_seed

    seed_clean = cv2.morphologyEx(seed_clean, cv2.MORPH_OPEN, kernel_tiny)

    contours, _ = cv2.findContours(seed_clean, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
    leaf_mask = np.zeros(bgr.shape[:2], dtype=np.uint8)
    if not contours:
        return leaf_mask

    img_area = bgr.shape[0] * bgr.shape[1]
    largest = max(contours, key=cv2.contourArea)
    largest_area = cv2.contourArea(largest)
    if largest_area < 0.005 * img_area:
        return leaf_mask

    # Keep smooth healthy leaf interiors inside the detected leaf boundary
    valid_contours = [c for c in contours if cv2.contourArea(c) >= 0.02 * largest_area]
    outer_poly = np.zeros(bgr.shape[:2], dtype=np.uint8)
    cv2.drawContours(outer_poly, valid_contours, -1, 255, thickness=cv2.FILLED)
    leaf_mask = cv2.bitwise_and(green_seed, outer_poly)
    leaf_mask = fill_enclosed_holes(leaf_mask)

    # 2. Include sharp brown/yellow/dark-purple edge lesions touching the green leaf.
    # Area limits + dark-value check on purple prevent purplish/brown ESP32-CAM
    # backgrounds, pots, and soil from being merged into the leaf mask.
    green_area = max(1, int(np.count_nonzero(leaf_mask)))
    max_edge_lesion_area = min(4000, max(500, int(green_area * 0.08)))

    lesion_cand = (
        (leaf_mask == 0)
        & is_sharp
        & (
            ((h <= 34) & (s >= 38) & (v >= 45))
            | ((h >= 120) & (s >= 28) & (v >= 20) & (v <= 105))
        )
    ).astype(np.uint8) * 255
    lesion_cand = cv2.morphologyEx(lesion_cand, cv2.MORPH_OPEN, kernel_tiny)
    touch_zone = cv2.dilate(leaf_mask, kernel_tiny, iterations=1)
    num_labels, labels, stats, _ = cv2.connectedComponentsWithStats(lesion_cand)
    for lbl in range(1, num_labels):
        area = stats[lbl, cv2.CC_STAT_AREA]
        if 120 <= area <= max_edge_lesion_area:
            comp_mask = labels == lbl
            if np.any((touch_zone > 0) & comp_mask):
                leaf_mask[comp_mask] = 255

    dark_spot_cand = ((leaf_mask == 0) & is_sharp & (v < 40)).astype(np.uint8) * 255
    touch_zone = cv2.dilate(leaf_mask, kernel_tiny, iterations=1)
    num_d, labels_d, stats_d, _ = cv2.connectedComponentsWithStats(dark_spot_cand)
    for lbl in range(1, num_d):
        area = stats_d[lbl, cv2.CC_STAT_AREA]
        if 20 <= area <= 800:
            comp_mask = labels_d == lbl
            if np.any((touch_zone > 0) & comp_mask):
                leaf_mask[comp_mask] = 255

    # Include pale/bleached warm-gray leaf edges & spots (high LAB b*, not cool blue-gray bg)
    pale_cand = (
        (leaf_mask == 0)
        & is_sharp
        & (b_chan >= 127)
        & (v >= 80)
        & ((h <= 85) | (h >= 120))
    ).astype(np.uint8) * 255
    pale_cand = cv2.morphologyEx(pale_cand, cv2.MORPH_OPEN, kernel_tiny)
    touch_zone = cv2.dilate(leaf_mask, kernel_tiny, iterations=1)
    num_p, labels_p, stats_p, _ = cv2.connectedComponentsWithStats(pale_cand)
    for lbl in range(1, num_p):
        area = stats_p[lbl, cv2.CC_STAT_AREA]
        if 25 <= area <= 2500:
            comp_mask = labels_p == lbl
            if np.any((touch_zone > 0) & comp_mask):
                leaf_mask[comp_mask] = 255

    leaf_mask = cv2.morphologyEx(leaf_mask, cv2.MORPH_CLOSE, kernel_tiny)
    leaf_mask = fill_enclosed_holes(leaf_mask)
    if focus_center:
        leaf_mask = _filter_to_center_leaf(leaf_mask)

    if use_grabcut and np.count_nonzero(leaf_mask) > 0:
        gc_mask = np.full(bgr.shape[:2], cv2.GC_PR_BGD, dtype=np.uint8)
        eroded = cv2.erode(leaf_mask, kernel_small, iterations=1)
        dilated = cv2.dilate(leaf_mask, kernel_med, iterations=2)
        gc_mask[dilated == 0] = cv2.GC_BGD
        gc_mask[leaf_mask > 0] = cv2.GC_PR_FGD
        gc_mask[eroded > 0] = cv2.GC_FGD

        bgd_model = np.zeros((1, 65), np.float64)
        fgd_model = np.zeros((1, 65), np.float64)
        cv2.grabCut(bgr, gc_mask, None, bgd_model, fgd_model, 3, cv2.GC_INIT_WITH_MASK)
        refined = np.where(
            (gc_mask == cv2.GC_FGD) | (gc_mask == cv2.GC_PR_FGD), 255, 0
        ).astype(np.uint8)
        refined = fill_enclosed_holes(refined)

        contours, _ = cv2.findContours(refined, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
        leaf_mask.fill(0)
        if contours:
            largest = max(contours, key=cv2.contourArea)
            largest_area = cv2.contourArea(largest)
            valid = [c for c in contours if cv2.contourArea(c) >= 0.20 * largest_area]
            outer_poly = np.zeros(bgr.shape[:2], dtype=np.uint8)
            cv2.drawContours(outer_poly, valid, -1, 255, thickness=cv2.FILLED)
            leaf_mask = cv2.bitwise_and(refined, outer_poly)
            leaf_mask = fill_enclosed_holes(leaf_mask)

    return leaf_mask


def segment_leaf_ai(bgr: np.ndarray) -> np.ndarray:
    """Segment the foreground leaf using rembg (U2-Net) AI background removal."""
    import rembg

    rgb = cv2.cvtColor(bgr, cv2.COLOR_BGR2RGB)
    session = get_rembg_session()
    alpha = rembg.remove(rgb, session=session, only_mask=True)
    mask = (np.asarray(alpha) >= 64).astype(np.uint8) * 255

    kernel_tiny = cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (3, 3))
    mask = cv2.morphologyEx(mask, cv2.MORPH_OPEN, kernel_tiny)
    contours, _ = cv2.findContours(mask, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
    if not contours:
        return mask

    largest = max(contours, key=cv2.contourArea)
    largest_area = cv2.contourArea(largest)
    if largest_area < 0.005 * bgr.shape[0] * bgr.shape[1]:
        return np.zeros(bgr.shape[:2], dtype=np.uint8)

    valid = [c for c in contours if cv2.contourArea(c) >= 0.01 * largest_area]
    outer_poly = np.zeros(bgr.shape[:2], dtype=np.uint8)
    cv2.drawContours(outer_poly, valid, -1, 255, thickness=cv2.FILLED)
    mask = cv2.bitwise_and(mask, outer_poly)
    return fill_enclosed_holes(mask)


def detect_affected_areas(
    bgr: np.ndarray, leaf_mask: np.ndarray, sensitivity: float = 0.0
) -> np.ndarray:
    """
    Identify visibly affected pixels (chlorosis/yellow, brown/blight, dark necrosis)
    strictly inside `leaf_mask`, while ignoring small bright specular water glints.
    `sensitivity` in [-1.0, 1.0] tunes strictness (0.0 = balanced default).
    Returns a binary uint8 mask (0 or 255).
    """
    sens = float(np.clip(sensitivity, -1.0, 1.0))
    hue_cut = int(round(29 + sens * 4))
    a_cut = int(round(125 - sens * 4))
    dark_cut = int(round(55 + sens * 12))

    hsv = cv2.cvtColor(bgr, cv2.COLOR_BGR2HSV)
    lab = cv2.cvtColor(bgr, cv2.COLOR_BGR2LAB)

    h, s, v = cv2.split(hsv)
    _, a_chan, _ = cv2.split(lab)

    b_f, g_f, r_f = cv2.split(bgr.astype(np.float32))
    total_rgb = r_f + g_f + b_f + 1e-6
    exg = (2.0 * g_f - r_f - b_f) / total_rgb

    # Healthy green leaf tissue criteria
    healthy_hsv = (h >= hue_cut + 1) & (h <= 95) & (s >= 25) & (v >= 30)
    healthy_greenness = (a_chan < a_cut) | (exg > (0.02 - sens * 0.01))
    healthy_mask = healthy_hsv & healthy_greenness

    # Visibly affected tissue inside leaf:
    # 1. Yellow / orange / brown lesions
    yellow_brown = (h <= hue_cut) & (s >= 28) & (v >= 25)
    # 2. Dark / purplish necrotic spots (skip healthy green leaves that are simply in shadow)
    in_shadow_green = (h >= 30) & (h <= 95) & (exg > 0.03) & (v >= 22)
    dark_necrotic = (
        (v < 28)
        | ((v < dark_cut) & (~in_shadow_green))
        | ((h >= 120) & (s >= 28) & (v <= 115))
    )
    # 3. Specular water-droplet glints (pure bright white & low saturation) are excluded
    specular_glint = (s < 25) & (v > 215)

    affected = (
        (leaf_mask > 0)
        & (~specular_glint)
        & ((~healthy_mask) | yellow_brown | dark_necrotic)
    )

    affected_mask = affected.astype(np.uint8) * 255
    kernel = cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (3, 3))
    inner_leaf = cv2.erode(leaf_mask, kernel, iterations=1)
    affected_mask = cv2.morphologyEx(affected_mask, cv2.MORPH_OPEN, kernel)
    affected_mask = cv2.bitwise_and(affected_mask, inner_leaf)
    return affected_mask


def create_visualization(
    bgr: np.ndarray,
    leaf_mask: np.ndarray,
    affected_mask: np.ndarray,
    total_px: int,
    affected_px: int,
    percentage: float,
    severity: str,
) -> np.ndarray:
    """Render leaf contour (cyan) and affected overlay (red) with auto-scaled banner."""
    vis = bgr.copy()

    red_overlay = vis.copy()
    red_overlay[affected_mask > 0] = (0, 0, 255)
    vis = cv2.addWeighted(red_overlay, 0.45, vis, 0.55, 0)

    contours, _ = cv2.findContours(leaf_mask, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
    cv2.drawContours(vis, contours, -1, (255, 255, 0), 2)

    banner_text = f"Affected: {percentage:.2f}% ({severity}) | {affected_px}/{total_px} px"
    img_w = vis.shape[1]
    font_scale = min(0.65, max(0.38, (img_w - 32) / 920.0))
    thickness = 1 if font_scale < 0.5 else 2
    (text_w, text_h), _ = cv2.getTextSize(
        banner_text, cv2.FONT_HERSHEY_SIMPLEX, font_scale, thickness
    )
    box_w = min(img_w - 16, text_w + 20)
    cv2.rectangle(vis, (8, 8), (8 + box_w, 18 + text_h + 10), (0, 0, 0), -1)
    cv2.putText(
        vis,
        banner_text,
        (16, 16 + text_h),
        cv2.FONT_HERSHEY_SIMPLEX,
        font_scale,
        (255, 255, 255),
        thickness,
        cv2.LINE_AA,
    )
    return vis


def analyze_image(
    image_path: Path,
    output_dir: Path,
    use_grabcut: bool = False,
    use_ai: bool = False,
    sensitivity: float = 0.0,
    focus_center: bool = False,
    max_dim: int = 1024,
) -> LeafAnalysisResult:
    raw = cv2.imread(str(image_path))
    if raw is None:
        raise ValueError(f"Could not read image: {image_path}")

    resized = resize_for_processing(raw, max_dim=max_dim)
    normalized = normalize_lighting(resized)

    if use_ai and is_ai_available():
        cv_mask = segment_leaf(normalized, use_grabcut=use_grabcut, focus_center=focus_center)
        try:
            ai_mask = segment_leaf_ai(resized)
            if np.count_nonzero(ai_mask) > 0:
                leaf_mask = _filter_to_center_leaf(ai_mask) if focus_center else ai_mask
            else:
                leaf_mask = cv_mask
        except Exception as exc:
            print(f"AI segmentation unavailable, falling back to OpenCV: {exc}")
            leaf_mask = cv_mask
    else:
        leaf_mask = segment_leaf(normalized, use_grabcut=use_grabcut, focus_center=focus_center)
    affected_mask = detect_affected_areas(normalized, leaf_mask, sensitivity=sensitivity)

    total_px = int(np.count_nonzero(leaf_mask))
    affected_px = int(np.count_nonzero(affected_mask))
    healthy_px = max(0, total_px - affected_px)
    percentage = (affected_px / total_px * 100.0) if total_px > 0 else 0.0
    severity = classify_severity(percentage)

    vis = create_visualization(
        resized, leaf_mask, affected_mask, total_px, affected_px, percentage, severity
    )

    output_dir.mkdir(parents=True, exist_ok=True)
    out_path = output_dir / f"{image_path.stem}_analyzed.png"
    cv2.imwrite(str(out_path), vis)

    return LeafAnalysisResult(
        image_path=image_path,
        total_leaf_pixels=total_px,
        healthy_pixels=healthy_px,
        affected_pixels=affected_px,
        affected_percentage=percentage,
        severity=severity,
        output_image_path=out_path,
    )


def collect_images(target: Path) -> list[Path]:
    if target.is_file():
        return [target]
    if target.is_dir():
        return sorted(
            p for p in target.iterdir() if p.is_file() and p.suffix.lower() in IMAGE_EXTENSIONS
        )
    raise FileNotFoundError(f"Input path does not exist: {target}")


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Analyze tomato leaf photos for leaf area and visibly affected percentage."
    )
    parser.add_argument(
        "input",
        type=Path,
        help="Path to a tomato leaf image or a folder of images.",
    )
    parser.add_argument(
        "-o",
        "--output-dir",
        type=Path,
        default=Path("output"),
        help="Directory to save annotated images and results.csv (default: ./output).",
    )
    parser.add_argument(
        "--grabcut",
        action="store_true",
        help="Enable GrabCut boundary refinement (slower, helpful on busier backgrounds).",
    )
    parser.add_argument(
        "--ai",
        action="store_true",
        help="Use rembg (U2-Net) AI foreground leaf segmentation for highest accuracy.",
    )
    parser.add_argument(
        "--sensitivity",
        type=float,
        default=0.0,
        help="Damage detection sensitivity from -1.0 (strict) to 1.0 (sensitive).",
    )
    parser.add_argument(
        "--max-dim",
        type=int,
        default=1024,
        help="Max image dimension for processing (default: 1024).",
    )
    args = parser.parse_args()

    images = collect_images(args.input)
    if not images:
        print(f"No supported images found in {args.input}")
        return

    results: list[LeafAnalysisResult] = []
    for img_path in images:
        res = analyze_image(
            img_path,
            args.output_dir,
            use_grabcut=args.grabcut,
            use_ai=args.ai,
            sensitivity=args.sensitivity,
            max_dim=args.max_dim,
        )
        results.append(res)
        print(
            f"{img_path.name}: {res.affected_percentage:.2f}% affected "
            f"({res.severity}) | leaf={res.total_leaf_pixels} px, "
            f"affected={res.affected_pixels} px -> {res.output_image_path}"
        )

    csv_path = args.output_dir / "results.csv"
    with csv_path.open("w", newline="", encoding="utf-8") as f:
        writer = csv.writer(f)
        writer.writerow(
            [
                "image",
                "total_leaf_pixels",
                "healthy_pixels",
                "affected_pixels",
                "affected_percentage",
                "severity",
                "output_image",
            ]
        )
        for r in results:
            writer.writerow(
                [
                    r.image_path.name,
                    r.total_leaf_pixels,
                    r.healthy_pixels,
                    r.affected_pixels,
                    f"{r.affected_percentage:.2f}",
                    r.severity,
                    r.output_image_path.name,
                ]
            )
    print(f"\nSaved summary CSV to {csv_path}")


if __name__ == "__main__":
    main()
