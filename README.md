# QR Screen Reader

A Python desktop app that watches one or all monitors for QR codes. It decodes screen captures locally, shows the results in a history, and copies a result when you double-click it.

## Run on Windows

Install Python 3.11 or newer with Tkinter. Run these commands from the repository directory.

```powershell
py -m venv .venv
.\.venv\Scripts\python.exe -m pip install mss numpy opencv-python zxing-cpp
.\.venv\Scripts\python.exe qr_reader.py
```

Choose a monitor and click **Start**, then show a QR code on the selected screen. Click **Stop** to end capture.

Automatic link opening, SMS drafts and Twilio sending are off by default. Enable these actions only for QR codes you trust. When you enable Twilio sending, the app sends the recipient and message to Twilio and normal Twilio charges may apply. Configure `TWILIO_ACCOUNT_SID`, `TWILIO_AUTH_TOKEN` and `TWILIO_FROM_NUMBER` in your environment.

## License

The [MIT License](LICENSE) permits commercial use subject to its terms.
