"""两个采集页共用的挂牌查询方式、离线文件和拍摄人选择。"""
from __future__ import annotations

from pathlib import Path

from PyQt6.QtCore import Qt, QSignalBlocker, pyqtSignal
from PyQt6.QtWidgets import QComboBox, QFileDialog, QHBoxLayout, QLabel, QPushButton, QWidget

from core.field_tag_lookup import FieldTagError
from core.offline_tags import OfflineTagDatabase, discover_tag_databases


class _Choice(QComboBox):
    def wheelEvent(self, event):  # noqa: N802
        # 滚轮经过窗口顶部不能意外切换账号或恢复联网。
        event.ignore()


class TagSourceBar(QWidget):
    changed = pyqtSignal()

    def __init__(self, directory: Path, parent=None, *, reporter=None):
        super().__init__(parent)
        self.directory = directory
        self.database: OfflineTagDatabase | None = None
        self.error = ""
        layout = QHBoxLayout(self)
        layout.setContentsMargins(4, 0, 10, 0)
        layout.setSpacing(8)
        self.setStyleSheet("QComboBox:disabled { color: #dedede; } QLabel:disabled { color: #c8c8c8; }")
        self.source = _Choice()
        self.source.setAccessibleName("挂牌查询方式")
        self.source.addItem("联网查询", False)
        self.source.addItem("本地库（离线）", True)
        self.source.setMinimumWidth(124)
        self.summary = QLabel()
        self.summary.setTextFormat(Qt.TextFormat.PlainText)
        self.summary.setStyleSheet("color: #f6b969;")
        self.browse = QPushButton("选择库…")
        self.browse.setStyleSheet("QPushButton { min-height: 18px; padding: 2px 8px; }")
        self.person_label = QLabel("拍摄人")
        self.photographer = _Choice()
        self.photographer.setAccessibleName("离线拍摄人")
        self.photographer.setFixedWidth(164)
        self.photographer.setSizeAdjustPolicy(QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon)
        layout.addWidget(QLabel("数据源"))
        layout.addWidget(self.source)
        self.registration = None
        if reporter is not None and getattr(reporter, "device", None):
            from .device_access import Registration
            self.registration = Registration(reporter, self)
            self.source.setItemText(1, "本地库")
            self.source.setMinimumWidth(96)
            self.source.setToolTip("本地库仅在电脑上查询挂牌，联网后后台自动补传记录")
            self.local_controls = (self.summary, self.browse)
        else:
            self.local_controls = (self.summary, self.browse, self.person_label, self.photographer)
        for control in self.local_controls:
            control.hide()
            layout.addWidget(control)
        if self.registration:
            layout.addWidget(self.registration)
            self.registration.changed.connect(self.changed)
        self.source.currentIndexChanged.connect(self._change_mode)
        self.photographer.currentIndexChanged.connect(self._change_person)
        self.browse.clicked.connect(self._browse)

    @property
    def offline(self):
        return self.source.currentData()

    def _change_mode(self):
        for control in self.local_controls:
            control.setVisible(self.offline)
        if not self.offline:
            self._set_database(None)
            return
        files = discover_tag_databases(self.directory)
        if len(files) == 1:
            self.load_file(files[0])
        elif files:
            self._set_database(None, "发现多个挂牌库，请点击右上角「选择库」指定要用的文件。")
        else:
            self._set_database(None, "软件目录未发现挂牌库，请点击右上角「选择库」打开管理员导出的文件。")

    def _browse(self):
        start = self.database.path.parent if self.database else self.directory
        filename, _ = QFileDialog.getOpenFileName(
            self, "选择管理员导出的离线挂牌库", str(start),
            "离线挂牌库 (*.sqlite3 *.sqlite *.db);;所有文件 (*)",
        )
        if filename:
            self.load_file(Path(filename))

    def load_file(self, path: Path):
        try:
            database = OfflineTagDatabase.open(path)
        except FieldTagError as exc:
            # 明确取消旧库和旧拍摄人，避免换库失败后仍按原库采集。
            self._set_database(None, str(exc))
        else:
            self._set_database(database)

    def _set_database(self, database, error=""):
        self.database = database
        self.error = error
        with QSignalBlocker(self.photographer):
            self.photographer.clear()
            self.photographer.addItem("请选择拍摄人", None)
            if database and not self.registration:
                for uid, name in database.photographers:
                    self.photographer.addItem(f"#{uid}  {name}", uid)
        self.photographer.setEnabled(database is not None)
        if database:
            total = database.field_count + database.external_count
            self.summary.setText(f"{database.exported_at:%m/%d %H:%M} · {total:,}" if self.registration else
                                 f"{database.exported_at:%Y-%m-%d %H:%M} · {total:,} 个挂牌")
            self.summary.setToolTip(
                f"{database.path}\n导出时间 {database.exported_at.isoformat()}\n"
                f"田间 {database.field_count:,}（含 CK） · 外部 {database.external_count:,}"
            )
        else:
            self.summary.setText("未载入挂牌库")
            self.summary.setToolTip(error)
        if self.registration:
            self.registration.source_changed(self.offline, database)
        else:
            self._change_person()
        self.updateGeometry()

    def _change_person(self):
        self.photographer.setToolTip(self.photographer.currentText())
        self.changed.emit()
