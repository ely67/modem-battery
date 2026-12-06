import contextlib
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from PySide6.QtCore import QCoreApplication, QEvent, QUrl
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication

from modem_battery import CONNECTED, MODEMS, SIGN_IN, UNAVAILABLE, Dashboard, local_admin_url


class DashboardHandler(BaseHTTPRequestHandler):
    def do_GET(self):
        if self.path == "/dashboard" and self.server.signed_in:
            body = f"""
                <p>Signal Strength:<br>84%</p>
                <p><b>Battery Electric Quantity:</b><br>{self.server.percentage}%</p>
            """
        elif self.path == "/unknown":
            body = "<p>Signal Strength:<br>84%</p>"
        else:
            body = '<input type="password"><a href="/dashboard#status">Dashboard</a>'
        response = f"<!doctype html><html><body>{body}</body></html>".encode()
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(response)))
        self.end_headers()
        with contextlib.suppress(ConnectionError):
            self.wfile.write(response)

    def log_message(self, *_):
        pass


class DashboardTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])
        cls.app.setQuitOnLastWindowClosed(False)

    def setUp(self):
        self.http = ThreadingHTTPServer(("127.0.0.1", 0), DashboardHandler)
        self.http.signed_in = False
        self.http.percentage = 96
        self.thread = threading.Thread(target=self.http.serve_forever, daemon=True)
        self.thread.start()
        self.admin = local_admin_url(f"127.0.0.1:{self.http.server_port}")
        self.dashboard = Dashboard(self.admin, MODEMS["D-Link"]["DWR-930M"])
        self.readings = []
        self.dashboard.updated.connect(lambda percentage, status: self.readings.append((percentage, status)))

    def tearDown(self):
        self.dashboard.shutdown()
        self.dashboard.deleteLater()
        QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
        self.http.shutdown()
        self.http.server_close()
        self.thread.join()

    def expect_reading(self, percentage, status, timeout=12):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if self.readings and self.readings[-1] == (percentage, status):
                return
            QTest.qWait(35)
        self.fail(f"Expected {(percentage, status)!r}, got {self.readings!r}")

    def test_sign_in_refresh_and_session_expiry(self):
        self.dashboard.refresh()
        self.expect_reading(None, SIGN_IN)
        self.http.signed_in = True
        self.dashboard.page.setUrl(self.admin.resolved(QUrl("/dashboard#status")))
        self.expect_reading(96, CONNECTED)

        for percentage in (0, 100):
            with self.subTest(percentage=percentage):
                self.http.percentage = percentage
                self.dashboard.refresh()
                self.expect_reading(percentage, CONNECTED)

        self.http.signed_in = False
        self.dashboard.refresh()
        self.expect_reading(None, SIGN_IN)

    def test_missing_battery_ignores_signal_percentage(self):
        self.dashboard.navigate(self.admin.resolved(QUrl("/unknown")))
        self.expect_reading(None, UNAVAILABLE)
        self.assertTrue(all(percentage is None for percentage, _ in self.readings))


class AdminAddressTests(unittest.TestCase):
    def test_local_address_with_optional_scheme_or_port(self):
        self.assertEqual(local_admin_url(" 192.168.0.1 ").toString(), "http://192.168.0.1")
        self.assertEqual(local_admin_url("https://10.0.0.1:8443/").toString(), "https://10.0.0.1:8443")

    def test_rejects_external_or_credential_bearing_addresses(self):
        for address in ("https://example.com", "https://1.1.1.1", "http://name@10.0.0.1", "10.0.0.1/path"):
            with self.subTest(address=address), self.assertRaises(ValueError):
                local_admin_url(address)
