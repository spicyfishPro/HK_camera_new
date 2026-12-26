"""设备申请与授权维护。联网和离线公用一处实名登记控件。"""

from __future__ import annotations

import json
import threading
from pathlib import Path

from PyQt6.QtCore import Qt, QTimer, pyqtSignal
from PyQt6.QtWidgets import (
    QComboBox,
    QDialog,
    QDialogButtonBox,
    QFileDialog,
    QHBoxLayout,
    QInputDialog,
    QLabel,
    QLineEdit,
    QMessageBox,
    QPushButton,
    QVBoxLayout,
    QWidget,
)

from core.device_auth import DeviceError, number


def _label(value=""):
    label = QLabel(value)
    label.setTextFormat(Qt.TextFormat.PlainText)
    label.setWordWrap(True)
    label.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
    return label


def _background(task, result):
    def run():
        try:
            value, error = task(), ""
        except DeviceError as exc:
            value, error = None, str(exc)
        except Exception:
            value, error = None, "请求失败，请检查网络和设备授权。"
        try:
            result.emit(value, error)
        except RuntimeError:
            pass  # The dialog has closed.

    threading.Thread(target=run, daemon=True, name="capture-authorization").start()


class DeviceDialog(QDialog):
    refreshed = pyqtSignal(object, str)

    def __init__(self, reporter, parent=None):
        super().__init__(parent)
        self.reporter = reporter
        self.device = reporter.device
        self.setWindowTitle("拍照设备授权")
        self.setMinimumWidth(480)
        layout = QVBoxLayout(self)
        layout.setSpacing(12)
        self.status = _label()
        layout.addWidget(self.status)
        layout.addWidget(
            _label(
                "首次使用时导出申请文件，交给种质平台管理员签发。"
                "联网电脑可直接领取，断网电脑请导入管理员发放的文件。"
            )
        )
        controls = QHBoxLayout()
        layout.addLayout(controls)
        self.export = QPushButton("导出申请")
        self.refresh = QPushButton("获取或更新授权")
        self.load = QPushButton("离线导入授权")
        for button, action in (
            (self.export, self.export_request),
            (self.refresh, self.update_grant),
            (self.load, self.import_grant),
        ):
            controls.addWidget(button)
            button.clicked.connect(action)
        self.notice = _label("密钥由当前 Windows 账号保管。换电脑或换 Windows 账号需重新申请。")
        self.notice.setMinimumHeight(46)
        layout.addWidget(self.notice)
        if reporter.outbox.legacy_waiting():
            old = QPushButton("补传旧版个人密钥记录…")
            old.clicked.connect(self.legacy)
            layout.addWidget(old)
        close = QDialogButtonBox(QDialogButtonBox.StandardButton.Close)
        close.rejected.connect(self.reject)
        layout.addWidget(close)
        self.refreshed.connect(self._received)
        self.describe()

    def describe(self):
        try:
            self.device.check()
            status = f"{self.device.label} · 有效期至 {self.device.expiry:%Y-%m-%d %H:%M}"
        except DeviceError as exc:
            status = str(exc)
        if self.device.device_id:
            status += f"\n设备编号  {self.device.device_id}\n公钥指纹  {self.device.fingerprint}"
        self.status.setText(status)

    def export_request(self):
        try:
            data = self.device.application()
            self.describe()
            path, _ = QFileDialog.getSaveFileName(
                self,
                "保存设备申请",
                f"{self.device.fingerprint}.rgb-request",
                "设备申请 (*.rgb-request)",
            )
            if path:
                Path(path).write_bytes(data)
                self.notice.setText("已导出申请。请让管理员核对公钥指纹，再为本机签发授权。")
        except DeviceError as exc:
            self.notice.setText(str(exc))
        except OSError:
            self.notice.setText("无法保存申请文件，请检查目录权限。")

    def update_grant(self):
        self.refresh.setEnabled(False)
        self.notice.setText("正在核对本机授权…")
        _background(self.device.refresh, self.refreshed)

    def _received(self, _, error):
        self.refresh.setEnabled(True)
        self.describe()
        self.notice.setText(error or "设备授权已更新。未完成的拍摄记录将自动补传。")
        if not error:
            self.reporter.retry()

    def import_grant(self):
        filename, _ = QFileDialog.getOpenFileName(
            self, "导入本机授权", "", "设备授权 (*.rgb-grant)"
        )
        if not filename:
            return
        try:
            with open(filename, "rb") as f:
                data = f.read(8193)
            if len(data) > 8192:
                raise ValueError
            grant = json.loads(data)
            issuer = None
            if not self.device.enrolled:
                cert, _ = QFileDialog.getOpenFileName(
                    self, "选择管理员单独提供的验签公钥", "", "验签公钥 (*.pub)"
                )
                if not cert:
                    return
                with open(cert, "r", encoding="ascii") as f:
                    issuer = f.read(130).strip()
                if len(issuer) != 64 or any(c not in "0123456789abcdef" for c in issuer):
                    raise ValueError
                answer = QMessageBox.question(
                    self,
                    "首次信任签发公钥",
                    "请通过可信渠道与管理员核对以下公钥。\n"
                    + issuer[:32]
                    + "\n"
                    + issuer[32:]
                    + "\n确认一致并信任此公钥？",
                    QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                    QMessageBox.StandardButton.No,
                )
                if answer != QMessageBox.StandardButton.Yes:
                    return
            self.device.install(grant, issuer)
            self._received(None, "")
        except DeviceError as exc:
            self.notice.setText(str(exc))
        except (OSError, ValueError, RecursionError):
            self.notice.setText("授权文件或公钥格式不正确，请管理员重新提供。")

    def legacy(self):
        key, ok = QInputDialog.getText(
            self,
            "补传旧版记录",
            "只用于 2.6 及更早记录，请输入原账号密钥",
            QLineEdit.EchoMode.Password,
        )
        if ok and key:
            self.reporter.register_key(key)
            self.reporter.retry()
            self.notice.setText("正在核对旧记录，请留意待同步数量和平台回执。")


class Registration(QWidget):
    changed = pyqtSignal()
    found = pyqtSignal(object, str)

    def __init__(self, reporter, parent):
        super().__init__(parent)
        self.reporter = reporter
        self.device = reporter.device
        self.person = None
        self._query = None
        self._generation = 0
        self._database = None
        self._local = False
        self.name = QLineEdit()
        self.name.setMaxLength(160)
        self.name.setStyleSheet("QLineEdit:disabled {color: #e4e4e4;}")
        self.name.setFixedWidth(120)
        self.name.setPlaceholderText("输入完整姓名")
        self.name.setAccessibleName("拍摄人姓名")
        self.confirm = QPushButton("登记")
        self.manage = QPushButton("设备授权")
        self.manage.setFixedWidth(116)
        self.confirm.setFixedWidth(84)
        row = QHBoxLayout(self)
        row.setContentsMargins(0, 0, 0, 0)
        row.setSpacing(5)
        row.addWidget(QLabel("拍摄人"))
        for control in (self.name, self.confirm, self.manage):
            row.addWidget(control)
        self.setStyleSheet("QPushButton, QLineEdit {min-height: 19px; padding: 2px 6px;}")
        self.name.textChanged.connect(self.clear_person)
        self.name.returnPressed.connect(self.submit)
        self.confirm.clicked.connect(self.submit)
        self.manage.clicked.connect(self.manage_device)
        self.found.connect(self._finish)
        self.timer = QTimer(self)
        self.timer.timeout.connect(self.status)
        self.timer.start(3000)
        self.status()

    def manage_device(self):
        dialog = DeviceDialog(self.reporter, self)
        dialog.exec()
        dialog.deleteLater()
        self.status()

    def status(self):
        try:
            self.device.check()
        except DeviceError as exc:
            self.manage.setText("设备授权…")
            self.manage.setToolTip(str(exc))
            self.manage.setStyleSheet("color: #ffc15c;")
        else:
            expires = self.device.expiry
            self.manage.setText(f"已授权 {expires:%m/%d} 止")
            self.manage.setToolTip(
                f"{self.device.label} · 有效期至 {expires:%Y-%m-%d %H:%M}\n点击查看设备授权"
            )
            self.manage.setStyleSheet("color: #97dcaf;")

    def source_changed(self, local, database):
        self._local, self._database = local, database
        self.clear_person()

    def clear_person(self):
        self._generation += 1
        self.person = None
        self.confirm.setText("登记")
        self.confirm.setStyleSheet("")
        self.confirm.setToolTip("完整姓名精确匹配，姓名仅用于自报拍摄人")
        self.changed.emit()

    def submit(self):
        if self._query is not None:
            return
        if self.person:
            self.name.clear()
            self.name.setFocus()
            return
        name = self.name.text().strip()
        if not name:
            self.name.setFocus()
            return
        try:
            self.device.check()
            if self._local and self._database is None:
                raise DeviceError("请先选择有效的本地挂牌库。")
        except DeviceError as exc:
            QMessageBox.warning(self, "暂时不能登记", str(exc))
            return
        self._query = (self._generation, name)
        self.confirm.setEnabled(False)
        self.confirm.setText("核对中")
        if self._local:
            try:
                self._finish(self._database.find_people(name), "")
            except DeviceError as exc:
                self._finish(None, str(exc))
        else:
            _background(lambda: self.device.find(name), self.found)

    def _choose(self, people):
        dialog = QDialog(self)
        dialog.setWindowTitle("请选择本人的拍摄编号")
        layout = QVBoxLayout(dialog)
        layout.addWidget(_label("存在同名拍摄人。请核对入学年份和拍摄编号，无法确认时请取消。"))
        options = QComboBox()
        options.addItem("请选择拍摄人", None)
        for p in people:
            year = f" · {p['year']} 年入学" if p["year"] else ""
            options.addItem(f"{p['display_name']}{year} · {number(p['id'])}", p)
        layout.addWidget(options)
        keys = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel
        )
        keys.button(QDialogButtonBox.StandardButton.Ok).setEnabled(False)
        options.currentIndexChanged.connect(
            lambda i: keys.button(QDialogButtonBox.StandardButton.Ok).setEnabled(i > 0)
        )
        keys.accepted.connect(dialog.accept)
        keys.rejected.connect(dialog.reject)
        layout.addWidget(keys)
        if dialog.exec() == QDialog.DialogCode.Accepted:
            return options.currentData()
        return None

    def _finish(self, candidates, error):
        generation, name = self._query
        self.confirm.setEnabled(True)
        self.confirm.setText("登记")
        self.confirm.setStyleSheet("")
        self._query = None
        if self._generation != generation:
            return
        if error:
            QMessageBox.warning(self, "姓名登记", error)
            return
        person = candidates[0] if len(candidates) == 1 else self._choose(candidates)
        if person is None or self._generation != generation:
            return
        self.person = {"id": person["id"], "display_name": name}
        self.confirm.setText("✓ " + number(person["id"]))
        self.confirm.setStyleSheet("color: #97dcaf;")
        self.confirm.setToolTip(f"{name} · {number(person['id'])}，点击更换拍摄人")
        self.name.clearFocus()
        self.changed.emit()
