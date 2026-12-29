"""采集元数据持久队列。旧密钥仅留在内存，设备密钥由操作系统保护。"""
from __future__ import annotations

import hashlib
import json
import platform
import sqlite3
import subprocess
import threading
import time
import urllib.error
import urllib.request
from datetime import datetime
from contextlib import contextmanager
from pathlib import Path
from uuid import uuid4

from .device_auth import DeviceError
from .network import https_opener
from .spike_workflow import validate_reps

DEVICE_PREFIX = 'key:device-v1:'
API_ROOT = 'https://wheat.cau.edu.cn/seed-inventory/api/v1/capture-progress/'
# 保留 key: 前缀，使旧客户端打开同一队列时也不会把离线记录当匿名设备上报。
OFFLINE_ACTOR_PREFIX = 'key:offline:'


def key_ref(key):
    return 'key:' + hashlib.sha256(key.encode('utf-8')).hexdigest()


def computer_model():
    try:
        if platform.system() == 'Windows':
            result = subprocess.run(
                ['powershell.exe', '-NoProfile', '-NonInteractive', '-Command',
                 'Get-CimInstance Win32_ComputerSystem | Select-Object Manufacturer,Model | ConvertTo-Json -Compress'],
                capture_output=True, text=True, timeout=5, creationflags=0x08000000, check=True)
            data = json.loads(result.stdout.lstrip('\ufeff'))
            return (str(data.get('Manufacturer', '')) + ' ' + str(data.get('Model', ''))).strip()[:160]
        if platform.system() == 'Darwin':
            return 'Apple ' + subprocess.check_output(['sysctl', '-n', 'hw.model'], text=True, timeout=3, stderr=subprocess.DEVNULL).strip()
        base = Path('/sys/devices/virtual/dmi/id')
        return ' '.join((base / name).read_text().strip() for name in ('sys_vendor', 'product_name'))[:160]
    except (OSError, ValueError, subprocess.SubprocessError):
        return platform.system() + ' 未知电脑型号'


class Outbox:
    def __init__(self, path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.lock = threading.RLock()
        with self.connect() as db:
            db.execute('CREATE TABLE IF NOT EXISTS records (id TEXT PRIMARY KEY, payload TEXT NOT NULL, actor TEXT NOT NULL, owner INTEGER, state TEXT NOT NULL DEFAULT "pending", error TEXT NOT NULL DEFAULT "")')
            db.execute('CREATE TABLE IF NOT EXISTS settings (name TEXT PRIMARY KEY, value TEXT NOT NULL)')
            # 每秒刷新队列状态时只查未发送记录，已发送的历史仍留在原表中。
            db.execute("CREATE INDEX IF NOT EXISTS records_unsent ON records(state, actor) "
                       "WHERE state != 'sent'")

    @contextmanager
    def connect(self):
        db = sqlite3.connect(self.path, timeout=5)
        try:
            with db:
                yield db
        finally:
            db.close()

    def get(self, name, default=None):
        with self.lock, self.connect() as db:
            row = db.execute('SELECT value FROM settings WHERE name=?', (name,)).fetchone()
            return json.loads(row[0]) if row else default

    def set(self, name, value):
        with self.lock, self.connect() as db:
            db.execute('INSERT OR REPLACE INTO settings VALUES (?,?)', (name, json.dumps(value, ensure_ascii=False)))

    def enqueue(self, payload, actor, owner=None):
        # Older releases only select "pending" and reset "rejected". Keep
        # device work invisible to both paths, even if 2.6 reopens this file.
        device = actor.startswith(DEVICE_PREFIX)
        if device and (owner is not None or actor != DEVICE_PREFIX + str(payload.get("device_id"))):
            raise ValueError("设备记录不能绑定个人密钥或其他设备")
        if not device and ("person_id" in payload or "person_name" in payload):
            raise ValueError("设备登记记录不能改用旧版通道")
        state = "device_pending" if device else "pending"
        if "target_reps" in payload or "record_type" in payload:
            if not device or payload.get("schema_version") != 2:
                raise ValueError("采样目标只能由已授权设备同步")
            validate_reps(payload.get("target_reps"))
            # 旧设备客户端不认识采样目标，禁止它把这类记录当成普通照片提前确认。
            state = "target_pending"
        body = json.dumps(payload, ensure_ascii=False, sort_keys=True)
        with self.lock, self.connect() as db:
            existing = db.execute('SELECT payload, actor FROM records WHERE id=?', (payload['capture_id'],)).fetchone()
            if existing and existing != (body, actor):
                raise ValueError('本地拍摄编号冲突')
            db.execute('INSERT OR IGNORE INTO records(id,payload,actor,owner,state) VALUES (?,?,?,?,?)',
                       (payload['capture_id'], body, actor, owner, state))

    def device_batch(self, device_id):
        with self.lock, self.connect() as db:
            return db.execute(
                'SELECT id,payload FROM records WHERE state IN ("device_pending","target_pending") AND actor=? AND owner IS NULL ORDER BY rowid LIMIT 50',
                (DEVICE_PREFIX + device_id,)
            ).fetchall()

    def other_device_waiting(self, device_id):
        with self.lock, self.connect() as db:
            return bool(db.execute(
                'SELECT 1 FROM records WHERE state!="sent" AND actor LIKE ? AND actor!=? LIMIT 1',
                (DEVICE_PREFIX + '%', DEVICE_PREFIX + device_id)
            ).fetchone())

    def legacy_waiting(self):
        with self.lock, self.connect() as db:
            return bool(db.execute(
                'SELECT 1 FROM records WHERE state!="sent" AND actor LIKE "key:%" AND actor NOT LIKE ? LIMIT 1',
                (DEVICE_PREFIX + '%',)
            ).fetchone())

    def pending(self, *, legacy_only=False):
        with self.lock, self.connect() as db:
            query = 'SELECT id,payload,actor,owner FROM records WHERE state IN ("pending", "device_pending", "target_pending")'
            params = ()
            if legacy_only:
                query += ' AND state="pending" AND actor NOT LIKE ?'
                params = (DEVICE_PREFIX + '%',)
            return db.execute(query + ' ORDER BY rowid', params).fetchall()

    def update(self, capture_id, state, error=''):
        with self.lock, self.connect() as db:
            db.execute('UPDATE records SET state=?,error=? WHERE id=?', (state, error, capture_id))

    def summary(self):
        with self.lock, self.connect() as db:
            count = db.execute('SELECT count(*) FROM records WHERE state!="sent"').fetchone()[0]
            # 显式匹配部分索引的条件，按入队顺序显示最早的拒绝原因。
            rejected = db.execute(
                "SELECT error FROM records WHERE state != 'sent' "
                "AND state IN ('rejected','device_rejected','target_rejected') ORDER BY rowid LIMIT 1"
            ).fetchone()
            return count, rejected[0] if rejected else ''

    def retry(self):
        with self.lock, self.connect() as db:
            db.execute('UPDATE records SET state="pending",error="" WHERE state="rejected"')
            db.execute('UPDATE records SET state="device_pending",error="" WHERE state="device_rejected"')
            db.execute('UPDATE records SET state="target_pending",error="" WHERE state="target_rejected"')

    def bind_owner(self, actor, owner):
        with self.lock, self.connect() as db:
            db.execute('UPDATE records SET owner=? WHERE actor=? AND owner IS NULL', (owner, actor))


class SyncService:
    def __init__(self, folder: Path, *, transport=None, start=True, device=None):
        self.device = device
        self.device_error = ''
        self._refresh_at = 0
        self._stale_grant = False
        self.outbox = Outbox(folder / 'progress.sqlite3')
        self.device_id = self.outbox.get('device_id') or str(uuid4())
        self.outbox.set('device_id', self.device_id)
        self.device_model = self.outbox.get('device_model') or computer_model()
        self.outbox.set('device_model', self.device_model)
        self.keys = {}
        self.users = {}
        self.invalid = set()
        self.lock = threading.RLock()
        self.error = ''
        self.failed_local = {}
        self.last_success = self.outbox.get('last_success', '')
        self.contexts = self.outbox.get('contexts', [])
        self._need_contexts = True
        self._force_retry = False
        self.offline = False
        self._network_generation = 0
        self._transport = transport or self._http
        self._stop = threading.Event()
        self._wake = threading.Event()
        self.thread = None
        if start:
            self.thread = threading.Thread(target=self._run, daemon=True, name='capture-sync')
            self.thread.start()

    def set_offline(self, offline: bool):
        """暂停网络但继续写本地队列。切换后不复用之前输入的凭证。"""
        with self.lock:
            if self.offline == offline:
                return
            self.offline = offline
            self._network_generation += 1
            self.keys.clear()
            self.users.clear()
            self.invalid.clear()
            self._force_retry = True
            if not self.failed_local:
                self.error = ''
        self._wake.set()

    def _can_sync(self, generation):
        with self.lock:
            return not self.offline and generation == self._network_generation and not self._stop.is_set()

    def register_key(self, key, user=None):
        if not key:
            return 'device:' + self.device_id
        ref = key_ref(key)
        if not key.isascii() or key != key.strip() or any(ord(c) < 33 or ord(c) == 127 for c in key):
            self.error = '密钥格式无效，请重新输入'
            return ref
        with self.lock:
            if self.offline:
                return ref
            if ref not in self.keys or user:
                self._force_retry = True
            self.keys[ref] = key
            self.invalid.discard(ref)
            if user:
                self.users[ref] = dict(user)
        self._wake.set()
        return ref

    def snapshot(self, key):
        ref = self.register_key(key)
        with self.lock:
            user = self.users.get(ref, {})
            return {'actor': ref, 'owner': user.get('id'), 'device_id': self.device_id,
                    'device_model': self.device_model}

    def offline_snapshot(self, owner):
        if type(owner) is not int or owner <= 0:
            raise ValueError('离线拍摄须选择有效的拍摄账号')
        return {'actor': OFFLINE_ACTOR_PREFIX + str(owner), 'owner': owner,
                'device_id': self.device_id, 'device_model': self.device_model}

    def device_snapshot(self, person):
        device_id = self.device.check()
        return {'actor': DEVICE_PREFIX + device_id, 'device_id': device_id, 'device_model': self.device_model,
                'person_id': person['id'], 'person_name': person['display_name']}

    def queue_rep_target(self, info, mode, total):
        """明确修改已核对行的目标。独立事件不触发快门，也不用等下一张照片。"""
        validate_reps(total)
        if not self.device or info.is_ck or mode not in ("wheat", "grain"):
            raise ValueError("需要设备授权和有效的采集行")
        if info.source_reference.get("kind") == "external" and mode != "grain":
            raise ValueError("外部材料只支持籽粒拍摄")
        context = self.device_snapshot(info.photographer)
        actor = context.pop("actor")
        payload = dict(
            **context, **info.identity_payload(),
            record_type="rep_target", target_reps=total, mode=mode,
            capture_id=str(uuid4()), captured_at=datetime.now().astimezone().isoformat(timespec="microseconds"),
            accession_no=info.accession_no, field_tag_code=info.code,
            year=info.year, location=info.location,
        )
        # 调用者在修改工作流前检查持久化结果。失败时保留原设置，避免静默丢失调整。
        self.outbox.enqueue(payload, actor)
        self._wake.set()

    def record(self, job):
        context = job.reporting
        if not context or context.get('is_ck'):
            return
        meta = job.metadata
        payload = dict(capture_id=meta.capture_id, accession_no=meta.accession_no,
                       field_tag_code=meta.field_tag_code or '', year=context['year'],
                       location=context['location'], mode=meta.mode, rep=meta.rep,
                       side=meta.side or '', captured_at=meta.captured_at,
                       filename=meta.filename, device_id=context['device_id'],
                       device_model=context['device_model'])
        if context.get('schema_version') == 2:
            payload.update({key: context[key] for key in ('schema_version', 'planting_entry_id',
                'planting_plan_id', 'global_material_id', 'membership_id', 'planting_population_id', 'section_id')})
        if context['actor'].startswith(DEVICE_PREFIX):
            payload.update(person_id=context['person_id'], person_name=context['person_name'])
            if "target_reps" in context:
                payload["target_reps"] = context["target_reps"]
        elif context['actor'].startswith(OFFLINE_ACTOR_PREFIX):
            payload['offline_photographer_id'] = context['owner']
        item = (payload, context['actor'], context.get('owner'))
        try:
            self.outbox.enqueue(*item)
            self._wake.set()
        except Exception:
            # 不能让统计错误把已经成功保存的照片变成保存失败。
            with self.lock:
                self.failed_local[meta.capture_id] = item
                self.error = '本地统计队列写入失败；照片已保存，请保留程序并检查磁盘后重试'

    def retry(self):
        self._stale_grant = True
        if not self.offline:
            self.outbox.retry()
        with self.lock:
            self.invalid.clear()
            self._force_retry = True
        self._wake.set()

    def _http(self, endpoint, key=None, records=None):
        headers = {'Accept': 'application/json'}
        if key:
            headers['Authorization'] = 'Bearer ' + key
        body = None
        if records is not None:
            headers['Content-Type'] = 'application/json'
            body = json.dumps({'records': records}, ensure_ascii=False).encode('utf-8')
        request = urllib.request.Request(API_ROOT + endpoint + '/', data=body, headers=headers)
        # 不允许重定向携带 Authorization 到其他地址。
        class NoRedirect(urllib.request.HTTPRedirectHandler):
            def redirect_request(self, *args, **kwargs):
                return None
        opener = https_opener(NoRedirect)
        try:
            with opener.open(request, timeout=5) as reply:
                return reply.status, json.loads(reply.read(256 * 1024))
        except urllib.error.HTTPError as exc:
            return exc.code, {}

    def sync_once(self):
        with self.lock:
            failures = dict(self.failed_local)
            keys = dict(self.keys)
            generation = self._network_generation
        for capture_id, item in failures.items():
            self.outbox.enqueue(*item)
            with self.lock:
                self.failed_local.pop(capture_id, None)
        if not self._can_sync(generation):
            return True
        device_ok = True
        if self.device:
            try:
                self._sync_device(generation)
                if self.outbox.other_device_waiting(self.device.device_id):
                    self.device_error = '部分记录属于其他设备，请回原拍照电脑和系统账号补传'
                else:
                    self.device_error = ''
            except DeviceError as exc:
                self.device_error = str(exc)
                device_ok = False
        return self._sync_legacy(keys, generation) and device_ok

    def wake_enrollment(self):
        # Do not requeue unrelated failed uploads on an application click.
        with self.lock:
            self._force_retry = True
        self._wake.set()

    def _sync_device(self, generation):
        device = self.device
        if not device.enrolled and device.enrollment.step():
            self._refresh_at = time.monotonic() + 300
            self._stale_grant = False
        if not device.enrolled:
            if device.device_id and self.outbox.device_batch(device.device_id):
                device.check()
            return
        rows = self.outbox.device_batch(device.device_id)
        # A local lookup remains local, even while this worker checks for a
        # renewal/revocation or drains an outbox after the network comes back.
        if time.monotonic() >= self._refresh_at or self._stale_grant:
            self._stale_grant = False
            self._refresh_at = time.monotonic() + 300
            try:
                device.refresh()
            except DeviceError:
                self._refresh_at = time.monotonic() + 30
                if not device.enrolled:
                    raise
                if not rows:
                    return
        if not rows or not self._can_sync(generation):
            return
        batch = [json.loads(raw) for _, raw in rows]
        if any(r.get('device_id') != device.device_id or r.get('capture_id') != cid
               for (cid, _), r in zip(rows, batch)):
            raise DeviceError("设备记录与本机不符，请核对原拍照电脑。")
        targets = {r['capture_id'] for r in batch if 'target_reps' in r}
        request = {'records': batch}
        if targets:
            request['target_version'] = 1
        response = device.call('batch', request)
        if not self._can_sync(generation):
            return
        if targets and (type(response.get('target_version')) is not int or response['target_version'] != 1):
            raise DeviceError('平台尚未确认 Rep 目标，记录已保留，将自动重试。')
        results = response.get('results')
        if (not isinstance(results, list) or len(results) != len(rows)
                or not all(isinstance(item, dict) and isinstance(item.get('capture_id'), str)
                           and item.get('status') in ('accepted', 'duplicate', 'rejected') for item in results)
                or {item['capture_id'] for item in results} != {cid for cid, _ in rows}):
            raise DeviceError('平台回执不完整，记录已保留，将自动重试。')
        successful = False
        for item in results:
            if item['status'] == 'rejected':
                state = 'target_rejected' if item['capture_id'] in targets else 'device_rejected'
                self.outbox.update(item['capture_id'], state, str(item.get('detail', '记录被拒绝'))[:300])
            else:
                self.outbox.update(item['capture_id'], 'sent')
                successful = True
        if successful:
            self.last_success = datetime.now().astimezone().strftime('%m-%d %H:%M:%S')
            self.outbox.set('last_success', self.last_success)

    def _sync_legacy(self, keys, generation):
        identity_unavailable = False
        # 获取本人身份后可允许同账号轮换密钥继续补传。
        for ref, key in keys.items():
            if ref not in self.users and ref not in self.invalid:
                if not self._can_sync(generation):
                    return True
                status, user = self._transport('me', key)
                with self.lock:
                    if not self._can_sync(generation):
                        return True
                    if (status == 200 and isinstance(user, dict)
                            and type(user.get('id')) is int and user['id'] > 0):
                        self.users[ref] = user
                    elif status in (401, 403):
                        self.invalid.add(ref)
                    else:
                        identity_unavailable = True
        with self.lock:
            users, invalid = dict(self.users), set(self.invalid)
        # 保存任务可能晚于身份查询入队，补齐这些记录的已验证账号归属。
        for ref, user in users.items():
            self.outbox.bind_owner(ref, user['id'])
        batch, chosen_ref = [], None
        waiting_identity = False
        waiting_owners = set()
        for capture_id, payload, actor, owner in self.outbox.pending(legacy_only=True):
            ref = None
            if actor.startswith('key:'):
                if not actor.startswith(OFFLINE_ACTOR_PREFIX) and actor in keys and actor not in invalid:
                    ref = actor
                else:
                    ref = next((k for k, u in users.items() if owner is not None and u.get('id') == owner and k in keys and k not in invalid), None)
                if ref is None:
                    waiting_identity = True
                    if owner is not None:
                        waiting_owners.add(owner)
                    continue
            selected = ref or 'anonymous'
            if chosen_ref is None:
                chosen_ref = selected
            if chosen_ref == selected:
                record = json.loads(payload)
                if 'person_id' in record or 'person_name' in record:
                    self.outbox.update(capture_id, 'rejected', '设备记录身份异常，已阻止用旧版通道上报。')
                    continue
                batch.append(record)
            if len(batch) == 50:
                break
        if batch:
            if not self._can_sync(generation):
                return True
            status, data = self._transport('batch', keys.get(chosen_ref), batch)
            if not self._can_sync(generation):
                # 回执晚于离线切换。保留原编号，下一次由平台幂等确认。
                return True
            if status in (401, 403):
                with self.lock:
                    self.invalid.add(chosen_ref)
                    self.users.pop(chosen_ref, None)
                self.error = '密钥无效或权限不足，待验证后补传'
                return False
            if status != 200 or not isinstance(data.get('results'), list):
                self.error = f'服务器暂未接收（HTTP {status}），将自动重试'
                return False
            ids = {r['capture_id'] for r in batch}
            confirmed = set()
            accepted = False
            for result in data['results']:
                capture_id = result.get('capture_id')
                if capture_id not in ids:
                    continue
                if result.get('status') in ('accepted', 'duplicate'):
                    self.outbox.update(capture_id, 'sent')
                    confirmed.add(capture_id)
                    accepted = True
                elif result.get('status') == 'rejected':
                    self.outbox.update(capture_id, 'rejected', str(result.get('detail', '记录被拒绝'))[:300])
                    confirmed.add(capture_id)
            if accepted:
                self.last_success = datetime.now().astimezone().strftime('%m-%d %H:%M:%S')
                self.outbox.set('last_success', self.last_success)
            if confirmed != ids:
                self.error = '部分上报未获确认，将自动重试'
                return False
        owners = '、'.join(f'#{owner}' for owner in sorted(waiting_owners)[:5])
        if identity_unavailable and waiting_identity:
            self.error = '暂时无法核验拍摄账号，待同步记录已保留，将自动重试'
            return False
        if invalid and not (keys.keys() - invalid):
            self.error = '密钥无效或权限不足，请输入原拍摄账号的有效密钥'
        elif waiting_identity:
            self.error = f'有记录等待原拍摄账号{owners}的密钥，请输入后补传'
        else:
            self.error = ''
        # 尚未输入密钥时不预取联网选项，启动后可直接选择本地库。
        if self._need_contexts and keys and not batch and self._can_sync(generation):
            status, data = self._transport('contexts')
            if self._can_sync(generation) and status == 200 and isinstance(data.get('contexts'), list):
                self.contexts = data['contexts']
                self.outbox.set('contexts', self.contexts)
                self._need_contexts = False
        return True

    def _run(self):
        delay = 1
        retry_at = 0
        while not self._stop.is_set():
            self._wake.wait(delay)
            self._wake.clear()
            if self._stop.is_set():
                break
            with self.lock:
                force = self._force_retry
                self._force_retry = False
            if not force and time.monotonic() < retry_at:
                delay = max(.1, retry_at - time.monotonic())
                continue
            try:
                ok = self.sync_once()
            except Exception:
                self.error = '同步暂不可用，请检查网络与本地磁盘；队列将保留并重试'
                ok = False
            delay = 2 if ok else min(30 if self.device else 300, max(5, delay * 2))
            retry_at = 0 if ok else time.monotonic() + delay

    def close(self):
        self._stop.set()
        self._wake.set()
        if self.thread:
            self.thread.join(timeout=.1)
