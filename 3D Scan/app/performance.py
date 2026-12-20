"""Explicit CPU quality budgets and candidate pairs for ordered capture loops."""
from dataclasses import asdict, dataclass
import os
from pathlib import Path
import re
import shutil


@dataclass(frozen=True)
class Quality:
    resolution_level: int
    min_resolution: int
    refine: bool
    texture_size: int
    max_images: int | None = None
    max_image_size: int = 2000
    sift_max_features: int | None = None
    dense_views: int | None = None
    auto_threads: bool = False


PRESETS = {
    'detailed': Quality(0, 640, True, 4096),
    'balanced': Quality(1, 320, True, 4096),
    'fast': Quality(
        resolution_level=1,
        min_resolution=320,
        refine=False,
        texture_size=2048,
        max_images=60,
        max_image_size=1400,
        sift_max_features=4096,
        dense_views=4,
        auto_threads=True,
    ),
    'preview': Quality(2, 256, False, 2048),
}
CAPTURE_ORDERS = {'unordered', 'ordered'}
_CAM_RING_RE = re.compile(r'CAM(\d+)', re.IGNORECASE)


def resolve_threads(auto_threads: bool = False) -> int:
    """Use 4 threads for legacy presets unless SCAN_MAX_THREADS overrides; scale for fast preset."""
    env_raw = os.getenv('SCAN_MAX_THREADS', '').strip()
    if env_raw:
        try:
            configured = int(env_raw)
            if configured > 0:
                return max(1, min(configured, 32))
            if configured == 0:
                return max(1, min(os.cpu_count() or 4, 16))
        except ValueError:
            pass
    if auto_threads:
        return max(4, min(os.cpu_count() or 4, 16))
    return 4


def settings(quality='detailed', capture_order='unordered'):
    # Missing options in an already persisted job keep its original quality.
    if quality not in PRESETS or capture_order not in CAPTURE_ORDERS:
        raise ValueError('Invalid scan quality or capture order')
    return {**asdict(PRESETS[quality]), 'quality': quality, 'capture_order': capture_order}


def _uniform_loop_sample(items: list[Path], limit: int) -> list[Path]:
    if len(items) <= limit:
        return list(items)
    total = len(items)
    # Equal angular stride around a closed 360-degree ring avoids seam bunching.
    indices = [int(i * total / limit) for i in range(limit)]
    return [items[idx] for idx in indices]


def select_uniform_images(paths: list[Path], max_images: int | None) -> list[Path]:
    """Select evenly spaced views while preserving natural capture order and camera rings."""
    ordered = sorted(
        (p for p in paths if p.is_file()),
        key=lambda p: [int(tok) if tok.isdigit() else tok.lower() for tok in re.split(r'(\d+)', p.name)],
    )
    if not max_images or len(ordered) <= max_images:
        return ordered
    rings: dict[str, list[Path]] = {}
    for path in ordered:
        match = _CAM_RING_RE.search(path.stem)
        if not match:
            rings.clear()
            break
        rings.setdefault(match.group(1), []).append(path)
    if len(rings) > 1:
        ring_keys = sorted(rings, key=lambda key: int(key))
        base = max_images // len(ring_keys)
        remainder = max_images % len(ring_keys)
        selected: list[Path] = []
        for idx, key in enumerate(ring_keys):
            quota = base + (1 if idx < remainder else 0)
            if quota > 0:
                selected.extend(_uniform_loop_sample(rings[key], quota))
        return selected
    return _uniform_loop_sample(ordered, max_images)


def materialize_image_subset(source_dir: Path, target_dir: Path, max_images: int | None) -> tuple[Path, int, int]:
    """Return (working_images_dir, original_count, selected_count) without altering source_dir."""
    all_files = [p for p in source_dir.iterdir() if p.is_file()]
    original_count = len(all_files)
    if not max_images or original_count <= max_images:
        return source_dir, original_count, original_count
    selected = select_uniform_images(all_files, max_images)
    if target_dir.exists():
        shutil.rmtree(target_dir)
    target_dir.mkdir(parents=True, exist_ok=True)
    for src in selected:
        dst = target_dir / src.name
        try:
            os.link(src, dst)
        except OSError:
            shutil.copyfile(src, dst)
    return target_dir, original_count, len(selected)


def ordered_pairs(names, overlap=8, anchor_count=12):
    """Nearby views, loop closure and global anchors across multiple capture rings.

    The caller must supply capture order, not arbitrary filesystem order. Every
    photograph is retained. Geometric matching still verifies each candidate.
    """
    if len(names) != len(set(names)) or any(any(c.isspace() for c in n) for n in names):
        raise ValueError('Pair names must be unique and contain no whitespace')
    count = len(names)
    if count < 2:
        return []
    pairs = set()
    anchors = {i * count // min(anchor_count, count) for i in range(min(anchor_count, count))}
    for i in range(count):
        candidates = {(i + step) % count for step in range(1, min(overlap, count-1) + 1)} | anchors
        for j in candidates:
            if i != j:
                pairs.add(tuple(sorted((i, j))))
    return [(names[i], names[j]) for i, j in sorted(pairs)]
