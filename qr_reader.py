"""Continuously scan one or all monitors for QR codes.

Install dependencies once with:
    python -m pip install mss numpy opencv-python zxing-cpp

Run with:
    python qr_reader.py

Twilio sending uses environment variables:
    TWILIO_ACCOUNT_SID
    TWILIO_AUTH_TOKEN
    TWILIO_FROM_NUMBER
"""

from __future__ import annotations

import ctypes
from dataclasses import dataclass
from datetime import datetime
import base64
import json
import queue
import os
import re
import threading
import time
import tkinter as tk
from tkinter import messagebox, ttk
from typing import Callable
from urllib.error import HTTPError, URLError
from urllib.parse import parse_qs, quote, urlencode, urlsplit, unquote
from urllib.request import Request, urlopen
import webbrowser

try:
    import cv2
    import mss
    import numpy as np
except ImportError as exc:
    raise SystemExit(
        "Missing dependency. Run: python -m pip install mss numpy opencv-python zxing-cpp"
    ) from exc

try:
    import zxingcpp
except ImportError:
    zxingcpp = None


@dataclass(frozen=True)
class ScanEvent:
    kind: str
    timestamp: datetime
    monitor_number: int | None = None
    value: str = ""
    is_url: bool = False
    opened: bool = False
    sms_opened: bool = False
    twilio_sent: bool = False
    message: str = ""


@dataclass(frozen=True)
class SmsPayload:
    to_number: str
    body: str


def is_web_url(value: str) -> bool:
    """Accept only absolute HTTP/HTTPS URLs for automatic opening."""
    try:
        parsed = urlsplit(value.strip())
    except ValueError:
        return False
    return parsed.scheme.lower() in {"http", "https"} and bool(parsed.netloc)


def build_sms_uri(number: str, body: str) -> str:
    recipient = quote(number.strip(), safe="+")
    if recipient:
        return f"sms:{recipient}?&body={quote(body, safe='')}"
    return f"sms:?&body={quote(body, safe='')}"


def open_sms_draft(number: str, body: str) -> bool:
    sms_uri = build_sms_uri(number, body)
    if hasattr(os, "startfile"):
        os.startfile(sms_uri)  # type: ignore[attr-defined]
        return True
    return bool(webbrowser.open(sms_uri, new=2))


PHONE_RE = re.compile(r"(?<!\d)(\+?[1-9]\d(?:[\s().-]?\d){6,14})(?!\d)")


def normalize_phone_number(value: str) -> str:
    number = re.sub(r"[\s().-]", "", value.strip())
    if not number.startswith("+"):
        return ""
    if not re.fullmatch(r"\+[1-9]\d{7,14}", number):
        return ""
    return number


def parse_sms_payload(
    qr_value: str, fallback_number: str = "", fallback_body: str = ""
) -> SmsPayload:
    stripped_number = normalize_phone_number(fallback_number)
    override_body = fallback_body if fallback_body else ""

    parsed = urlsplit(qr_value.strip())
    if parsed.scheme.lower() == "sms":
        recipient = normalize_phone_number(unquote(parsed.path.split(",", 1)[0]))
        body = parse_qs(parsed.query).get("body", [""])[0]
        body = body if body else override_body
        if not recipient:
            recipient = stripped_number
        if not recipient:
            raise ValueError("SMS recipient is missing or not in E.164 format")
        if not body:
            raise ValueError("SMS body is missing")
        return SmsPayload(recipient, body)

    if stripped_number:
        return SmsPayload(stripped_number, override_body or qr_value)

    lines = qr_value.splitlines()
    for index, line in enumerate(lines):
        match = PHONE_RE.search(line)
        if not match:
            continue
        recipient = normalize_phone_number(match.group(1))
        if not recipient:
            continue
        remaining_line = (line[: match.start()] + line[match.end() :]).strip(" :-|,;")
        body_parts = [part for part in lines[:index] if part]
        if remaining_line:
            body_parts.append(remaining_line)
        body_parts.extend(part for part in lines[index + 1 :] if part)
        body = override_body or "\n".join(body_parts)
        if not body:
            raise ValueError("QR code contains a phone number but no SMS body")
        return SmsPayload(recipient, body)

    raise ValueError("No SMS recipient found in QR code or SMS number field")


def send_twilio_sms(payload: SmsPayload, from_number: str) -> str:
    account_sid = os.environ.get("TWILIO_ACCOUNT_SID", "").strip()
    auth_token = os.environ.get("TWILIO_AUTH_TOKEN", "").strip()
    sender = normalize_phone_number(from_number or os.environ.get("TWILIO_FROM_NUMBER", ""))

    if not account_sid or not auth_token:
        raise RuntimeError("TWILIO_ACCOUNT_SID and TWILIO_AUTH_TOKEN are required")
    if not sender:
        raise RuntimeError("Twilio From number is missing or not in E.164 format")

    url = f"https://api.twilio.com/2010-04-01/Accounts/{account_sid}/Messages.json"
    data = urlencode(
        {
            "To": payload.to_number,
            "From": sender,
            "Body": payload.body,
        }
    ).encode("utf-8")
    token = base64.b64encode(f"{account_sid}:{auth_token}".encode("utf-8")).decode(
        "ascii"
    )
    request = Request(
        url,
        data=data,
        headers={
            "Authorization": f"Basic {token}",
            "Content-Type": "application/x-www-form-urlencoded",
        },
        method="POST",
    )

    try:
        with urlopen(request, timeout=20) as response:
            result = json.loads(response.read().decode("utf-8"))
    except HTTPError as exc:
        details = exc.read().decode("utf-8", errors="replace")
        try:
            error = json.loads(details)
            details = error.get("message") or details
        except json.JSONDecodeError:
            pass
        raise RuntimeError(f"Twilio rejected the SMS: {details}") from exc
    except URLError as exc:
        raise RuntimeError(f"Could not reach Twilio: {exc.reason}") from exc

    return str(result.get("sid", "queued"))


class QrScreenWatcher:
    def __init__(
        self,
        on_event: Callable[[ScanEvent], None],
        monitor_number: int = 0,
        interval_seconds: float = 0.75,
        cooldown_seconds: float = 3.0,
        auto_open_links: bool = False,
        auto_open_sms: bool = False,
        sms_number: str = "",
        sms_body: str = "",
        auto_send_twilio: bool = False,
        twilio_from_number: str = "",
    ) -> None:
        self.on_event = on_event
        self.monitor_number = monitor_number
        self.interval_seconds = interval_seconds
        self.cooldown_seconds = cooldown_seconds
        self.auto_open_links = auto_open_links
        self.auto_open_sms = auto_open_sms
        self.sms_number = sms_number
        self.sms_body = sms_body
        self.auto_send_twilio = auto_send_twilio
        self.twilio_from_number = twilio_from_number
        self._stop_event = threading.Event()
        self._thread: threading.Thread | None = None
        self._seen_at: dict[str, float] = {}

    @property
    def running(self) -> bool:
        return self._thread is not None and self._thread.is_alive()

    def start(self) -> None:
        if self.running:
            return
        self._stop_event.clear()
        self._thread = threading.Thread(
            target=self._run, name="qr-screen-watcher", daemon=True
        )
        self._thread.start()

    def stop(self, timeout: float = 2.0) -> None:
        self._stop_event.set()
        if self._thread and self._thread is not threading.current_thread():
            self._thread.join(timeout)

    def _run(self) -> None:
        detector = cv2.QRCodeDetector()
        self._configure_detector(detector)
        try:
            with mss.MSS() as capture:
                physical_monitors = capture.monitors[1:]
                if not physical_monitors:
                    raise RuntimeError("No monitors were found")
                if self.monitor_number > len(physical_monitors):
                    raise RuntimeError(
                        f"Monitor {self.monitor_number} is no longer available"
                    )

                if self.monitor_number == 0:
                    targets = list(enumerate(physical_monitors, start=1))
                else:
                    targets = [
                        (self.monitor_number, physical_monitors[self.monitor_number - 1])
                    ]

                scan_index = 0
                while not self._stop_event.is_set():
                    cycle_started = time.monotonic()
                    upscale_scan = scan_index % 3 == 0
                    thorough_scan = scan_index % 12 == 0
                    for number, monitor in targets:
                        if self._stop_event.is_set():
                            break
                        bgra_frame = np.asarray(capture.grab(monitor))
                        bgr_frame = cv2.cvtColor(bgra_frame, cv2.COLOR_BGRA2BGR)
                        for value in self._decode(
                            detector,
                            bgr_frame,
                            use_upscale=upscale_scan or thorough_scan,
                            thorough=thorough_scan,
                        ):
                            self._handle_detection(number, value)

                    scan_index += 1
                    elapsed = time.monotonic() - cycle_started
                    wait_time = max(0.0, self.interval_seconds - elapsed)
                    self._stop_event.wait(wait_time)
        except Exception as exc:
            self.on_event(
                ScanEvent("error", datetime.now(), message=str(exc))
            )

    @staticmethod
    def _decode(
        detector: cv2.QRCodeDetector,
        frame: np.ndarray,
        use_upscale: bool = True,
        thorough: bool = True,
    ) -> list[str]:
        values: list[str] = []
        for candidate in QrScreenWatcher._candidate_frames(
            frame, use_upscale, thorough
        ):
            for value in QrScreenWatcher._decode_candidate(
                detector, candidate, use_curved=thorough
            ):
                if value not in values:
                    values.append(value)
            if values and not thorough:
                break
        if not values and thorough:
            for tile in QrScreenWatcher._tile_frames(frame):
                for value in QrScreenWatcher._decode_zxing(tile):
                    if value not in values:
                        values.append(value)
                if values:
                    break
        return values

    @staticmethod
    def _configure_detector(detector: cv2.QRCodeDetector) -> None:
        for setter_name in ("setEpsX", "setEpsY"):
            setter = getattr(detector, setter_name, None)
            if setter is not None:
                try:
                    setter(0.4)
                except cv2.error:
                    pass

    @staticmethod
    def _candidate_frames(
        frame: np.ndarray, use_upscale: bool, thorough: bool
    ) -> list[np.ndarray]:
        gray = cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY)
        candidates = [
            frame,
            cv2.bitwise_not(gray),
        ]

        height, width = gray.shape[:2]
        area = height * width
        if use_upscale or thorough:
            fast_scale = 2.0 if int(area * 2.0 * 2.0) <= 24_000_000 else 1.5
            candidates.extend(
                QrScreenWatcher._scaled_candidates(
                    gray,
                    height,
                    width,
                    scales=(fast_scale,),
                    max_scaled_pixels=24_000_000,
                )
            )

        if not thorough:
            return candidates

        candidates.extend([gray, cv2.equalizeHist(gray)])

        block_size = min(31, max(3, min(gray.shape[:2])))
        if block_size % 2 == 0:
            block_size -= 1
        threshold = cv2.adaptiveThreshold(
            gray,
            255,
            cv2.ADAPTIVE_THRESH_GAUSSIAN_C,
            cv2.THRESH_BINARY,
            block_size,
            2,
        )
        candidates.extend([threshold, cv2.bitwise_not(threshold)])

        return candidates

    @staticmethod
    def _scaled_candidates(
        gray: np.ndarray,
        height: int,
        width: int,
        scales: tuple[float, ...],
        max_scaled_pixels: int,
    ) -> list[np.ndarray]:
        candidates: list[np.ndarray] = []
        inverted = cv2.bitwise_not(gray)
        for scale in scales:
            if int(height * width * scale * scale) > max_scaled_pixels:
                continue
            for image in (gray, inverted):
                candidates.append(
                    cv2.resize(
                        image,
                        None,
                        fx=scale,
                        fy=scale,
                        interpolation=cv2.INTER_CUBIC,
                    )
                )
        return candidates

    @staticmethod
    def _tile_frames(frame: np.ndarray) -> list[np.ndarray]:
        height, width = frame.shape[:2]
        tiles: list[np.ndarray] = []
        for grid in (3, 4):
            step_x = max(1, width // grid)
            step_y = max(1, height // grid)
            tile_w = min(width, int(step_x * 1.35))
            tile_h = min(height, int(step_y * 1.35))
            for y in range(0, height, step_y):
                for x in range(0, width, step_x):
                    x2 = min(width, x + tile_w)
                    y2 = min(height, y + tile_h)
                    if x2 - x >= 80 and y2 - y >= 80:
                        tiles.append(frame[y:y2, x:x2])
        return tiles

    @staticmethod
    def _decode_zxing(frame: np.ndarray) -> list[str]:
        if zxingcpp is None:
            return []
        try:
            results = zxingcpp.read_barcodes(
                frame,
                formats=zxingcpp.BarcodeFormat.QRCode,
                try_rotate=True,
                try_downscale=True,
                try_invert=True,
            )
        except (ValueError, RuntimeError, TypeError):
            return []
        return list(
            dict.fromkeys(result.text for result in results if result.text)
        )

    @staticmethod
    def _decode_candidate(
        detector: cv2.QRCodeDetector, frame: np.ndarray, use_curved: bool = False
    ) -> list[str]:
        values: list[str] = []
        values.extend(QrScreenWatcher._decode_zxing(frame))
        if values:
            return list(dict.fromkeys(values))

        try:
            found, decoded, _points, _straight = detector.detectAndDecodeMulti(frame)
            if found:
                values.extend(value for value in decoded if value)
        except (cv2.error, ValueError):
            pass

        if not values:
            try:
                value, _points, _straight = detector.detectAndDecode(frame)
                if value:
                    values.append(value)
            except (cv2.error, ValueError):
                pass

        if use_curved and not values:
            curved_decode = getattr(detector, "detectAndDecodeCurved", None)
            if curved_decode is not None:
                try:
                    value, _points, _straight = curved_decode(frame)
                    if value:
                        values.append(value)
                except (cv2.error, ValueError):
                    pass
        return list(dict.fromkeys(values))

    def _handle_detection(self, monitor_number: int, value: str) -> None:
        now = time.monotonic()
        previous = self._seen_at.get(value)
        if previous is not None and now - previous < self.cooldown_seconds:
            return
        self._seen_at[value] = now

        expiry = now - max(self.cooldown_seconds * 2, 60.0)
        self._seen_at = {
            item: seen_time
            for item, seen_time in self._seen_at.items()
            if seen_time >= expiry
        }

        web_url = is_web_url(value)
        opened = False
        sms_opened = False
        twilio_sent = False
        message = ""
        if self.auto_open_links and web_url:
            try:
                opened = bool(webbrowser.open(value, new=2))
                if not opened:
                    message = "Browser did not accept the URL"
            except Exception as exc:
                message = f"Could not open link: {exc}"

        if self.auto_open_sms:
            try:
                payload = parse_sms_payload(value, self.sms_number, self.sms_body)
                sms_opened = open_sms_draft(payload.to_number, payload.body)
                if sms_opened:
                    message = "SMS draft opened"
                else:
                    message = "SMS app did not accept the draft"
            except Exception as exc:
                message = f"Could not open SMS draft: {exc}"

        if self.auto_send_twilio:
            try:
                payload = parse_sms_payload(value, self.sms_number, self.sms_body)
                sid = send_twilio_sms(payload, self.twilio_from_number)
                twilio_sent = True
                message = f"Twilio queued SMS {sid}"
            except Exception as exc:
                message = f"Could not send Twilio SMS: {exc}"

        self.on_event(
            ScanEvent(
                kind="detected",
                timestamp=datetime.now(),
                monitor_number=monitor_number,
                value=value,
                is_url=web_url,
                opened=opened,
                sms_opened=sms_opened,
                twilio_sent=twilio_sent,
                message=message,
            )
        )


class QrReaderApp:
    def __init__(self, root: tk.Tk) -> None:
        self.root = root
        root.title("QR Screen Reader")
        root.minsize(780, 430)

        self._events: queue.Queue[ScanEvent] = queue.Queue()
        self._watcher: QrScreenWatcher | None = None
        self._monitor_numbers: dict[str, int] = {}
        self.monitor_var = tk.StringVar()
        self.interval_var = tk.StringVar(value="0.75")
        self.cooldown_var = tk.StringVar(value="3")
        self.auto_open_var = tk.BooleanVar(value=False)
        self.auto_sms_var = tk.BooleanVar(value=False)
        self.sms_number_var = tk.StringVar()
        self.sms_body_var = tk.StringVar()
        self.auto_twilio_var = tk.BooleanVar(value=False)
        self.twilio_from_var = tk.StringVar(value=os.environ.get("TWILIO_FROM_NUMBER", ""))
        self.status_var = tk.StringVar(value="Stopped")

        self._build_ui()
        self._refresh_monitors()
        root.protocol("WM_DELETE_WINDOW", self._close)
        root.after(100, self._drain_events)

    def _build_ui(self) -> None:
        outer = ttk.Frame(self.root, padding=14)
        outer.pack(fill="both", expand=True)

        settings = ttk.LabelFrame(outer, text="Watcher settings", padding=10)
        settings.pack(fill="x")
        settings.columnconfigure(1, weight=1)

        ttk.Label(settings, text="Screen").grid(row=0, column=0, sticky="w")
        self.monitor_box = ttk.Combobox(
            settings, textvariable=self.monitor_var, state="readonly", width=45
        )
        self.monitor_box.grid(row=0, column=1, sticky="ew", padx=8)
        self.refresh_button = ttk.Button(
            settings, text="Refresh", command=self._refresh_monitors
        )
        self.refresh_button.grid(row=0, column=2)

        ttk.Label(settings, text="Scan every").grid(
            row=1, column=0, sticky="w", pady=(9, 0)
        )
        interval_frame = ttk.Frame(settings)
        interval_frame.grid(row=1, column=1, sticky="w", padx=8, pady=(9, 0))
        self.interval_spin = ttk.Spinbox(
            interval_frame,
            from_=0.2,
            to=10.0,
            increment=0.05,
            textvariable=self.interval_var,
            width=8,
        )
        self.interval_spin.pack(side="left")
        ttk.Label(interval_frame, text=" seconds").pack(side="left")

        ttk.Label(settings, text="Repeat cooldown").grid(
            row=2, column=0, sticky="w", pady=(9, 0)
        )
        cooldown_frame = ttk.Frame(settings)
        cooldown_frame.grid(row=2, column=1, sticky="w", padx=8, pady=(9, 0))
        self.cooldown_spin = ttk.Spinbox(
            cooldown_frame,
            from_=0,
            to=3600,
            increment=5,
            textvariable=self.cooldown_var,
            width=8,
        )
        self.cooldown_spin.pack(side="left")
        ttk.Label(cooldown_frame, text=" seconds").pack(side="left")

        self.open_check = ttk.Checkbutton(
            settings,
            text="Automatically open detected HTTP/HTTPS links",
            variable=self.auto_open_var,
        )
        self.open_check.grid(
            row=3, column=1, columnspan=2, sticky="w", padx=8, pady=(9, 0)
        )

        self.sms_check = ttk.Checkbutton(
            settings,
            text="Automatically open SMS draft with QR contents",
            variable=self.auto_sms_var,
        )
        self.sms_check.grid(
            row=4, column=1, columnspan=2, sticky="w", padx=8, pady=(9, 0)
        )

        ttk.Label(settings, text="SMS number").grid(
            row=5, column=0, sticky="w", pady=(9, 0)
        )
        self.sms_number_entry = ttk.Entry(
            settings,
            textvariable=self.sms_number_var,
            width=28,
        )
        self.sms_number_entry.grid(row=5, column=1, sticky="w", padx=8, pady=(9, 0))

        ttk.Label(settings, text="SMS body").grid(
            row=6, column=0, sticky="w", pady=(9, 0)
        )
        self.sms_body_entry = ttk.Entry(
            settings,
            textvariable=self.sms_body_var,
            width=45,
        )
        self.sms_body_entry.grid(row=6, column=1, sticky="ew", padx=8, pady=(9, 0))

        self.twilio_check = ttk.Checkbutton(
            settings,
            text="Automatically send SMS with Twilio",
            variable=self.auto_twilio_var,
        )
        self.twilio_check.grid(
            row=7, column=1, columnspan=2, sticky="w", padx=8, pady=(9, 0)
        )

        ttk.Label(settings, text="Twilio From").grid(
            row=8, column=0, sticky="w", pady=(9, 0)
        )
        self.twilio_from_entry = ttk.Entry(
            settings,
            textvariable=self.twilio_from_var,
            width=28,
        )
        self.twilio_from_entry.grid(row=8, column=1, sticky="w", padx=8, pady=(9, 0))

        controls = ttk.Frame(outer)
        controls.pack(fill="x", pady=(12, 8))
        self.start_button = ttk.Button(
            controls, text="Start watching", command=self._start
        )
        self.start_button.pack(side="left")
        self.stop_button = ttk.Button(
            controls, text="Stop", command=self._stop, state="disabled"
        )
        self.stop_button.pack(side="left", padx=(8, 0))
        ttk.Label(controls, textvariable=self.status_var).pack(side="right")

        results = ttk.LabelFrame(outer, text="Detected QR codes", padding=8)
        results.pack(fill="both", expand=True)
        results.rowconfigure(0, weight=1)
        results.columnconfigure(0, weight=1)
        self.tree = ttk.Treeview(
            results,
            columns=("time", "screen", "type", "value", "action"),
            show="headings",
            selectmode="browse",
        )
        headings = {
            "time": ("Time", 80),
            "screen": ("Screen", 65),
            "type": ("Type", 60),
            "value": ("Contents", 430),
            "action": ("Action", 105),
        }
        for column, (label, width) in headings.items():
            self.tree.heading(column, text=label)
            self.tree.column(
                column, width=width, minwidth=50, stretch=column == "value"
            )
        self.tree.grid(row=0, column=0, sticky="nsew")
        scrollbar = ttk.Scrollbar(results, orient="vertical", command=self.tree.yview)
        scrollbar.grid(row=0, column=1, sticky="ns")
        self.tree.configure(yscrollcommand=scrollbar.set)
        self.tree.bind("<Double-1>", self._copy_selected)
        ttk.Label(
            outer,
            text="Double-click a result to copy it. Auto-open is off by default.",
        ).pack(anchor="w", pady=(7, 0))

    def _refresh_monitors(self) -> None:
        try:
            with mss.MSS() as capture:
                monitors = capture.monitors[1:]
            labels = ["All screens"]
            self._monitor_numbers = {"All screens": 0}
            for number, monitor in enumerate(monitors, start=1):
                label = (
                    f"Screen {number} — {monitor['width']}×{monitor['height']} "
                    f"at ({monitor['left']}, {monitor['top']})"
                )
                labels.append(label)
                self._monitor_numbers[label] = number
            self.monitor_box.configure(values=labels)
            self.monitor_var.set(labels[0])
        except Exception as exc:
            messagebox.showerror("Monitor error", f"Could not list screens:\n{exc}")

    def _start(self) -> None:
        try:
            interval = float(self.interval_var.get())
            cooldown = float(self.cooldown_var.get())
            if not 0.2 <= interval <= 10:
                raise ValueError("Scan interval must be between 0.2 and 10 seconds.")
            if not 0 <= cooldown <= 3600:
                raise ValueError("Cooldown must be between 0 and 3600 seconds.")
            monitor_number = self._monitor_numbers[self.monitor_var.get()]
            if self.auto_twilio_var.get():
                if not os.environ.get("TWILIO_ACCOUNT_SID", "").strip():
                    raise ValueError("TWILIO_ACCOUNT_SID is not set.")
                if not os.environ.get("TWILIO_AUTH_TOKEN", "").strip():
                    raise ValueError("TWILIO_AUTH_TOKEN is not set.")
                if not normalize_phone_number(self.twilio_from_var.get()):
                    raise ValueError("Twilio From must be an E.164 number, e.g. +49123456789.")
                fallback_number = self.sms_number_var.get()
                if fallback_number and not normalize_phone_number(fallback_number):
                    raise ValueError("SMS number must be E.164 when set, e.g. +49123456789.")
        except (ValueError, KeyError) as exc:
            messagebox.showerror("Invalid settings", str(exc))
            return

        self._watcher = QrScreenWatcher(
            self._events.put,
            monitor_number,
            interval,
            cooldown,
            self.auto_open_var.get(),
            self.auto_sms_var.get(),
            self.sms_number_var.get(),
            self.sms_body_var.get(),
            self.auto_twilio_var.get(),
            self.twilio_from_var.get(),
        )
        self._watcher.start()
        self.status_var.set("Watching…")
        self.start_button.configure(state="disabled")
        self.stop_button.configure(state="normal")
        for widget in self._setting_widgets():
            widget.configure(state="disabled")

    def _stop(self) -> None:
        if self._watcher:
            self._watcher.stop()
            self._watcher = None
        self.status_var.set("Stopped")
        self.start_button.configure(state="normal")
        self.stop_button.configure(state="disabled")
        self.monitor_box.configure(state="readonly")
        for widget in self._setting_widgets()[1:]:
            widget.configure(state="normal")

    def _setting_widgets(self) -> tuple[ttk.Widget, ...]:
        return (
            self.monitor_box,
            self.refresh_button,
            self.interval_spin,
            self.cooldown_spin,
            self.open_check,
            self.sms_check,
            self.sms_number_entry,
            self.sms_body_entry,
            self.twilio_check,
            self.twilio_from_entry,
        )

    def _drain_events(self) -> None:
        while True:
            try:
                event = self._events.get_nowait()
            except queue.Empty:
                break
            if event.kind == "error":
                self._stop()
                messagebox.showerror("Scanner error", event.message)
                continue

            if event.twilio_sent:
                action = event.message or "Twilio sent"
            elif event.opened:
                action = "Opened"
            elif event.sms_opened:
                action = event.message or "SMS draft opened"
            else:
                action = event.message or "Detected"
            self.tree.insert(
                "",
                0,
                values=(
                    event.timestamp.strftime("%H:%M:%S"),
                    event.monitor_number,
                    "Link" if event.is_url else "Text",
                    event.value,
                    action,
                ),
            )
        self.root.after(100, self._drain_events)

    def _copy_selected(self, _event: tk.Event) -> None:
        selection = self.tree.selection()
        if selection:
            value = self.tree.item(selection[0], "values")[3]
            self.root.clipboard_clear()
            self.root.clipboard_append(value)
            self.status_var.set("Copied QR contents")

    def _close(self) -> None:
        if self._watcher:
            self._watcher.stop()
        self.root.destroy()


def main() -> None:
    try:
        ctypes.windll.shcore.SetProcessDpiAwareness(1)
    except (AttributeError, OSError):
        pass
    root = tk.Tk()
    QrReaderApp(root)
    root.mainloop()


if __name__ == "__main__":
    main()
