"""Private macOS front end for issuing device-bound Weverse licenses."""

from pathlib import Path
import sys

from PySide6 import QtCore, QtWidgets

from keygen import DEFAULT_KEY, issue, load_signing_key


def default_key_path():
    if getattr(sys, "frozen", False):
        bundle = Path(sys.executable).resolve().parents[2]
        beside_bundle = bundle.parent / "ed25519.key"
        if beside_bundle.is_file():
            return beside_bundle
    return DEFAULT_KEY


class SellerWindow(QtWidgets.QWidget):
    def __init__(self, key_path=None):
        super().__init__()
        self.setWindowTitle("Weverse 离线发码")
        self.setMinimumWidth(560)
        self.settings = QtCore.QSettings("WeverseGrabber", "SellerKeygen")
        self.key_path = Path(key_path or self.settings.value("keyPath", str(default_key_path())))
        self.signing_key = None

        layout = QtWidgets.QVBoxLayout(self)
        layout.setContentsMargins(24, 24, 24, 24)
        layout.setSpacing(12)

        self.key_status = QtWidgets.QLabel()
        self.key_status.setWordWrap(True)
        choose = QtWidgets.QPushButton("选择私钥文件…")
        choose.clicked.connect(self.choose_key)
        key_row = QtWidgets.QHBoxLayout()
        key_row.addWidget(self.key_status, 1)
        key_row.addWidget(choose)
        layout.addLayout(key_row)

        self.machine = QtWidgets.QLineEdit()
        self.machine.setPlaceholderText("粘贴买家复制的 64 位机器码")
        self.machine.textChanged.connect(self.clear_code)
        self.machine.returnPressed.connect(self.generate_code)
        layout.addWidget(QtWidgets.QLabel("买家机器码"))
        layout.addWidget(self.machine)

        self.kind = QtWidgets.QComboBox()
        self.kind.addItem("一次性授权", "single")
        self.kind.addItem("永久授权", "perm")
        self.kind.currentIndexChanged.connect(self.clear_code)
        layout.addWidget(QtWidgets.QLabel("授权类型"))
        layout.addWidget(self.kind)

        self.generate = QtWidgets.QPushButton("生成激活码")
        self.generate.clicked.connect(self.generate_code)
        layout.addWidget(self.generate)

        self.output = QtWidgets.QPlainTextEdit()
        self.output.setReadOnly(True)
        self.output.setPlaceholderText("生成的激活码会显示在这里")
        self.output.setFixedHeight(84)
        layout.addWidget(self.output)

        self.copy = QtWidgets.QPushButton("复制激活码")
        self.copy.clicked.connect(self.copy_code)
        self.copy.setEnabled(False)
        self.message = QtWidgets.QLabel()
        self.message.setWordWrap(True)
        actions = QtWidgets.QHBoxLayout()
        actions.addWidget(self.message, 1)
        actions.addWidget(self.copy)
        layout.addLayout(actions)
        self.load_key()

    def clear_code(self):
        self.output.clear()
        self.copy.setEnabled(False)
        self.message.clear()

    def load_key(self):
        try:
            self.signing_key = load_signing_key(self.key_path)
        except (OSError, ValueError) as exc:
            self.signing_key = None
            self.key_status.setText(f"私钥未就绪。{exc}")
        else:
            self.key_status.setText("签发私钥已就绪")
        self.generate.setEnabled(self.signing_key is not None)

    def choose_key(self):
        initial_dir = str(self.key_path.parent if self.key_path.parent.is_dir() else Path.home())
        chosen, _ = QtWidgets.QFileDialog.getOpenFileName(
            self, "选择现有签发私钥", initial_dir, "签发私钥 (*.key);;所有文件 (*)",
        )
        if chosen:
            self.key_path = Path(chosen)
            self.clear_code()
            self.load_key()
            if self.signing_key is not None:
                self.settings.setValue("keyPath", str(self.key_path))

    def generate_code(self):
        if self.signing_key is None:
            return
        self.clear_code()
        try:
            code = issue(self.signing_key, self.machine.text(), self.kind.currentData())
        except ValueError as exc:
            self.message.setText(str(exc))
            return
        self.output.setPlainText(code)
        self.copy.setEnabled(True)
        self.message.setText("已生成，可复制发给买家")

    def copy_code(self):
        code = self.output.toPlainText()
        if code:
            QtWidgets.QApplication.clipboard().setText(code)
            self.message.setText("激活码已复制")


def main():
    app = QtWidgets.QApplication(sys.argv)
    app.setApplicationName("Weverse 离线发码")
    window = SellerWindow()
    window.show()
    if "--verify-package" in sys.argv:
        from license_client import verify

        machine = "a" * 64
        window.machine.setText(machine)
        for index, kind in enumerate(("single", "perm")):
            window.kind.setCurrentIndex(index)
            window.generate_code()
            code = window.output.toPlainText()
            if verify(code, machine=machine)[0] != kind:
                raise RuntimeError("发码工具验证失败")
            window.copy_code()
            if app.clipboard().text() != code:
                raise RuntimeError("复制激活码失败")
        app.clipboard().clear()
        QtCore.QTimer.singleShot(250, app.quit)
    sys.exit(app.exec())


if __name__ == "__main__":
    main()
