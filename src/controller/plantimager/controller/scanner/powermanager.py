"""
Manages the switching on and off of the various components of the scanner via the GPIO
"""
import os
import datetime
import inspect
import weakref
from enum import StrEnum
from typing import Callable
from functools import update_wrapper

import threading

import serial
import zmq
from PySide6.QtCore import QObject, Signal, Slot, Property, QTimer

from plantimager.commons.logging import create_logger
from plantimager.controller.gpio import GPIOProxy, LOW, OUT
from plantimager.controller.scanner.dummy_cnc import DummyCNC
from plantimager.controller.scanner.grbl import CNC
from plantimager.controller.scanner.hal import AbstractCNC


def _stop_timers(*timers):
    for t in timers:
        if t is None:
            continue
        try:
            t.stop()
        except RuntimeError:
            pass


def _is_grbl_cnc(obj) -> bool:
    if obj is None:
        return False
    try:
        if isinstance(obj, CNC):
            return True
    except TypeError:
        pass
    return getattr(obj, "__class__", None).__name__ == "CNC"


def _allow_dummy_cnc(cli_allow: bool | None = None) -> bool:
    if cli_allow is not None:
        return cli_allow
    if os.getenv("PI3_ALLOW_DUMMY_CNC", "").lower() in ("1", "true", "yes"):
        return True
    return os.getenv("PI3_CNC_MODE", "real").lower() == "dummy"

logger = create_logger(__name__)

GPIO_CNC_PIN = int(os.getenv("GPIO_CNC_PIN", 17))
GPIO_LIGHTS_PIN = int(os.getenv("GPIO_LIGHTS_PIN", 27))
GPIO_GROWTH_LIGHTS_PIN = int(os.getenv("GPIO_GROWTH_LIGHTS_PIN", 22))

# Floors for timelapse power timing (s): the CNC power-up leg, and the
# standby floor as a multiple of it (power down + back up). Overridable for
# tests via PI3_MIN_WARMUP_SEC / PI3_STANDBY_WARMUP_FACTOR.
MIN_WARMUP_SEC = int(os.getenv("PI3_MIN_WARMUP_SEC", 45))
STANDBY_WARMUP_FACTOR = int(os.getenv("PI3_STANDBY_WARMUP_FACTOR", 2))

if MIN_WARMUP_SEC != 45 or STANDBY_WARMUP_FACTOR != 2:
    logger.warning(
        "Power timing floors overridden via env "
        f"(PI3_MIN_WARMUP_SEC={MIN_WARMUP_SEC}s, PI3_STANDBY_WARMUP_FACTOR={STANDBY_WARMUP_FACTOR}); "
        "values below the physical minimums risk cold-CNC scan failures."
    )


def activity_monitor(obj: object, callback: Callable[[], None]):
    """
    Wraps all methods of the given `obj` to trigger a specified callback before executing
    the original method.
    """
    for attr in dir(obj):
        try:
            got = getattr(obj, attr)
        except Exception:
            continue
        if not inspect.ismethod(got) and not inspect.isfunction(getattr(type(obj), attr, None)):
            continue
        original_method = got

        def _make_wrapper(orig):
            def f(*args, **kwargs):
                callback()
                return orig(*args, **kwargs)
            return update_wrapper(f, orig)

        setattr(obj, attr, _make_wrapper(original_method))
    return obj

class PowerManagerMode(StrEnum):
    SCAN = "scan"
    AUTO = "auto"  # automatic light schedule
    MANUAL = "manual"
    STARTING = "starting"  # transitional: powered on, connecting the CNC
    FINALIZING = "finalizing"  # transitional: parking + powering the CNC down

class PowerManager(QObject):

    cnc: CNC | None
    cnc_ready = Signal(object)
    modeChanged = Signal(str)
    _cnc_result_signal = Signal(object)
    _powerdown_done = Signal()

    def __init__(self, warmup_period: float, parent=None, allow_dummy: bool | None = None):
        """
        Initialize the PowerManager instance.

        This class provides control over the power management system, including
        handling CNC connections, light toggling, and manual/automatic power
        management modes. It relies on GPIO for hardware interactions and provides
        timing mechanisms to manage various operations.

        Parameters
        ----------
        warmup_period : float
            The duration (in seconds) required for components to warm up before a
            specific operation.
        parent : optional
            The parent QObject for the timers created within the object. Defaults
            to ``None``.
        allow_dummy : bool | None
            Exclusive CNC backend: True → only DummyCNC, False/None → only GRBL CNC
            (env `PI3_ALLOW_DUMMY_CNC`/`PI3_CNC_MODE` or CLI overrides). None defers to env.

        Attributes
        ----------
        cnc : AbstractCNC or None
            Represents the CNC connection object. Defaults to ``None`` until an
            active connection is established.
        warmup_period : float
            The configured warmup period (in seconds).
        manual_mode_timer : QTimer
            A single-shot timer used to manage the manual mode timeout. It triggers
            after 5 minutes (converted to milliseconds).
        warmup_timer : QTimer
            A single-shot timer that powers up the scanner at ``next_scan - warmup_period``
            once a scan has been armed via :meth:`arm_for_scan`.
        cnc_connect_timer : QTimer
            A regular timer used to periodically attempt CNC reconnections. It is
            triggered every 1.2 seconds (1200 milliseconds).
        _mode : PowerManagerMode
            Tracks the current power management mode. Defaults to
            ``PowerManagerMode.AUTO``.
        _next_warmup_date : datetime.datetime or None
            Holds the date and time of the next warmup operation. Defaults to ``None``.
        """
        super().__init__(parent)
        self._gpio_available = True
        gpio_context = zmq.Context()
        try:
            self._gpio = GPIOProxy(gpio_context, timeout=500)
            self._gpio.setup(
                (GPIO_CNC_PIN, GPIO_LIGHTS_PIN, GPIO_GROWTH_LIGHTS_PIN),
                mode=OUT,
                initial=LOW
            )
        except (TimeoutError, OSError, RuntimeError) as exc:
            logger.warning(f"GPIO unavailable ({exc}); running without hardware GPIO")
            self._gpio_available = False
            self._gpio = None
        if not self._gpio_available:
            gpio_context.term()
        self._allow_dummy: bool = _allow_dummy_cnc(allow_dummy)
        self.cnc: AbstractCNC | None = None
        self._connecting: bool = False
        self._pending_mode: PowerManagerMode | None = None
        self.warmup_period: float = warmup_period
        self.standby_threshold_sec: int = 600
        self.manual_mode_timer = QTimer(parent=self, singleShot=True, interval=60 * 5 * 1000)  # 5 minutes in ms
        self.manual_mode_timer.timeout.connect(self._manual_mode_timeout)
        self.warmup_timer = QTimer(parent=self, singleShot=True)
        self.warmup_timer.timeout.connect(self._on_warmup_timer)
        self.cnc_connect_timer = QTimer(parent=self, singleShot=False, interval=1200)
        self.cnc_connect_timer.timeout.connect(self._dispatch_cnc_connect)
        self._cnc_result_signal.connect(self._on_cnc_connect_result)
        self._powerdown_done.connect(self._on_powerdown_done)
        self.destroyed.connect(
            lambda _=None, _a=self.warmup_timer, _b=self.manual_mode_timer, _c=self.cnc_connect_timer: _stop_timers(_a, _b, _c)
        )
        weakref.finalize(self, _stop_timers, self.warmup_timer, self.manual_mode_timer, self.cnc_connect_timer)
        self._mode: PowerManagerMode = PowerManagerMode.AUTO
        self._next_warmup_date: datetime.datetime | None = None
        self._next_scan_at: datetime.datetime | None = None
        self._apply_lights(PowerManagerMode.AUTO)
        self._set_cnc_power(False)
        self.cnc_connect_timer.start()
        self._dispatch_cnc_connect()

    def _create_cnc(self) -> AbstractCNC:
        if self._allow_dummy:
            return DummyCNC()
        return CNC()

    # ------------------------------------------------------------------
    # Mode transitions
    # ------------------------------------------------------------------
    @Property(str, notify=modeChanged)
    def mode(self) -> PowerManagerMode:
        """Current state. Read-only; transitions go through try_set_mode."""
        return self._mode

    def try_set_mode(self, mode: PowerManagerMode) -> bool:
        return self._set_mode(mode)

    def _set_mode(self, mode: PowerManagerMode) -> bool:
        """Validate and apply an external mode request. Returns whether it was accepted."""
        if mode == self._mode:
            return True
        if mode == PowerManagerMode.MANUAL and self._mode in (PowerManagerMode.SCAN, PowerManagerMode.STARTING):
            logger.warning("Cannot transition to MANUAL mode from SCAN.")
            return False
        if self._mode == PowerManagerMode.STARTING:
            if mode == PowerManagerMode.AUTO:
                # Abort an in-flight connection attempt.
                self._pending_mode = None
                self._set_stable(PowerManagerMode.AUTO)
                self._apply_lights(PowerManagerMode.AUTO)
                self._set_cnc_power(False)
                return True
            logger.warning(f"Cannot retarget from STARTING to {mode}.")
            return False
        if self._mode == PowerManagerMode.FINALIZING:
            logger.warning(f"Cannot transition from FINALIZING to {mode}.")
            return False

        if mode == PowerManagerMode.AUTO:
            if self.cnc is not None:
                self._start_powerdown()
            else:
                self._set_stable(PowerManagerMode.AUTO)
                self._apply_lights(PowerManagerMode.AUTO)
                self._set_cnc_power(False)
            return True
        if mode in (PowerManagerMode.SCAN, PowerManagerMode.MANUAL):
            if self.cnc is None:
                self._start_connecting(mode)
            else:
                self._set_stable(mode)
                self._apply_lights(mode)
            return True
        logger.error(f"Unknown mode: {mode}")
        return False

    def _set_stable(self, mode: PowerManagerMode):
        self._mode = mode
        self.modeChanged.emit(mode)

    # --- powering up (STARTING) ---
    def _start_connecting(self, target: PowerManagerMode):
        """Power on the CNC board and begin auto-connecting toward ``target``."""
        self._pending_mode = target
        self._mode = PowerManagerMode.STARTING
        self.modeChanged.emit(PowerManagerMode.STARTING)
        self._apply_lights(PowerManagerMode.SCAN)  # work lights on, growth off
        self._set_cnc_power(True)
        self._dispatch_cnc_connect()

    @Slot()
    def _dispatch_cnc_connect(self):
        if _is_grbl_cnc(self.cnc):
            return
        if self._allow_dummy and isinstance(self.cnc, DummyCNC):
            return
        if self._connecting:
            return
        if self._mode != PowerManagerMode.STARTING:  # only connect while starting up
            return
        self._connecting = True
        t = threading.Thread(target=self._do_cnc_connect_blocking, daemon=True)
        t.start()

    def _do_cnc_connect_blocking(self):
        cnc = None
        try:
            cnc = self._create_cnc()
        except (serial.SerialException, RuntimeError, Exception):
            cnc = None
        self._cnc_result_signal.emit(cnc)

    @Slot(object)
    def _on_cnc_connect_result(self, cnc):
        self._connecting = False
        if cnc is None:  # failed; the connect timer will retry
            return
        if self._mode != PowerManagerMode.STARTING:
            # Stale result after abort to AUTO — never commit a live CNC. `cnc` here
            # is a fresh object we never handed off (self.cnc is None), so stop()
            # only frees its own serial port. NEVER touch the shared GPIO pin here —
            # pin power is owned solely by the mode transitions.
            try:
                cnc.stop()
            except Exception:
                pass
            return
        target = self._pending_mode or PowerManagerMode.SCAN
        self.cnc = cnc
        if target == PowerManagerMode.MANUAL:
            activity_monitor(self.cnc, self.manual_mode_timer.start)
            self.manual_mode_timer.start()
        self._pending_mode = None
        self._set_stable(target)
        self.cnc_ready.emit(self.cnc)

    # --- powering down (FINALIZING) ---
    def _start_powerdown(self):
        """Stops the CNC, then power the cnc controller off."""
        self._mode = PowerManagerMode.FINALIZING
        self.modeChanged.emit(PowerManagerMode.FINALIZING)
        # work lights off, growth lights on now; CNC power waits for the park
        self._apply_lights(PowerManagerMode.AUTO)
        threading.Thread(target=self._do_powerdown_blocking, daemon=True).start()

    def _do_powerdown_blocking(self):
        try:
            cnc = self.cnc
            if cnc is not None:
                cnc.stop()  # dev: parks (reset_pos + wait) then closes serial — blocks
            self._set_cnc_power(False)  # only once the CNC is finalized
        finally:
            self._powerdown_done.emit()

    @Slot()
    def _on_powerdown_done(self):
        self.manual_mode_timer.stop()
        self.cnc = None
        self._set_stable(PowerManagerMode.AUTO)

    # ------------------------------------------------------------------
    # GPIO power
    # ------------------------------------------------------------------
    def _apply_lights(self, mode: PowerManagerMode):
        """Sync work/growth lights to a stable mode. Does not touch the CNC pin,
        whose power is owned by the STARTING/FINALIZING transitions."""
        if not getattr(self, "_gpio_available", True):
            return
        try:
            if mode == PowerManagerMode.AUTO:
                self._gpio.set_pin(GPIO_LIGHTS_PIN, False)
                self._gpio.set_pin(GPIO_GROWTH_LIGHTS_PIN, True)
            else:  # SCAN / MANUAL powered
                self._gpio.set_pin(GPIO_LIGHTS_PIN, True)
                self._gpio.set_pin(GPIO_GROWTH_LIGHTS_PIN, False)
        except (OSError, RuntimeError) as exc:
            logger.warning(f"GPIO write failed in _apply_lights: {exc}")

    def _set_cnc_power(self, on: bool):
        if not getattr(self, "_gpio_available", True):
            return
        try:
            self._gpio.set_pin(GPIO_CNC_PIN, on)
        except (OSError, RuntimeError) as exc:
            logger.warning(f"GPIO write failed in _set_cnc_power: {exc}")

    def get_cnc(self):
        return self.cnc

    # ------------------------------------------------------------------
    # Manual mode timeout
    # ------------------------------------------------------------------
    @Slot()
    def _manual_mode_timeout(self):
        """Handle the manual-mode timeout, returning to AUTO/SCAN based on the next scan."""
        self.manual_mode_timer.stop()
        if self._mode != PowerManagerMode.MANUAL:
            return

        if self._next_scan_at is None:
            self.try_set_mode(PowerManagerMode.AUTO)
            return
        now = datetime.datetime.now(datetime.timezone.utc) if self._next_scan_at.tzinfo else datetime.datetime.now()
        if self._next_scan_at - now < datetime.timedelta(seconds=self.standby_threshold_sec):
            self.try_set_mode(PowerManagerMode.SCAN)  # scan too soon to power down
        else:
            self.try_set_mode(PowerManagerMode.AUTO)

    # ------------------------------------------------------------------
    # Scheduled scanning / warm-up
    # ------------------------------------------------------------------
    @Slot()
    def _on_warmup_timer(self):
        """Warm-up timer fired — power up the scanner for an imminent scan."""
        self.try_set_mode(PowerManagerMode.SCAN)

    def arm_for_scan(self, next_scan_at: datetime.datetime, standby_threshold_sec: int):
        """
        Decide and schedule power so the scanner is ready for a scan at ``next_scan_at``.

        If the next scan is far enough away (``delta > standby_threshold_sec``) the
        manager returns to ``AUTO`` (growth lights, scanner idle) and arms its internal
        warm-up timer to power up ``warmup_period`` before the scan. Otherwise it stays
        in ``SCAN`` mode (already powered). This is the single power-policy decision;
        warnings are logged for each branch.

        Called by ``TimeLapse`` each time it re-arms for the next scheduled scan.

        Parameters
        ----------
        next_scan_at : datetime.datetime
            When the next scan will run (timezone-aware).
        standby_threshold_sec : int
            If the next scan is sooner than this many seconds, keep the scanner powered
            on in ``SCAN`` mode instead of dropping to ``AUTO``.
        """
        self.warmup_timer.stop()
        if next_scan_at.tzinfo is None:
            next_scan_at = next_scan_at.replace(tzinfo=datetime.timezone.utc)
        now = datetime.datetime.now(datetime.timezone.utc)
        delta = (next_scan_at - now).total_seconds()
        self._next_scan_at = next_scan_at
        self.standby_threshold_sec = standby_threshold_sec

        if delta > standby_threshold_sec:
            logger.info(
                f"Next scan in {delta:.0f}s (above standby threshold {standby_threshold_sec}s), "
                f"dropping to AUTO and warming up before the scan."
            )
            self._next_warmup_date = next_scan_at - datetime.timedelta(seconds=self.warmup_period)
            self.try_set_mode(PowerManagerMode.AUTO)
            warmup_in = max(0, delta - self.warmup_period)
            self.warmup_timer.setInterval(int(warmup_in * 1000))
            self.warmup_timer.start()
        else:
            logger.info(
                f"Next scan in {delta:.0f}s (within standby threshold {standby_threshold_sec}s), "
                f"keeping scanner powered in SCAN mode."
            )
            if self._mode != PowerManagerMode.SCAN:
                self.try_set_mode(PowerManagerMode.SCAN)
            else:
                self._apply_lights(PowerManagerMode.SCAN)
