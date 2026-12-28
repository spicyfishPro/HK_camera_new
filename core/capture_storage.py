"""挂牌与自定义材料的目录归属。标记中不保存凭证。"""
from __future__ import annotations

import hashlib
import json
import re
import os
from contextlib import contextmanager, nullcontext
from dataclasses import dataclass
from pathlib import Path
from uuid import uuid4

from .custom_material import CustomMaterial, material_text
from .field_tag_lookup import validate_windows_filename_segment

MARKER = '.capture-context.json'
CUSTOM_FOLDER = '自定义材料'
CUSTOM_ROOT = {'version': 2, 'kind': 'custom-root'}


class StorageError(ValueError):
    pass


def _linked(path: Path) -> bool:
    return path.is_symlink() or (os.name == 'nt' and path.is_junction())


def _custom_group(info: CustomMaterial, mode: str) -> dict:
    return {'version': 2, 'kind': 'custom-group', 'population_name': info.population_name,
            'mode': mode, 'photographer_id': info.photographer_id}


def _custom_identity(info: CustomMaterial, mode: str) -> dict:
    return {'kind': 'custom', 'population_name': info.population_name, 'material_name': info.accession_no,
            'photographer_id': info.photographer_id, 'mode': mode}


def safe_segment(text: str) -> str:
    value = re.sub(r'[<>:"/\\|?*\x00-\x1f]', '_', str(text)).strip(' .') or '未命名'
    if re.fullmatch(r'(CON|PRN|AUX|NUL|COM[1-9]|LPT[1-9])(?:\..*)?', value, re.I):
        value = '_' + value
    # 按 UTF-16 控制 Windows 路径长度，保留可辨认名称及稳定摘要。
    if len(value.encode('utf-16-le')) > 100:
        prefix = value.encode('utf-16-le')[:80].decode('utf-16-le', errors='ignore')
        value = prefix + '_' + hashlib.sha256(value.encode()).hexdigest()[:8]
    return value


def read_binding(folder: Path):
    marker = folder / MARKER
    if _linked(marker):
        raise StorageError('目录归属文件不能是符号链接。')
    if not marker.exists():
        return None
    try:
        value = json.loads(marker.read_text(encoding='utf-8'))
        if not isinstance(value, dict) or value.get('version') not in (1, 2):
            raise ValueError
        return value
    except (OSError, ValueError):
        raise StorageError('目录归属记录损坏，请选择其他目录。') from None


def _can_bind(folder: Path, kind: str) -> bool:
    for path in folder.iterdir():
        if path.name in ('.DS_Store', 'Thumbs.db', 'desktop.ini'):
            continue
        # 先拍自定义材料时，不占用根目录的种植表归属。仅允许这个已核对的子目录共存。
        if (kind == 'planting-root' and path.name == CUSTOM_FOLDER and not _linked(path)
                and path.is_dir() and read_binding(path) == CUSTOM_ROOT):
            continue
        return False
    return True


def bind(folder: Path, context: dict, *, reserve=True) -> Path:
    context = {'version': 2, **context}
    if _linked(folder):
        raise StorageError('保存目录不能是符号链接，请选择实际目录。')
    if reserve:
        folder.mkdir(parents=True, exist_ok=True)
    elif not folder.exists():
        return folder
    existing = read_binding(folder)
    if existing is not None:
        if existing != context:
            raise StorageError('目录属于旧版或其他种植表、类型、拍摄人，请选择新的空根目录。')
        return folder
    if not _can_bind(folder, context['kind']):
        raise StorageError('没有归属记录的非空目录不能启用统计，请选择新的空目录。')
    if not reserve:
        return folder
    try:
        with (folder / MARKER).open('x', encoding='utf-8') as stream:
            json.dump(context, stream, ensure_ascii=False, sort_keys=True)
    except FileExistsError:
        if read_binding(folder) != context:
            raise StorageError('目录归属发生变化，请重新选择目录。') from None
    return folder


def resolve_directory(root: Path, *, info, mode: str, reserve=True) -> Path:
    if mode not in ('wheat', 'grain'):
        raise StorageError('采集类型无效。')
    photographer = info.photographer
    if isinstance(info, CustomMaterial):
        if _linked(root):
            raise StorageError('保存目录不能是符号链接，请选择实际目录。')
        binding = read_binding(root)
        if binding and (binding['version'] != 2 or binding.get('kind') != 'planting-root'):
            raise StorageError('请选择保存根目录，不要选择群体或自定义材料子目录。')
        root = bind(root / CUSTOM_FOLDER, CUSTOM_ROOT, reserve=reserve)
        group = info.population_name
        child_context = _custom_group(info, mode)
    else:
        if info.is_ck:
            raise StorageError('CK 不需要采集照片。')
        scope = {'planting_plan_id': info.planting_plan_id, 'year': info.year, 'location': info.location}
        bind(root, {**scope, 'kind': 'planting-root'}, reserve=reserve)
        population = info.planting_population
        group = population['name'] if population else '无群体'
        child_context = {'version': 2, **scope, 'kind': 'planting-group', 'mode': mode,
                         'population_id': population['id'] if population else None,
                         'photographer_id': photographer['id']}
    children = list(root.iterdir()) if root.is_dir() else []
    for child in children:
        if child.is_dir() and not _linked(child) and read_binding(child) == child_context:
            return child
    name = '_'.join((safe_segment(group),
                     '麦穗' if mode == 'wheat' else '籽粒', safe_segment(photographer['display_name'])))
    folder = root / name
    collision = next((p for p in children if material_text(p.name).casefold() == name.casefold()), None)
    if collision is not None:
        if isinstance(info, CustomMaterial) and (
                _linked(collision) or not collision.is_dir() or read_binding(collision) is None):
            raise StorageError('同名群体目录没有可核对的归属，请检查原目录或更换根目录。')
        digest = hashlib.sha256(json.dumps(child_context, sort_keys=True).encode()).hexdigest()[:10]
        folder = root / (name + '_' + digest)
    if len(str(folder).encode('utf-16-le')) // 2 > 200:
        raise StorageError('群体目录路径过长，请选择更短的保存根目录。')
    return bind(folder, {k: v for k, v in child_context.items() if k != 'version'}, reserve=reserve)


@contextmanager
def _rows_lock(folder):
    lock = folder / '.capture-rows.lock'
    if _linked(lock):
        raise StorageError('目录锁文件不能是符号链接。')
    with lock.open('a+b') as stream:
        if os.name == 'nt':
            import msvcrt
            stream.seek(0, 2)
            if not stream.tell():
                stream.write(b'0')
                stream.flush()
            stream.seek(0)
            msvcrt.locking(stream.fileno(), msvcrt.LK_LOCK, 1)
        else:
            import fcntl
            fcntl.flock(stream.fileno(), fcntl.LOCK_EX)
        try:
            yield
        finally:
            if os.name == 'nt':
                stream.seek(0)
                msvcrt.locking(stream.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                fcntl.flock(stream.fileno(), fcntl.LOCK_UN)


@dataclass(frozen=True)
class RowStorage:
    folder: Path
    prefix: str
    extension: str
    notice: str = ''

    def photo_path(self, rep: int, side: str) -> Path:
        suffix = "_" + side if side else ""
        return self.folder / f"{self.prefix}_Rep{rep}{suffix}.{self.extension}"

    def existing(self, positions) -> set[tuple[int, str]]:
        found = set()
        for key in positions:
            path = self.photo_path(*key)
            if path.is_symlink():
                raise StorageError("发现同名符号链接，请核对目录后重试")
            if path.is_file():
                found.add(key)
            elif path.exists():
                raise StorageError(f"{path.name} 不是照片文件，请核对目录")
        return found


def _read_index(path: Path):
    if _linked(path):
        raise StorageError('照片归属文件不能是符号链接。')
    try:
        index = json.loads(path.read_text(encoding='utf-8')) if path.exists() else {'version': 2, 'rows': {}}
        if (index.get('version') != 2 or not isinstance(index.get('rows'), dict)
                or any(not isinstance(row, dict) or not isinstance(row.get('prefix'), str)
                       for row in index['rows'].values())):
            raise ValueError
        return index
    except (ValueError, OSError, AttributeError) as exc:
        raise StorageError('照片归属记录损坏，不能猜测续拍。') from exc


def verify_custom_storage(root: Path, info: CustomMaterial, mode: str, storage: RowStorage):
    """快门时只读核对已选目录和材料，不在被移动或清空的目录中重新创建归属。"""
    base = root / CUSTOM_FOLDER
    if (storage.folder.parent != base or any(_linked(p) for p in (root, base, storage.folder))
            or read_binding(base) != CUSTOM_ROOT or read_binding(storage.folder) != _custom_group(info, mode)):
        raise StorageError('自定义材料保存目录已变化，请重置后重新核对。')
    row = _read_index(storage.folder / '.capture-rows.json')['rows'].get(info.accession_no)
    if (not row or row.get('identity') != _custom_identity(info, mode)
            or row.get('extension') != storage.extension or row.get('prefix') != storage.prefix
            or storage.prefix != info.accession_no):
        raise StorageError('自定义材料归属已变化，请重置后重新核对。')


def prepare_row_storage(root: Path, *, info, mode: str, extension: str, reserve=True) -> RowStorage:
    """预览只读推算路径。首张通过核验后再加锁预留，调用方须核对路径未变。"""
    extension = extension.lower()
    if extension not in ('png', 'jpg', 'tiff'):
        raise StorageError('照片格式无效。')
    folder = resolve_directory(root, info=info, mode=mode, reserve=reserve)
    path = folder / '.capture-rows.json'
    custom = isinstance(info, CustomMaterial)
    if custom:
        key = prefix = info.accession_no
        identity = _custom_identity(info, mode)
    else:
        key, prefix = str(info.planting_entry_id), info.filename_prefix
        identity = {**info.identity_payload(), 'field_tag_code': info.code}
    notice = ''
    with _rows_lock(folder) if reserve else nullcontext():
        index = _read_index(path)
        old = index['rows'].get(key)
        if old is not None:
            if not isinstance(old, dict) or old.get('extension') not in ('png', 'jpg', 'tiff'):
                raise StorageError('照片归属记录损坏，不能猜测续拍。')
            validate_windows_filename_segment(old.get('prefix'))
            if custom:
                if old.get('identity') != identity or old['prefix'] != prefix:
                    raise StorageError('自定义材料归属已变化，请核对群体和材料名称。')
                if old['extension'] != extension:
                    notice = f"续拍此材料，沿用 {old['extension'].upper()} 格式。"
                return RowStorage(folder, prefix, old['extension'], notice)
            if old.get('identity') != identity:
                raise StorageError('该田间行的材料或群体关联已变更，请核对旧照片后使用新根目录。')
            if old['prefix'] != prefix or old['extension'] != extension:
                notice = f"沿用此田间行已绑定的文件名 {old['prefix']} 和 {old['extension'].upper()} 格式；当前成员号为 {info.accession_no}，第 {info.row_no} 行。"
            return RowStorage(folder, old['prefix'], old['extension'], notice)
        normalized = material_text(prefix).casefold()
        if any(material_text(row['prefix']).casefold() == normalized
               for row in index['rows'].values()):
            raise StorageError('文件名前缀已被占用，请核对材料和字母大小写，不能覆盖或续拍。')
        if folder.is_dir() and any(material_text(p.name).casefold().startswith(normalized + '_rep')
                                   for p in folder.iterdir()):
            raise StorageError('该文件名前缀已有未绑定照片，请核对原照片或选择新根目录。')
        longest = folder / f'{prefix}_Rep20_front_raw.tiff'
        if len(longest.name.encode('utf-8')) > 255:
            raise StorageError('材料名称太长，请缩短后再拍摄。')
        if len(str(longest).encode('utf-16-le')) // 2 > 240:
            raise StorageError('照片完整路径过长，请选择更短的保存根目录。')
        if not reserve:
            return RowStorage(folder, prefix, extension, notice)
        index['rows'][key] = {'identity': identity, 'prefix': prefix, 'extension': extension}
        if not custom:
            index['rows'][key].update(row_no=info.row_no, current_material_no=info.accession_no)
        temporary = path.with_name('.capture-rows.' + uuid4().hex + '.tmp')
        try:
            with temporary.open('x', encoding='utf-8') as stream:
                json.dump(index, stream, ensure_ascii=False, sort_keys=True)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temporary, path)
        finally:
            temporary.unlink(missing_ok=True)
    return RowStorage(folder, prefix, extension, notice)
