# Modem Battery

Modem Battery is a Windows system tray app that displays the charge of a battery-powered LTE hotspot. Its first modem profile is **D-Link DWR-930M** for the English dashboard shown on hardware **B1**, firmware **1.04ME**.

## Run on Windows

Install 64-bit Python 3.12, then open PowerShell in this folder and run:

```powershell
py -3.12 -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
.\.venv\Scripts\pythonw.exe modem_battery.py
```

Use `python.exe` in the last command to keep a console open for troubleshooting.

1. Connect your PC to the hotspot over Wi-Fi or with a USB data cable.
2. Select **D-Link** and **DWR-930M**, enter the modem’s local IP address if it differs from `192.168.0.1`, and click **Connect**.
3. Sign in on the modem’s own page inside the settings window. Open **Dashboard** if it does not open automatically. The app reads **Battery Electric Quantity** and checks the dashboard every 30 seconds.
4. Close settings to leave the app running in the tray. If it appears under the tray overflow arrow, enable the icon in Windows Taskbar settings.

The tray shows the numeric value. Hover to see the full percentage or connection status. Left-click to reopen settings. Right-click for **Refresh now** and **Exit**. An en dash indicates that the app has no current reading.

The model and address are saved for the Windows user. The embedded browser keeps the router session in memory. Sign in again after restarting the app or when the router session expires.

## Verify the app

Run the integration tests with the same virtual environment:

```powershell
.\.venv\Scripts\python.exe -m unittest discover -s tests -v
```

The tests use a local dashboard fixture. To verify firmware compatibility, compare the tray value with the actual modem dashboard, confirm that a changed percentage reaches the tray, and check that monitoring recovers after reconnecting the modem. A firmware version with a different dashboard or sign-in behavior may need its own profile.
