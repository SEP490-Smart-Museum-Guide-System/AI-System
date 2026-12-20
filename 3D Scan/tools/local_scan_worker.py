"""Container-side local runner. Reuses the API pipeline without creating DB jobs."""
import argparse
import json
import logging
from pathlib import Path
import shutil
import sqlite3
import struct
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from app import reconstruction as pipeline
from app.performance import materialize_image_subset, resolve_threads, settings as performance_settings
from app.validation import validate_image
from tools.audit_dataset_cameras import run as audit_cameras, image_key


def write_status(root, **changes):
    path = root / 'status.json'
    state = json.loads(path.read_text(encoding='utf-8')) if path.exists() else {}
    state.update(changes)
    temp = path.with_suffix('.tmp')
    temp.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding='utf-8')
    temp.replace(path)
    print(f"[{state.get('status')}] {state.get('progress', 0)}% {state.get('error', '')}", flush=True)


def prepare_priors(root, report, on_progress=None, *, images=None, threads=4, sift_max_features=None):
    """Match source-image features and triangulate with fixed, audited camera priors."""
    audit = root / 'camera-audit'
    database = root / 'features.db'
    images = images if images is not None else root / 'input'
    K = report['selected']
    extract_cmd = [
        'colmap', 'feature_extractor', '--database_path', str(database),
        '--image_path', str(images), '--ImageReader.single_camera', '1',
        '--ImageReader.camera_model', 'PINHOLE', '--ImageReader.camera_params',
        ','.join(str(K[k]) for k in ('fx', 'fy', 'cx', 'cy')),
        '--SiftExtraction.use_gpu', '0', '--SiftExtraction.num_threads', str(threads),
    ]
    if sift_max_features:
        extract_cmd.extend(['--SiftExtraction.max_num_features', str(sift_max_features)])
    pipeline._run(extract_cmd, root, 'COLMAP CPU features')
    if on_progress:
        on_progress(progress=20)
    with sqlite3.connect(database) as connection:
        records = connection.execute('SELECT name, image_id, camera_id FROM images').fetchall()
    ids = {name: (image_id, camera_id) for name, image_id, camera_id in records}
    priors = audit / 'known-cameras'
    lines = (priors / 'images.txt').read_text().splitlines()
    aligned = []
    for line in lines:
        if not line.strip():
            continue
        fields = line.split()
        if fields[9] not in ids:
            continue
        fields[0], fields[8] = map(str, ids[fields[9]])
        aligned.append(' '.join(fields) + '\n\n')
    (priors / 'images.txt').write_text(''.join(aligned))
    camera_ids = {row[2] for row in records}
    if len(camera_ids) != 1:
        raise ValueError('Expected one camera calibration in feature database')
    fields = (priors / 'cameras.txt').read_text().split()
    fields[0] = str(next(iter(camera_ids)))
    (priors / 'cameras.txt').write_text(' '.join(fields) + '\n')
    # Include close views within and across the two LR3D camera rings.
    names = sorted(ids)
    frames = {name: image_key(Path(name))[1] for name in names}
    orbit_frames = sorted(set(frames.values()))
    stride = max(1, round(90 / max(1, len(orbit_frames))))
    frame_window = max(5, stride * 3)
    pairs = []
    for index, first in enumerate(names):
        for second in names[index + 1:]:
            difference = abs(frames[first] - frames[second])
            if min(difference, 90 - difference) <= frame_window:
                pairs.append(f'{first} {second}\n')
    pair_file = root / 'pairs.txt'
    pair_file.write_text(''.join(pairs))
    pipeline._run(['colmap', 'matches_importer', '--database_path', str(database),
                   '--match_list_path', str(pair_file), '--match_type', 'pairs',
                   '--SiftMatching.use_gpu', '0', '--SiftMatching.num_threads', str(threads)],
                  root, 'COLMAP CPU neighboring matches')
    if on_progress:
        on_progress(progress=28)
    sparse = root / 'fixed-sparse'
    sparse.mkdir()
    pipeline._run(['colmap', 'point_triangulator', '--database_path', str(database),
                   '--image_path', str(images), '--input_path', str(priors),
                   '--output_path', str(sparse), '--refine_intrinsics', '0',
                   '--Mapper.fix_existing_images', '1'], root, 'COLMAP fixed camera triangulation')
    with (sparse / 'points3D.bin').open('rb') as file:
        count = struct.unpack('<Q', file.read(8))[0]
    if count == 0:
        raise ValueError('No triangulated feature tracks; cannot reconstruct from these cameras')
    return sparse


def prepare_images(source, root, config, managed_upload):
    # Only the job runner opts into the API-owned, already decoded dataset.
    # The offline CLI and older jobs still perform full file validation.
    sizes = config.get('validated_sizes')
    if managed_upload and sizes is not None:
        images = root / 'dataset' / 'images'
        entries = list(images.iterdir())
        if (images.resolve() != root.resolve() / 'dataset' / 'images'
                or len(entries) != len(config['images'])
                or set(config['images']) != {'images/' + p.name for p in entries}
                or any(p.is_symlink() or not p.is_file() or p.stat().st_size != sizes.get(p.name) for p in entries)):
            raise ValueError('Bộ ảnh trên máy chủ đã thay đổi sau khi tải lên.')
        return images

    images = root / 'input'
    images.mkdir()
    for index, relative in enumerate(config['images'], 1):
        path = (source / relative).resolve()
        if not path.is_relative_to(source.resolve()):
            raise ValueError('Image path escapes source folder')
        validate_image(path)
        name = path.name if config['mode'] == 'benchmark' else f'image_{index:05d}{path.suffix.lower()}'
        shutil.copyfile(path, images / name)
    return images


def run(source, root, prepare_only=False, on_update=None, *, managed_upload=False):
    def report_status(**changes):
        write_status(root, **changes)
        if on_update:
            allowed = {key: value for key, value in changes.items()
                       if key in {'status', 'progress', 'model_path', 'model_type', 'error'}}
            on_update(**allowed)
    config = json.loads((root / 'config.json').read_text(encoding='utf-8'))
    mode = config['mode']
    quality = config.get('quality', 'detailed')
    capture_order = config.get('capture_order', 'unordered')
    report_status(status='PROCESSING', progress=5, mode=mode,
                 warning=('Benchmark: camera calibration uses the reference OBJ; output geometry '
                          'and atlas are reconstructed from images.' if mode == 'benchmark' else
                          'Cameras are estimated from photos. Missing or occluded surfaces may remain.'))
    try:
        images = prepare_images(source, root, config, managed_upload)
        options = performance_settings(quality, capture_order)
        threads = resolve_threads(bool(options.get('auto_threads')))
        sparse = None
        if mode == 'benchmark':
            report_status(progress=10)
            report = audit_cameras(source, root / 'camera-audit')
            if not prepare_only:
                if options.get('max_images'):
                    images, _, _ = materialize_image_subset(
                        images, root / 'subsampled-input', options['max_images']
                    )
                report_status(progress=15)
                sparse = prepare_priors(
                    root,
                    report,
                    on_progress=report_status,
                    images=images,
                    threads=threads,
                    sift_max_features=options.get('sift_max_features'),
                )
        if prepare_only:
            report_status(status='CHECKED', progress=0,
                         note='Input validation/calibration only. No model generated.')
            return 0
        def update_local(_id, **changes):
            if changes.get('status') == 'REVIEW_REQUIRED':
                changes.update(status='FINALIZING', progress=95)
            report_status(**changes)
        pipeline.process(root.name, root,
                         on_update=update_local,
                         sparse_model=sparse, dense_method='patchmatch', quality=quality,
                         capture_order=capture_order, images_dir=images)
        state = json.loads((root / 'status.json').read_text(encoding='utf-8'))
        if state['status'] != 'FINALIZING':
            return 1
        # Surface existence alone is not proof of an image-textured output.
        raw = (root / 'output' / 'model.glb').read_bytes()
        json_size = struct.unpack_from('<I', raw, 12)[0]
        document = json.loads(raw[20:20 + json_size])
        if not document.get('images') or not any(
            m.get('pbrMetallicRoughness', {}).get('baseColorTexture') is not None
            for m in document.get('materials', [])
        ):
            raise ValueError('Output has no image texture. Model is not accepted as textured reconstruction.')
        provenance = dict(mode=mode, image_count=len(config['images']),
                          reconstruction_quality=quality, capture_order=capture_order,
                          reference_used_for_calibration=mode == 'benchmark',
                          reference_geometry_copied=False, synthetic_fill=False,
                          quality='Needs visual review; completeness is not guaranteed.')
        (root / 'provenance.json').write_text(json.dumps(provenance, indent=2), encoding='utf-8')
        report_status(status='REVIEW_REQUIRED', progress=100)
        return 0
    except BaseException as error:
        if isinstance(error, (KeyboardInterrupt, SystemExit)):
            raise
        logging.exception('Local scan failed')
        report_status(status='FAILED', model_path='', error=str(error)[:800])
        return 1


if __name__ == '__main__':
    logging.basicConfig(level=logging.INFO, format='%(asctime)s %(levelname)s %(message)s')
    parser = argparse.ArgumentParser()
    parser.add_argument('--source', type=Path, required=True)
    parser.add_argument('--output', type=Path, required=True)
    parser.add_argument('--prepare-only', action='store_true')
    args = parser.parse_args()
    sys.exit(run(args.source, args.output, args.prepare_only))
