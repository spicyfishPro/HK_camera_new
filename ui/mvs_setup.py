"""自动载入失败时，让 Windows 用户核对本机 MVS 的两个组件。"""
from __future__ import annotations

import os

from PyQt6.QtCore import QDir, Qt
from PyQt6.QtWidgets import (
    QDialog,
    QFileDialog,
    QGridLayout,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QPushButton,
    QVBoxLayout,
)

from core import mvs_loader, windows_mvs


def add_mvs_button(window, problem):
    def choose():
        dialog = MvsDialog(window)
        if dialog.exec():
            window.set_right_status("MVS 设置已保存，请关闭并重新打开软件")
        dialog.deleteLater()

    button = QPushButton("选择 MVS 目录")
    button.setObjectName("mvsSetup")
    button.setProperty("role", "link")
    button.setFocusPolicy(Qt.FocusPolicy.NoFocus)
    button.setToolTip(problem)
    button.clicked.connect(choose)
    window.statusBar().addPermanentWidget(button)


class MvsDialog(QDialog):
    def __init__(self, parent):
        super().__init__(parent)
        self.setWindowTitle("选择 MVS 目录")
        self.setMinimumWidth(720)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(22, 20, 22, 20)
        layout.setSpacing(12)
        heading = QLabel("选择本机安装的海康 MVS")
        heading.setObjectName("section")
        layout.addWidget(heading)
        layout.addWidget(QLabel("只使用海康原版组件。保存后请关闭并重新打开 RGB Capture。"))
        fields = QGridLayout()
        layout.addLayout(fields)
        saved = windows_mvs.saved_directories()
        self.paths = []
        self.locked = []
        self.browse = []
        for row, (title, key, locate) in enumerate((
                ("开发套件", "RGB_CAPTURE_MVIMPORT", mvs_loader.binding_path),
                ("64 位运行库", "RGB_CAPTURE_MVS_RUNTIME", mvs_loader.runtime_path))):
            field = QLineEdit()
            field.setReadOnly(True)
            field.setAccessibleName(title)
            self.paths.append(field)
            try:
                self._display(row, locate(os.environ, saved[row]))
            except ImportError:
                field.setPlaceholderText("未找到")
            browse = QPushButton("选择目录")
            browse.setAccessibleName("选择" + title + "目录")
            browse.clicked.connect(lambda _, i=row: self._choose(i))
            self.browse.append(browse)
            self.locked.append(key if os.environ.get(key) else "")
            if self.locked[row]:
                browse.setEnabled(False)
                field.setToolTip(f"由环境变量 {key} 指定")
            fields.addWidget(QLabel(title), row, 0)
            fields.addWidget(field, row, 1)
            fields.addWidget(browse, row, 2)
        self.hint = QLabel()
        self.hint.setObjectName("muted")
        self.hint.setWordWrap(True)
        self.hint.setTextFormat(Qt.TextFormat.PlainText)
        layout.addWidget(self.hint)
        actions = QHBoxLayout()
        self.reset = QPushButton("恢复自动查找")
        self.reset.setEnabled(any(saved))
        self.reset.clicked.connect(lambda: self._save(reset=True))
        actions.addWidget(self.reset)
        actions.addStretch()
        cancel = QPushButton("取消")
        cancel.clicked.connect(self.reject)
        actions.addWidget(cancel)
        self.save = QPushButton("保存目录")
        self.save.setProperty("role", "primary")
        self.save.clicked.connect(self._save)
        actions.addWidget(self.save)
        layout.addLayout(actions)
        self._refresh()

    def _display(self, row, path):
        text = QDir.toNativeSeparators(str(path))
        self.paths[row].setText(text)
        self.paths[row].setToolTip(text)

    def _refresh(self):
        missing = [not field.text() for field in self.paths]
        self.save.setEnabled(not any(missing) and not all(self.locked))
        if any(self.locked):
            names = "、".join(filter(bool, self.locked))
            self.hint.setText(f"环境变量 {names} 优先。要更换锁定的目录，请先更正或删除该变量并重启软件。")
        elif missing[0]:
            self.hint.setText("请选择 MVS 安装目录或 MvImport 文件夹。若只装了运行库，请补装含 Python 示例的开发套件。")
        elif missing[1]:
            self.hint.setText("请选择含 MvCameraControl.dll 的 Win64_x64 文件夹。运行库可能安装在另一块盘上。")
        else:
            self.hint.setText("已找到两组文件。若仍无法启动相机，请核对开发套件与 64 位运行库的版本和驱动。")

    def _choose(self, row):
        title = ("选择 MVS 安装目录或 MvImport 文件夹", "选择 64 位运行库 Win64_x64 文件夹")[row]
        folder = QFileDialog.getExistingDirectory(self, title, self.paths[row].text())
        if not folder:
            return
        selected = mvs_loader.selected_directories(folder)
        if not selected[row]:
            self.hint.setText(("所选目录没有完整的 MvImport，请选择含 Python 示例的 MVS 开发套件。",
                               "请选择含 MvCameraControl.dll 的 64 位运行库目录 Win64_x64。")[row])
            return
        self._display(row, selected[row])
        if row == 0 and selected[1] and not self.locked[1]:
            self._display(1, selected[1])
        self._refresh()

    def _save(self, *, reset=False):
        try:
            if reset:
                windows_mvs.clear_directories()
            else:
                # 对话框打开期间目录可能变化，写入偏好前再次逐项核对。
                bindings, runtime = (field.text() for field in self.paths)
                sdk = mvs_loader.binding_path({"RGB_CAPTURE_MVIMPORT": bindings})
                dll = mvs_loader.runtime_path({"RGB_CAPTURE_MVS_RUNTIME": runtime})
                windows_mvs.save_directories(sdk, dll)
        except ImportError:
            self.hint.setText("目录内容已变化，请重新选择完整的 MVS 开发套件和运行库。")
            return
        except OSError:
            self.hint.setText("无法保存当前 Windows 账号的设置，请检查权限后重试。")
            return
        self.accept()
