"""两个采集页共用的挂牌查询方式、离线文件和拍摄人选择。"""
from __future__ import annotations

from pathlib import Path

from PyQt6.QtCore import Qt, QSignalBlocker, pyqtSignal
from PyQt6.QtWidgets import QComboBox, QFileDialog, QHBoxLayout, QLabel, QPushButton, QWidget

from .controls import ChoiceBox, InfoButton, label
from .style import themed
from .style import MUTED
from core.field_tag_lookup import FieldTagError
from core.offline_tags import OfflineTagDatabase, discover_tag_databases


class _Choice(ChoiceBox):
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
        layout.setContentsMargins(4, 11, 16, 11)
        layout.setSpacing(8)
        themed(self, f"QLabel:disabled {{color: {MUTED};}}")
        self.source = _Choice()
        self.source.setAccessibleName("挂牌查询方式")
        self.source.addItem("联网查询", False)
        self.source.addItem("本地库（离线）", True)
        self.source.setMinimumWidth(124)
        self.summary = QLabel()
        self.summary.setTextFormat(Qt.TextFormat.PlainText)
        themed(self.summary, f"color: {MUTED}; font-size: 12px;")
        self.database_info = InfoButton("挂牌库详情")
        self.browse = QPushButton("选择库…")
        self.browse.setProperty("role", "link")
        self.person_label = QLabel("拍摄人")
        self.photographer = _Choice()
        self.photographer.setAccessibleName("离线拍摄人")
        self.photographer.setFixedWidth(164)
        self.photographer.setSizeAdjustPolicy(QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon)
        self.source_label = label("数据源")
        layout.addWidget(self.source_label)
        layout.addWidget(self.source)
        layout.addWidget(self.database_info)
        self.registration = None
        if reporter is not None and getattr(reporter, "device", None):
            from .device_access import Registration
            self.registration = Registration(reporter, self)
            self.source.setItemText(1, "本地库")
            self.source.setMinimumWidth(104)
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

    def set_compact(self, compact):
        # 小屏优先保留身份、授权和查库入口，数据源名称已在组合框中。
        self.source_label.setVisible(not compact)
        self.layout().setSpacing(5 if compact else 10)
        if self.registration:
            self.registration.name.setFixedWidth(109 if compact else 129)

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
        self.summary.setVisible(self.offline and not database)
        if database:
            self._summary_text()
        else:
            self.database_info.set_details()
            self.browse.setToolTip("选择管理员导出的挂牌库")
            self.summary.setText("未载入挂牌库")
            self.summary.setToolTip(error)
        if self.registration:
            self.registration.source_changed(self.offline, database)
        else:
            self._change_person()
        self.updateGeometry()

    def _summary_text(self):
        database = self.database
        total = database.field_count + database.external_count
        self.summary.setText(f"{database.exported_at:%Y-%m-%d %H:%M}，共 {total:,} 个挂牌")
        self.browse.setToolTip(f"{self.summary.text()}\n{database.path}")
        self.database_info.set_details((
            ("导出时间", f"{database.exported_at:%Y-%m-%d %H:%M}"),
            ("挂牌总数", f"{total:,}"), ("田间含 CK", f"{database.field_count:,}"),
            ("外部材料", f"{database.external_count:,}"), ("库文件", database.path.name),
        ))
        self.database_info.setToolTip(self.database_info.toolTip() + f"\n完整路径    {database.path}")

    def set_locked(self, locked):
        # 已授权设备锁定可修改项，拍摄时仍可查看当前挂牌库的只读说明。
        if self.registration:
            for item in (self.source, self.browse, self.registration):
                item.setEnabled(not locked)
        else:
            self.setEnabled(not locked)
        self.setToolTip("请完成或重置当前采集后再切换挂牌库和拍摄人" if locked else "")

    def _change_person(self):
        self.photographer.setToolTip(self.photographer.currentText())
        self.changed.emit()
