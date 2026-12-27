"""设备申请与授权维护。联网和离线公用一处实名登记控件。"""

from __future__ import annotations

import json
import threading
from pathlib import Path

from PyQt6.QtCore import Qt, QTimer, pyqtSignal
from PyQt6.QtWidgets import (
    QDialog,
    QDialogButtonBox,
    QFileDialog,
    QGroupBox,
    QHBoxLayout,
    QInputDialog,
    QLabel,
    QLineEdit,
    QMessageBox,
    QPushButton,
    QVBoxLayout,
    QWidget,
)

from .style import themed
from .style import ACCENT, ACTIVE_BG, MUTED, PRIMARY
from .controls import ChoiceBox, InfoButton, label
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
        self.setMinimumWidth(564)
        self._rendered = None
        self._refreshing = False
        layout = QVBoxLayout(self)
        layout.setContentsMargins(24, 20, 24, 16)
        layout.setSpacing(12)
        self.status = _label()
        self.status.setStyleSheet("font-size: 16px; font-weight: 600;")
        heading = QHBoxLayout()
        self.device_info = InfoButton("设备信息", selectable=True)
        heading.addWidget(self.status, 1)
        heading.addWidget(self.device_info)
        layout.addLayout(heading)
        self.online = QGroupBox("新电脑联网申请")
        online = QVBoxLayout(self.online)
        self.message = _label()
        online.addWidget(self.message)
        self.code = _label()
        self.code.setAlignment(Qt.AlignmentFlag.AlignCenter)
        themed(self.code,
            f"font-size: 32px; font-weight: 700; color: {ACCENT}; padding: 9px; "
            f"background: {ACTIVE_BG}; border-radius: 8px;"
        )
        self.code.setAccessibleName("本机核对码")
        online.addWidget(self.code)
        line = QHBoxLayout()
        self.station = QLineEdit()
        self.station.setPlaceholderText("设备名称（选填，如麦穗台 03）")
        self.station.setAccessibleName("设备名称")
        self.station.setMaxLength(24)
        self.apply_button = QPushButton("联网申请")
        self.apply_button.setProperty("role", "primary")
        self.cancel_button = QPushButton("撤回申请")
        self.apply_button.clicked.connect(self.apply_online)
        self.cancel_button.clicked.connect(self.withdraw)
        for button in (self.apply_button, self.cancel_button):
            button.setAutoDefault(False)
        for control in (self.station, self.apply_button, self.cancel_button):
            line.addWidget(control)
        online.addLayout(line)
        self.hint = _label()
        online.addWidget(self.hint)
        layout.addWidget(self.online)
        layout.addWidget(label("离线申请与授权维护", "section"))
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
            button.setAutoDefault(False)
            button.clicked.connect(action)
        self.notice = _label(
            "密钥由当前 Windows 账号保管。换电脑或换 Windows 账号需重新申请。"
        )
        self.notice.setObjectName("muted")
        self.notice.setMinimumHeight(40)
        layout.addWidget(self.notice)
        if reporter.outbox.legacy_waiting():
            old = QPushButton("补传旧版个人密钥记录…")
            old.clicked.connect(self.legacy)
            layout.addWidget(old)
        close = QDialogButtonBox(QDialogButtonBox.StandardButton.Close)
        close.button(QDialogButtonBox.StandardButton.Close).setText("关闭")
        close.rejected.connect(self.reject)
        layout.addWidget(close)
        self.refreshed.connect(self._received)
        self._timer = QTimer(self)
        self._timer.timeout.connect(self._render)
        self._timer.start(700)
        self._render()

    def apply_online(self):
        try:
            self.device.enrollment.start(self.station.text())
            self.notice.setText(
                "关闭此窗口后仍会自动领取。重启软件时请使用同一 Windows 账号。"
            )
            self.reporter.wake_enrollment()
            self._render()
        except DeviceError as exc:
            self.notice.setText(str(exc))

    def withdraw(self):
        try:
            self.device.enrollment.withdraw()
            self.reporter.wake_enrollment()
            self._render()
        except DeviceError as exc:
            self.notice.setText(str(exc))

    def _render(self):
        view = self.device.enrollment.view()
        key = view, self.device.enrolled, self._refreshing
        if key == self._rendered:
            return
        if self._rendered and self._rendered[0].active and self.device.enrolled:
            self.notice.setText(
                "已自动领取授权。关闭窗口后，输入拍摄人完整姓名并点「登记」。"
            )
        self._rendered = key
        self.describe()
        self.online.setVisible(not self.device.enrolled)
        self.message.setText(
            view.message or "提交后，请把核对码告诉管理员。"
        )
        self.code.setVisible(bool(view.code))
        self.code.setText(f"{view.code[:4]}  {view.code[4:]}" if view.code else "")
        self.apply_button.setVisible(not view.active)
        self.apply_button.setEnabled(not self._refreshing)
        self.cancel_button.setVisible(view.state in ("sending", "pending"))
        self.station.setEnabled(not view.active and not self._refreshing)
        if view.active or (view.station and not self.station.text()):
            self.station.setText(view.station)
        self.refresh.setEnabled(not self._refreshing and not view.active)
        if view.code:
            self.hint.setText(
                f"申请有效至 {view.deadline}。请保持软件运行。"
            )
        elif view.active:
            self.hint.setText("如果审批已完成，撤回不会吊销已签发的授权。")
        else:
            self.hint.setText(
                "仅提交设备编号、公钥和选填名称。请勿填写姓名、学号或密码。"
            )

    def describe(self):
        try:
            self.device.check()
            status = (
                f"{self.device.label}（有效期至 {self.device.expiry:%Y-%m-%d %H:%M}）"
            )
        except DeviceError as exc:
            status = (
                "等待设备授权" if self.device.enrollment.view().active else str(exc)
            )
            if not self.device.device_id and not self.device.credential_error:
                status = "本机尚未授权"
        self.device_info.set_details((
            ("设备编号", self.device.device_id), ("公钥指纹", self.device.fingerprint),
        ) if self.device.device_id else ())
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
                self.notice.setText(
                    "已导出申请。请让管理员核对公钥指纹，再为本机签发授权。"
                )
        except DeviceError as exc:
            self.notice.setText(str(exc))
        except OSError:
            self.notice.setText("无法保存申请文件，请检查目录权限。")

    def update_grant(self):
        self._refreshing = True
        self._render()
        self.notice.setText("正在核对本机授权…")
        _background(self.device.refresh, self.refreshed)

    def _received(self, _, error):
        self._refreshing = False
        self._render()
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
                if len(issuer) != 64 or any(
                    c not in "0123456789abcdef" for c in issuer
                ):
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
        self.name.setFixedWidth(120)
        self.name.setPlaceholderText("输入完整姓名")
        self.name.setAccessibleName("拍摄人姓名")
        self.confirm = QPushButton("登记")
        self.manage = QPushButton("设备授权")
        self.manage.setMinimumWidth(78)
        self.confirm.setMinimumWidth(78)
        row = QHBoxLayout(self)
        row.setContentsMargins(0, 0, 0, 0)
        row.setSpacing(5)
        row.addWidget(label("拍摄人"))
        for control in (self.name, self.confirm, self.manage):
            row.addWidget(control)
        self.setStyleSheet("QPushButton {padding: 4px 6px;} QLineEdit {padding: 4px 8px;}")
        self.manage.setAccessibleName("设备授权")
        self.manage.setProperty("role", "quiet")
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
            view = self.device.enrollment.view()
            self.manage.setText(
                "待审批…"
                if view.state == "pending"
                else "申请处理中…"
                if view.active
                else "设备授权…"
            )
            self.manage.setToolTip(view.message or str(exc))
            themed(self.manage, f"color: white; background: {PRIMARY}; font-weight: 600;")
        else:
            expires = self.device.expiry
            self.manage.setText("已授权")
            self.manage.setToolTip(
                f"{self.device.label}\n有效期至 {expires:%Y-%m-%d %H:%M}\n点击查看设备授权"
            )
            themed(self.manage, f"color: {MUTED}; font-size: 13px;")

    def source_changed(self, local, database):
        self._local, self._database = local, database
        self.clear_person()

    def clear_person(self):
        self._generation += 1
        self.person = None
        self.confirm.setText("登记")
        self.confirm.setAccessibleName("登记")
        themed(self.confirm, "")
        self.confirm.setMinimumWidth(78)
        self.name.setToolTip("")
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
        layout.addWidget(
            _label("存在同名拍摄人。请核对入学年份和拍摄编号，无法确认时请取消。")
        )
        options = ChoiceBox()
        options.addItem("请选择拍摄人", None)
        for p in people:
            year = f"（{p['year']} 年入学）" if p["year"] else ""
            options.addItem(f"{p['display_name']}{year}  {number(p['id'])}", p)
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
        self.confirm.setAccessibleName("登记")
        themed(self.confirm, "")
        self.confirm.setMinimumWidth(78)
        self._query = None
        if self._generation != generation:
            return
        if error:
            QMessageBox.warning(self, "姓名登记", error)
            return
        person = candidates[0] if len(candidates) == 1 else self._choose(candidates)
        if person is None or self._generation != generation:
            return
        self.display_person({"id": person["id"], "display_name": name})
        self.changed.emit()

    def display_person(self, person):
        """展示当前会话已登记的身份，不重新查询，也不重复发送变更通知。"""
        self.person = person
        name = person["display_name"]
        identifier = number(person["id"])
        # 长编号保留完整内容。姓名框与提示中仍能核对是谁。
        self.confirm.setText(identifier + "  更换" if len(identifier) <= 5 else identifier)
        self.confirm.setAccessibleName(f"{identifier}，更换拍摄人")
        themed(self.confirm, f"color: {ACCENT}; font-size: 13px;")
        self.confirm.setMinimumWidth(max(78, self.confirm.sizeHint().width()))
        self.confirm.setToolTip(f"{name}（{number(person['id'])}）\n点击更换拍摄人")
        self.name.setToolTip(name)
        self.name.setCursorPosition(0)
        self.name.clearFocus()
