"""管理员导出的只读挂牌库。查询只使用本次明确选定的文件和拍摄账号。"""
from __future__ import annotations

import json
import sqlite3
import zlib
from contextlib import closing, contextmanager
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from .field_tag_lookup import (
    FieldTagError, FieldTagInfo, normalize_field_tag_code, parse_field_tag_data,
)

_APPLICATION_ID = 0x57465447  # WFTG
_VERSION = 1
_MAX_PAYLOAD = 1024 * 1024


def discover_tag_databases(directory: Path) -> list[Path]:
    """只发现平台命名的导出文件，不把进度队列或其他 SQLite 库当成挂牌库。"""
    try:
        return sorted(p for p in directory.glob("field-tags*.sqlite3") if p.is_file())
    except OSError:
        return []


def _file_version(path):
    stat = path.stat()
    return stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns


@contextmanager
def _open_readonly(path: Path, expected_version=None):
    try:
        version = _file_version(path)
        if expected_version is not None and version != expected_version:
            raise FieldTagError("本地库文件已更换，请重新选择文件并核对拍摄人")
        # as_uri 也可正确处理 Windows 盘符、中文路径、空格及 #、? 等字符。
        uri = path.as_uri() + "?mode=ro&immutable=1"
        with closing(sqlite3.connect(uri, uri=True, timeout=0)) as db:
            db.execute("PRAGMA trusted_schema=OFF")
            db.execute("PRAGMA query_only=ON")
            db.setlimit(sqlite3.SQLITE_LIMIT_LENGTH, _MAX_PAYLOAD + 4096)
            if db.execute("PRAGMA application_id").fetchone() != (_APPLICATION_ID,):
                raise FieldTagError("该文件不是 RGB Capture 离线挂牌库，请选择管理员导出的文件")
            if db.execute("PRAGMA user_version").fetchone() != (_VERSION,):
                raise FieldTagError("不支持此挂牌库版本，请更新软件或重新导出")
            yield db, version
        if version != _file_version(path):
            raise FieldTagError("读取时本地库发生变化，请重新选择文件")
    except OSError as exc:
        raise FieldTagError("找不到或无法读取本地库，请检查文件位置与权限") from exc
    except sqlite3.Error as exc:
        raise FieldTagError("本地库损坏或无法打开，请重新复制管理员导出的文件") from exc


@dataclass(frozen=True)
class OfflineTagDatabase:
    path: Path
    exported_at: datetime
    field_count: int
    external_count: int
    photographers: tuple[tuple[int, str], ...]
    _version: tuple
    device_people: tuple[tuple[int, str, str], ...] = ()

    @classmethod
    def open(cls, path: Path) -> OfflineTagDatabase:
        path = Path(path).absolute()
        with _open_readonly(path) as (db, version):
            tables = {r[1] for r in db.execute("PRAGMA main.table_list") if r[2] == "table"}
            if not {"manifest", "tags", "photographers"} <= tables:
                raise FieldTagError("本地库缺少挂牌数据表，请重新导出")
            if db.execute("PRAGMA quick_check(1)").fetchone() != ("ok",):
                raise FieldTagError("本地库完整性检查失败，请重新复制文件")
            rows = db.execute(
                "SELECT exported_at, field_count, external_count, photographer_count "
                "FROM manifest LIMIT 2"
            ).fetchall()
            if len(rows) != 1:
                raise FieldTagError("本地库缺少唯一的导出记录，请重新导出")
            stamp, fields, external, names = rows[0]
            try:
                exported_at = datetime.fromisoformat(stamp)
                if exported_at.tzinfo is None:
                    raise ValueError
            except (ValueError, TypeError) as exc:
                raise FieldTagError("本地库的导出时间无效，请重新导出") from exc
            if (any(type(n) is not int or n < 0 for n in (fields, external, names))
                    or db.execute("SELECT count(*) FROM tags").fetchone()[0] != fields + external):
                raise FieldTagError("本地库的挂牌数量不符，请重新复制文件")
            if fields + external == 0:
                raise FieldTagError("本地库中没有可查询的挂牌，请联系管理员")
            people = tuple(db.execute(
                "SELECT id, display_name FROM photographers ORDER BY display_name, id"
            ))
            if (not people or len(people) != names or len(dict(people)) != names
                    or any(type(uid) is not int or uid <= 0 or not isinstance(name, str)
                           or not name.strip() for uid, name in people)):
                raise FieldTagError("本地库拍摄人名单为空或无效，请重新导出")
            # v2.6 files have no separate device roster. Their original numeric IDs
            # stay valid and are rechecked on upload. Students never appear in the
            # older, personal-key-only list.
            if "device_people" in tables:
                candidates = tuple(db.execute("SELECT id, name, year FROM device_people ORDER BY id"))
            else:
                candidates = tuple((uid, label, "") for uid, label in people)
            if (len({r[0] for r in candidates}) != len(candidates)
                    or any(type(uid) is not int or not 0 < uid < 2**53 or not isinstance(label, str)
                           or not 1 <= len(label) <= 160 or not label.isprintable() or not label.strip()
                           or not isinstance(year, str) or (year and not (year.isascii() and year.isdigit()
                                                                       and len(year) == 4))
                           for uid, label, year in candidates)):
                raise FieldTagError("设备拍摄名单无效，请重新导出")
        return cls(path, exported_at, fields, external, people, version, candidates)

    def check_current(self):
        """每次抓拍检查所选库是否仍是打开的版本，不重复执行查码 SQL。"""
        try:
            if _file_version(self.path) == self._version:
                return
        except OSError:
            pass
        raise FieldTagError("本地挂牌库已变化或不可用，请重新选择挂牌库并登记。")

    def find_people(self, name):
        from .device_auth import validated_candidates

        return validated_candidates([
            {"id": uid, "display_name": label, "year": year}
            for uid, label, year in self.device_people if label == name
        ], name)

    def device_lookup(self, code, person):
        uid = person["id"]
        name = person["display_name"]
        if type(uid) is not int or not any(
                key == uid and label == name for key, label, _ in self.device_people):
            raise FieldTagError("登记人不属于当前挂牌库，请重新登记")
        return self._lookup(code, uid, name)

    def lookup(self, code: str, photographer_id: int) -> FieldTagInfo:
        code = normalize_field_tag_code(code)
        name = dict(self.photographers).get(photographer_id)
        if type(photographer_id) is not int or not name:
            raise FieldTagError("请从本地库中选择自己的拍摄账号")
        return self._lookup(code, photographer_id, name)

    def _lookup(self, code, photographer_id, name):
        code = normalize_field_tag_code(code)
        with _open_readonly(self.path, self._version) as (db, _):
            rows = db.execute("SELECT payload FROM tags WHERE code=? LIMIT 2", (code,)).fetchall()
        if not rows:
            raise FieldTagError(f"本地库未找到挂牌 {code}，请核对编号或更新挂牌库")
        try:
            if len(rows) != 1:
                raise ValueError
            decoder = zlib.decompressobj()
            raw = decoder.decompress(rows[0][0], _MAX_PAYLOAD)
            if not decoder.eof or decoder.unused_data:
                raise ValueError
            data = json.loads(raw)
            if not isinstance(data, dict) or data.get("code") != code:
                raise ValueError
        except (TypeError, ValueError, RecursionError, zlib.error) as exc:
            raise FieldTagError(f"本地库中挂牌 {code} 的数据损坏或不一致，请重新导出") from exc
        data["photographer"] = {"id": photographer_id, "display_name": name}
        return parse_field_tag_data(data)
