"""Windows system tray monitor for battery-powered LTE hotspots."""

import ipaddress
import json
import sys
import time
from dataclasses import dataclass
from urllib.parse import urlsplit

from PySide6.QtCore import QSettings, Qt, QTimer, QUrl, Signal
from PySide6.QtGui import QColor, QFont, QIcon, QPainter, QPixmap
from PySide6.QtWebEngineCore import (
    QWebEngineHttpRequest,
    QWebEnginePage,
    QWebEngineProfile,
    QWebEngineScript,
    QWebEngineUrlRequestInterceptor,
)
from PySide6.QtWebEngineWidgets import QWebEngineView
from PySide6.QtWidgets import (
    QApplication,
    QComboBox,
    QFormLayout,
    QLabel,
    QLineEdit,
    QMenu,
    QMessageBox,
    QPushButton,
    QSystemTrayIcon,
    QVBoxLayout,
    QWidget,
)


@dataclass(frozen=True)
class ModemProfile:
    address: str
    battery_label: str


MODEMS = {"D-Link": {"DWR-930M": ModemProfile("http://192.168.0.1", "Battery Electric Quantity")}}
LOCAL_NETWORKS = tuple(
    ipaddress.ip_network(network)
    for network in ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16", "169.254.0.0/16",
                    "127.0.0.0/8", "fc00::/7", "::1/128")
)
CHECKING = "Checking modem…"
SIGN_IN = "Sign in to the modem, then open its Dashboard."
OFFLINE = "Cannot reach the modem. Check the address and connection."
UNAVAILABLE = "Battery reading unavailable. Open the modem Dashboard."
CONNECTED = "Connected"
BLANK_PAGE = QUrl("about:blank")


def local_admin_url(value: str) -> QUrl:
    candidate = value.strip()
    if "://" not in candidate:
        candidate = "http://" + candidate
    try:
        parts = urlsplit(candidate)
        host = ipaddress.ip_address(parts.hostname or "")
        port = parts.port
    except ValueError:
        raise ValueError("Enter the modem’s local IP address, for example 192.168.0.1.") from None

    if (
        parts.scheme not in {"http", "https"}
        or not any(host in network for network in LOCAL_NETWORKS)
        or parts.username is not None
        or parts.password is not None
        or parts.path not in {"", "/"}
        or parts.query
        or parts.fragment
        or port == 0
    ):
        raise ValueError("Enter a local HTTP or HTTPS address without a login or page path.")

    url = QUrl()
    url.setScheme(parts.scheme)
    url.setHost(str(host))
    if port is not None:
        url.setPort(port)
    return url


def origin(url: QUrl) -> tuple[str, str, int]:
    return url.scheme(), url.host(), url.port(443 if url.scheme() == "https" else 80)


class LocalRequests(QWebEngineUrlRequestInterceptor):
    def __init__(self, allowed_origin, parent):
        super().__init__(parent)
        self.allowed_origin = allowed_origin

    def interceptRequest(self, info):
        url = info.requestUrl()
        if url.scheme() not in {"about", "blob", "data"} and origin(url) != self.allowed_origin:
            info.block(True)


class DashboardPage(QWebEnginePage):
    def __init__(self, profile, allowed_origin, parent):
        super().__init__(profile, parent)
        self.allowed_origin = allowed_origin

    def acceptNavigationRequest(self, url, navigation_type, is_main_frame):
        return url == BLANK_PAGE or (origin(url) == self.allowed_origin and not url.userInfo())


def dashboard_script(profile: ModemProfile) -> str:
    # Inspect the rendered text so both server-rendered and scripted firmware work.
    return r"""
        (() => {
            const label = %s;
            const documents = [document];
            const visible = element => element.getClientRects().length &&
                element.ownerDocument.defaultView.getComputedStyle(element).visibility === "visible";
            for (const current of documents) {
                for (const frame of current.querySelectorAll("iframe, frame")) {
                    if (visible(frame) && frame.contentDocument) documents.push(frame.contentDocument);
                }
            }
            const text = documents.map(current => current.body?.innerText ?? "").join("\n");
            const escaped = label.replace(/[.*+?^${}()|[\]\\]/g, "\\$&");
            const field = new RegExp(
                "(?:^|\\n)[ \\t]*" + escaped + "[ \\t]*:?[ \\t]*" +
                "(?:\\n[ \\t]*)*(\\d{1,3})[ \\t]*%%(?=[ \\t]*(?:\\n|$))", "gi");
            const matches = [...text.matchAll(field)];
            if (matches.length === 1 && Number(matches[0][1]) <= 100) {
                return Number(matches[0][1]);
            }
            const login = documents.some(current =>
                [...current.querySelectorAll('input[type="password"]')].some(visible));
            return login ? "sign-in" : null;
        })()
    """ % json.dumps(profile.battery_label)


class Dashboard(QWidget):
    updated = Signal(object, str)

    def __init__(self, address, profile, parent=None):
        super().__init__(parent)
        self.address = address
        self.dashboard_url = QUrl()
        self.script = dashboard_script(profile)
        self.status = CHECKING
        self.generation = 0
        self.deadline = None
        self.loaded = False
        self.pending = False
        self.reload_request = None

        self.browser_profile = QWebEngineProfile(self)
        allowed_origin = origin(address)
        self.interceptor = LocalRequests(allowed_origin, self.browser_profile)
        self.browser_profile.setUrlRequestInterceptor(self.interceptor)
        self.browser_profile.downloadRequested.connect(lambda request: request.cancel())

        self.view = QWebEngineView(self)
        self.page = DashboardPage(self.browser_profile, allowed_origin, self.view)
        self.view.setPage(self.page)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.addWidget(self.view)
        self.page.loadStarted.connect(self.begin_load)
        self.page.loadFinished.connect(self.finish_load)
        self.page.renderProcessTerminated.connect(lambda *_: self.fail())

        self.sampler = QTimer(self, interval=350)
        self.sampler.timeout.connect(self.sample)
        self.poller = QTimer(self, interval=30_000)
        self.poller.timeout.connect(self.refresh)
        self.poller.start()

    def publish(self, status, percentage=None):
        if self.status != status or percentage is not None:
            self.status = status
            self.updated.emit(percentage, status)

    def refresh(self):
        if self.status != SIGN_IN and self.deadline is None:
            self.navigate(self.dashboard_url if not self.dashboard_url.isEmpty() else self.address)

    def navigate(self, url):
        self.begin_load()
        # An explicit GET avoids resubmitting the router's login form on refresh.
        request = QWebEngineHttpRequest(url)
        request.setHeader(b"Cache-Control", b"no-cache")
        current_url = self.page.url()
        if bytes(url.toEncoded()).split(b"#", 1)[0] == bytes(current_url.toEncoded()).split(b"#", 1)[0]:
            # Chromium can treat a URL with a fragment as a same-document visit.
            # Leave the current document first so every poll fetches the dashboard.
            self.reload_request = request
            self.page.setUrl(BLANK_PAGE)
        else:
            self.page.load(request)

    def begin_load(self):
        self.generation += 1
        self.loaded = False
        self.pending = False
        self.deadline = time.monotonic() + 10
        self.publish(CHECKING)
        self.sampler.start()

    def finish_load(self, ok):
        if ok and self.reload_request is not None and self.page.url() == BLANK_PAGE:
            request, self.reload_request = self.reload_request, None
            self.page.load(request)
            return
        if ok and origin(self.page.url()) == self.page.allowed_origin:
            self.loaded = True
            self.sample()

    def fail(self):
        self.generation += 1
        self.deadline = None
        self.pending = False
        self.reload_request = None
        self.sampler.stop()
        self.publish(OFFLINE)
        self.poller.start()

    def sample(self):
        if self.deadline is not None and time.monotonic() >= self.deadline:
            if self.loaded:
                self.generation += 1
                self.deadline = None
                self.pending = False
                self.sampler.stop()
                self.publish(UNAVAILABLE)
                self.poller.start()
            else:
                self.fail()
                self.page.triggerAction(QWebEnginePage.WebAction.Stop)
            return
        if not self.loaded or self.pending:
            return

        self.pending = True
        generation = self.generation
        self.page.runJavaScript(
            self.script,
            QWebEngineScript.ScriptWorldId.ApplicationWorld.value,
            lambda result: self.handle_sample(generation, result),
        )

    def handle_sample(self, generation, result):
        if generation != self.generation:
            return
        self.pending = False
        if isinstance(result, (int, float)):
            self.dashboard_url = self.page.url()
            self.deadline = None
            self.sampler.stop()
            self.publish(CONNECTED, int(result))
            self.poller.start()
        elif result == "sign-in":
            self.deadline = None
            self.publish(SIGN_IN)
        elif self.deadline is None:
            # Some firmware switches from login to Dashboard without navigating.
            self.deadline = time.monotonic() + 10
            self.publish(CHECKING)

    def shutdown(self):
        self.generation += 1
        self.poller.stop()
        self.sampler.stop()
        self.page.triggerAction(QWebEnginePage.WebAction.Stop)
        self.page.deleteLater()


def tray_icon(percentage=None) -> QIcon:
    pixmap = QPixmap(64, 64)
    pixmap.fill(Qt.GlobalColor.transparent)
    painter = QPainter(pixmap)
    painter.setRenderHint(QPainter.RenderHint.Antialiasing)
    painter.setPen(Qt.PenStyle.NoPen)
    painter.setBrush(QColor("#163e4c"))
    painter.drawRoundedRect(0, 5, 64, 54, 10, 10)
    font = QFont("Segoe UI")
    font.setPixelSize(34 if percentage == 100 else 44)
    font.setBold(True)
    painter.setFont(font)
    painter.setPen(QColor("#ffffff"))
    painter.drawText(pixmap.rect(), Qt.AlignmentFlag.AlignCenter,
                     "–" if percentage is None else str(percentage))
    painter.end()
    return QIcon(pixmap)


class SettingsWindow(QWidget):
    def __init__(self):
        super().__init__()
        self.setWindowTitle("Modem Battery")
        self.resize(900, 650)
        self.settings = QSettings("ModemBattery", "ModemBattery")
        self.dashboard = None
        self.active_label = "Modem battery"

        saved_brand = self.settings.value("brand", next(iter(MODEMS)))
        saved_model = self.settings.value("model", "")
        self.brand = QComboBox()
        self.brand.addItems(MODEMS)
        if saved_brand in MODEMS:
            self.brand.setCurrentText(saved_brand)
        self.model = QComboBox()
        self.address = QLineEdit()
        self.populate_models()
        if saved_model in MODEMS[self.brand.currentText()]:
            self.model.setCurrentText(saved_model)
        try:
            address = local_admin_url(self.settings.value("address", self.profile.address, str))
        except ValueError:
            address = QUrl(self.profile.address)
        self.address.setText(address.toString())
        self.brand.currentTextChanged.connect(self.populate_models)
        self.model.currentTextChanged.connect(self.reset_address)

        connect = QPushButton("Connect")
        connect.clicked.connect(self.connect_modem)
        self.status = QLabel("Connect to your modem to start.")
        self.status.setWordWrap(True)
        self.open_dashboard = QPushButton("Open modem dashboard")
        self.open_dashboard.clicked.connect(self.show_dashboard)
        self.open_dashboard.setEnabled(False)

        form = QFormLayout()
        form.addRow("Brand", self.brand)
        form.addRow("Model", self.model)
        form.addRow("Modem address", self.address)
        form.addRow(connect)
        self.content_layout = QVBoxLayout(self)
        self.content_layout.addLayout(form)
        self.content_layout.addWidget(self.status)
        self.content_layout.addWidget(self.open_dashboard)
        self.content_layout.addStretch()

        self.tray = QSystemTrayIcon(tray_icon(), self)
        self.tray.setToolTip("Modem battery · Setup needed")
        self.menu = QMenu(self)
        self.menu.addAction("Settings", self.show_settings)
        self.menu.addAction("Refresh now", self.refresh_now)
        self.menu.addAction("Exit", self.exit)
        self.tray.setContextMenu(self.menu)
        self.tray.activated.connect(self.tray_activated)
        self.tray.show()
        if self.settings.contains("address"):
            QTimer.singleShot(0, self.connect_modem)

    @property
    def profile(self):
        return MODEMS[self.brand.currentText()][self.model.currentText()]

    def populate_models(self):
        self.model.blockSignals(True)
        self.model.clear()
        self.model.addItems(MODEMS[self.brand.currentText()])
        self.model.blockSignals(False)
        self.reset_address()

    def reset_address(self):
        self.address.setText(self.profile.address)

    def connect_modem(self):
        try:
            url = local_admin_url(self.address.text())
        except ValueError as error:
            self.status.setText(str(error))
            return

        if self.dashboard is not None:
            self.content_layout.removeWidget(self.dashboard)
            self.dashboard.updated.disconnect(self.update_reading)
            self.dashboard.shutdown()
            self.dashboard.deleteLater()

        self.active_label = f"{self.brand.currentText()} {self.model.currentText()}"
        self.address.setText(url.toString())
        for key, value in (("brand", self.brand.currentText()), ("model", self.model.currentText()),
                           ("address", url.toString())):
            self.settings.setValue(key, value)

        self.dashboard = Dashboard(url, self.profile, self)
        self.dashboard.updated.connect(self.update_reading)
        self.content_layout.insertWidget(self.content_layout.count() - 1, self.dashboard, stretch=1)
        self.dashboard.hide()
        self.open_dashboard.setEnabled(True)
        self.update_reading(None, CHECKING)
        self.dashboard.refresh()

    def update_reading(self, percentage, status):
        message = f"Battery: {percentage}%" if percentage is not None else status
        self.status.setText(message)
        self.tray.setIcon(tray_icon(percentage))
        self.tray.setToolTip(f"{self.active_label} · {message}")
        if status in {SIGN_IN, UNAVAILABLE}:
            self.dashboard.show()
        elif status == CONNECTED:
            self.dashboard.hide()

    def show_dashboard(self):
        if self.dashboard is not None:
            self.dashboard.show()
            if self.dashboard.status == OFFLINE:
                self.dashboard.refresh()

    def show_settings(self):
        self.showNormal()
        self.raise_()
        self.activateWindow()

    def tray_activated(self, reason):
        if reason in {QSystemTrayIcon.ActivationReason.Trigger, QSystemTrayIcon.ActivationReason.DoubleClick}:
            self.show_settings()

    def refresh_now(self):
        if self.dashboard is None or self.dashboard.status == SIGN_IN:
            self.show_settings()
        else:
            self.dashboard.refresh()

    def closeEvent(self, event):
        self.hide()
        event.ignore()

    def exit(self):
        self.tray.hide()
        if self.dashboard is not None:
            self.dashboard.shutdown()
        QApplication.quit()


def main() -> int:
    app = QApplication(sys.argv)
    app.setApplicationName("Modem Battery")
    app.setQuitOnLastWindowClosed(False)
    if not QSystemTrayIcon.isSystemTrayAvailable():
        QMessageBox.critical(None, "Modem Battery", "The Windows system tray is unavailable.")
        return 1
    window = SettingsWindow()
    window.show()
    return app.exec()


if __name__ == "__main__":
    raise SystemExit(main())
