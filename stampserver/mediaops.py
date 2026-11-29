import math
import os
import shutil
import subprocess
import tempfile

import cv2
from PIL import Image

from fileops import IdentityConflictError, build_stamped, identity_index, identity_key, parse_stamped, unique_suffixed_name
from imageops import fill_white_rect, image_format, is_image, open_upright, pad_image, save_image


def _whole(operation, key):
    """operation[key] as a whole number (pixels or degrees).

    int() would quietly truncate 10.7 to 10 or accept "10" and True, so a bad
    client could get a different size than it asked for instead of an error.
    """
    value = operation.get(key)
    if isinstance(value, float) and value.is_integer():
        value = int(value)
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError(f'Edit {key} must be a whole number')
    return value


def _rectangle(operation, width, height):
    x, y, rect_width, rect_height = (_whole(operation, key) for key in ('x', 'y', 'width', 'height'))
    if x < 0 or y < 0 or rect_width <= 0 or rect_height <= 0 or x + rect_width > width or y + rect_height > height:
        raise ValueError('Edit rectangle is outside the media bounds')
    return x, y, rect_width, rect_height


def _render_image(source, output, filename, operations):
    image = open_upright(source)
    for operation in operations:
        kind = operation['type']
        if kind == 'rotate':
            degrees = _whole(operation, 'degrees')
            if degrees not in (90, 180, 270):
                raise ValueError('Unsupported image rotation')
            image = image.rotate(-degrees, expand=True)
        elif kind in ('crop', 'whiteout'):
            x, y, width, height = _rectangle(operation, *image.size)
            if kind == 'crop':
                image = image.crop((x, y, x + width, y + height))
            else:
                image = fill_white_rect(image, x, y, width, height)
        elif kind == 'pad':
            sides = [_whole(operation, side) for side in ('top', 'bottom', 'left', 'right')]
            if min(sides) < 0 or not any(sides):
                raise ValueError('Padding must be non-negative and nonempty')
            image = pad_image(image, *sides)
        else:
            raise ValueError(f'Unsupported image edit: {kind}')
    save_image(image, output, image_format(filename))
    with Image.open(output) as saved:
        _check_size(saved.size, image.size)


def _check_size(actual, expected):
    if tuple(actual) != tuple(expected):
        raise RuntimeError(f'Edited media is {actual[0]}x{actual[1]}, expected {expected[0]}x{expected[1]}')


def _video_size(path):
    """Displayed (rotation-applied) frame size, matching the browser's videoWidth/videoHeight."""
    capture = cv2.VideoCapture(path)
    try:
        return int(capture.get(cv2.CAP_PROP_FRAME_WIDTH)), int(capture.get(cv2.CAP_PROP_FRAME_HEIGHT))
    finally:
        capture.release()


def _segments(points, duration):
    if not isinstance(points, list) or not points:
        raise ValueError('No edit points provided')
    sorted_points = sorted(points, key=lambda point: float(point['time']))
    for point in sorted_points:
        time = float(point['time'])
        if point['type'] not in ('start', 'end') or not math.isfinite(time) or time < 0 or time > duration:
            raise ValueError('Invalid edit point')
    if sorted_points[0]['type'] == 'end':
        sorted_points.insert(0, {'type': 'start', 'time': 0})
    if sorted_points[-1]['type'] == 'start':
        sorted_points.append({'type': 'end', 'time': duration})
    if len(sorted_points) % 2:
        raise ValueError('Edit points must alternate between start and end')
    segments = []
    for start, end in zip(sorted_points[::2], sorted_points[1::2]):
        start_time, end_time = float(start['time']), float(end['time'])
        if start['type'] != 'start' or end['type'] != 'end' or end_time <= start_time:
            raise ValueError('Edit points must alternate between start and end')
        segments.append((start_time, end_time))
    return segments


def _run_ffmpeg(command):
    result = subprocess.run(command, capture_output=True, text=True)
    if result.returncode:
        raise RuntimeError(f'ffmpeg error: {result.stderr[-500:]}')


def _copy_segments(source, output, segments):
    """Cut and join segments without re-encoding.

    Stream copy can only start a segment on a keyframe, so each segment begins
    at the keyframe at or before its requested start (its end is kept).
    """
    extension = os.path.splitext(output)[1]
    with tempfile.TemporaryDirectory(dir=os.path.dirname(output) or '.') as work:
        listing = os.path.join(work, 'segments.txt')
        with open(listing, 'w') as entries:
            for index, (start, end) in enumerate(segments):
                piece = os.path.join(work, f'{index}{extension}')
                _run_ffmpeg([
                    'ffmpeg', '-hide_banner', '-loglevel', 'error', '-ss', f'{start:.6f}', '-to', f'{end:.6f}',
                    '-i', source, '-map', '0:v:0', '-map', '0:a:0?', '-c', 'copy',
                    '-avoid_negative_ts', 'make_zero', piece, '-y',
                ])
                entries.write(f"file '{piece}'\n")
        command = ['ffmpeg', '-hide_banner', '-loglevel', 'error', '-f', 'concat', '-safe', '0', '-i', listing, '-c', 'copy']
        if output.lower().endswith(('.mp4', '.mov')):
            command += ['-movflags', '+faststart']
        _run_ffmpeg(command + [output, '-y'])


def _render_video(source, output, operations):
    capture = cv2.VideoCapture(source)
    if not capture.isOpened():
        raise ValueError('Could not open video file')
    width = int(capture.get(cv2.CAP_PROP_FRAME_WIDTH))
    height = int(capture.get(cv2.CAP_PROP_FRAME_HEIGHT))
    fps = capture.get(cv2.CAP_PROP_FPS)
    frames = capture.get(cv2.CAP_PROP_FRAME_COUNT)
    capture.release()
    duration = frames / fps if fps > 0 else 0
    filters = []
    points = None
    for operation in operations:
        kind = operation['type']
        if kind == 'crop':
            x, y, crop_width, crop_height = _rectangle(operation, width, height)
            # Re-encoded output is 4:2:0, which has no odd sizes or offsets:
            # ffmpeg would silently round 301x201 down to 300x200.
            if (x | y | crop_width | crop_height) & 1:
                raise ValueError('Video crop position and size must be even numbers of pixels')
            filters.append(f'crop={crop_width}:{crop_height}:{x}:{y}')
            width, height = crop_width, crop_height
        elif kind == 'rotate':
            degrees = _whole(operation, 'degrees')
            rotation = {90: 'transpose=1', 180: 'vflip,hflip', 270: 'transpose=2'}
            if degrees not in rotation:
                raise ValueError('Unsupported video rotation')
            filters.append(rotation[degrees])
            if degrees in (90, 270):
                width, height = height, width
        elif kind == 'trim':
            if points is not None:
                raise ValueError('Only one set of edit points is supported')
            points = operation['points']
            reencode = operation.get('reencode', True)
        else:
            raise ValueError(f'Unsupported video edit: {kind}')
    if points is not None and not reencode:
        if filters:
            raise ValueError('Crop and rotate require re-encoding')
        _copy_segments(source, output, _segments(points, duration))
        return
    command = ['ffmpeg', '-hide_banner', '-loglevel', 'error']
    if points is None:
        command += ['-i', source, '-vf', ','.join(filters), '-c:a', 'copy']
    else:
        segments = _segments(points, duration)
        probe = subprocess.run(
            ['ffprobe', '-v', 'quiet', '-select_streams', 'a', '-show_entries', 'stream=codec_type',
             '-of', 'default=noprint_wrappers=1', source], capture_output=True, text=True
        )
        has_audio = 'codec_type=audio' in probe.stdout
        # Open the source once per segment with input seeking, so ffmpeg decodes
        # only from the keyframe before each start through that segment's end.
        # Trim filters on a single input instead decode (and crop/rotate) the
        # whole video once per segment and discard the frames outside it. Input
        # seeking stays frame-accurate because the output is re-encoded.
        parts = []
        for index, (start, end) in enumerate(segments):
            command += ['-ss', f'{start:.6f}', '-t', f'{end - start:.6f}', '-i', source]
            video_filters = filters + ['setpts=PTS-STARTPTS']
            parts.append(f"[{index}:v]{','.join(video_filters)}[v{index}]")
            if has_audio:
                parts.append(f'[{index}:a]asetpts=PTS-STARTPTS[a{index}]')
        streams = ''.join(f'[v{index}]' + (f'[a{index}]' if has_audio else '') for index in range(len(segments)))
        parts.append(f'{streams}concat=n={len(segments)}:v=1:a={int(has_audio)}[vout]' + ('[aout]' if has_audio else ''))
        command += ['-filter_complex', ';'.join(parts), '-map', '[vout]']
        if has_audio:
            command += ['-map', '[aout]']
    if output.lower().endswith(('.mp4', '.mov')):
        command += ['-movflags', '+faststart']
    _run_ffmpeg(command + [output, '-y'])
    _check_size(_video_size(output), (width, height))


def resolve_target(directory, filename, new_path, operations, copy):
    """Name `filename` takes in `directory` once restamped to `new_path` (and
    edited, if `operations`). A copy always gets a free name; a move raises
    FileExistsError or IdentityConflictError when its name is taken.

    `filename` may already be set aside by a queued edit; its name then counts
    as free only if nothing has taken it since.
    """
    _, base = parse_stamped(filename)
    target_name = build_stamped(new_path, base)
    identities = identity_index(os.listdir(directory))
    if copy:
        if operations or target_name == filename or os.path.lexists(os.path.join(directory, target_name)) or identity_key(target_name) in identities:
            target_name = unique_suffixed_name(directory, target_name, '_edited' if operations else '_copy')
    elif target_name != filename or not os.path.lexists(os.path.join(directory, filename)):
        if os.path.lexists(os.path.join(directory, target_name)):
            raise FileExistsError(target_name)
        holders = identities.get(identity_key(target_name), set()) - {filename}
        if holders:
            raise IdentityConflictError(target_name, sorted(holders)[0])
    return target_name


def render_edit(source, output, filename, operations):
    """Write `source` with `operations` applied to `output`. `filename` names
    the media type and image format, since `source` may be a stashed copy."""
    if not isinstance(operations, list):
        raise ValueError('Invalid edit list')
    if is_image(filename):
        _render_image(source, output, filename, operations)
    elif filename.lower().endswith(('.mp4', '.mov')):
        _render_video(source, output, operations)
    else:
        raise ValueError('This file cannot be edited')


def edit_and_stamp(directory, filename, new_path, operations, copy):
    source = os.path.join(directory, filename)
    if not os.path.isfile(source):
        raise FileNotFoundError(filename)
    target_name = resolve_target(directory, filename, new_path, operations, copy)
    target = os.path.join(directory, target_name)
    if not operations:
        if target_name != filename:
            if copy:
                shutil.copy2(source, target)
            else:
                os.rename(source, target)
        return target_name
    fd, temporary = tempfile.mkstemp(dir=directory, suffix=os.path.splitext(filename)[1])
    os.close(fd)
    try:
        render_edit(source, temporary, filename, operations)
        os.replace(temporary, target)
        if not copy and target_name != filename:
            os.remove(source)
    finally:
        if os.path.exists(temporary):
            os.remove(temporary)
    return target_name
