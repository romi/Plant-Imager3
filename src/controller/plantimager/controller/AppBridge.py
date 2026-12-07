import subprocess
from threading import Thread
from weakref import finalize

import zmq
from PySide6.QtCore import Property
from PySide6.QtCore import QObject
from PySide6.QtCore import QStringListModel
from PySide6.QtCore import Qt
from PySide6.QtCore import Signal
from PySide6.QtCore import Slot
from PySide6.QtQml import QmlElement
from PySide6.QtQml import QmlSingleton

from plantimager.commons import deviceregistry
from plantimager.commons.logging import create_logger
from plantimager.commons.systemd import is_systemd_process
from plantimager.controller.camera.CameraBridge import CameraBridge
from plantimager.controller.camera.CameraBridge import DummyCameraBridge
from plantimager.controller.mqtt_bridge import MqttBridge
from plantimager.controller.scanner.rpc_controller import RPCControllerServer
from plantimager.controller.scanner.scanner import Scanner

logger = create_logger("AppBridge")

QML_IMPORT_NAME = "PlantImagerApp"
QML_IMPORT_MAJOR_VERSION = 1
QML_IMPORT_MINOR_VERSION = 0  # Optional

_last_init_error: BaseException | None = None


@QmlElement
@QmlSingleton
class AppBridge(QObject):
    """
    Singleton class which is the main bridge of the application.

    AppBridge is a shared object accessible across the application.
    It initializes the zmq context and a device registry. When a new device is registered it creates the
    appropriate bridge for the application.

    Attributes
    ----------
    context: zmq.Context
        Unique ZMQ context of the application.
    registry: deviceregistry.DeviceRegistry
        Device registry of the application.
    device_list: list[str]
        List of device names.
    device_bridges: list[CameraBridge]
        List of camera bridges.
    """

    currentCameraChanged = Signal(QObject)
    deviceListChanged = Signal()
    scannerChanged = Signal(QObject)
    _registryNewDevice = Signal(str, str, str)
    _registryRemoveDevice = Signal(str, str, str)

    def __init__(self, parent=None):
        try:
            super().__init__(parent)
            self.context = zmq.Context()
            self.registry = deviceregistry.DeviceRegistry(context=self.context)
            # /!\ callback will be executed in registry thread
            # callback will only emit a signal
            # connection must be queued so that the slot is executed in the main thread
            self.registry.add_new_device_callback(self._new_device_callback)
            self.registry.add_device_removed_callback(self._remove_device_callback)
            self.registry.daemon = True
            self._registryNewDevice.connect(self._create_new_device, Qt.ConnectionType.QueuedConnection)
            self._registryRemoveDevice.connect(self._remove_device, Qt.ConnectionType.QueuedConnection)
            self.device_list: list[str] = []
            self.device_bridges: list[CameraBridge] = []

            self._currentCamera = DummyCameraBridge(self)
            self._scanner = Scanner()

            self._controller_server = RPCControllerServer(self.context, "tcp://localhost:14567", self._scanner)
            self.scannerChanged.connect(self._controller_server.handle_scanner_changed)
            self._controller_thread = Thread(target=self._controller_server.serve_forever, name="RPCControllerServer")
            self._controller_thread.daemon = True
            self._controller_thread.start()

            self._mqtt = MqttBridge(self)
            self._mqtt.start()

            self.registry.start()

            def finalizer(registry, controller_server, controller_thread, context, mqtt):
                logger.debug("finalizing AppBridge")
                mqtt.stop()
                registry.stop()
                registry.join()
                controller_server.stop_server()
                print(controller_thread, context)
                controller_thread.join()
                context.term()
                logger.debug("AppBridge finalized")

            finalize(self, finalizer, self.registry, self._controller_server, self._controller_thread, self.context, self._mqtt)
        except BaseException as exc:
            global _last_init_error
            _last_init_error = exc
            import traceback

            traceback.print_exc()
            raise

    @Property(QObject, notify=currentCameraChanged)
    def currentCamera(self) -> CameraBridge:
        return self._currentCamera

    @currentCamera.setter
    def currentCamera(self, camera: CameraBridge):
        if self._currentCamera is not camera:
            self._currentCamera = camera
            self.currentCameraChanged.emit(camera)

    @Property(QObject, notify=scannerChanged)
    def scanner(self) -> Scanner:
        return self._scanner

    @Property(QObject, constant=True)
    def mqtt(self) -> MqttBridge:
        return self._mqtt

    @Slot(str, str, result=bool)
    def sendCameraCommand(self, name: str, action: str) -> bool:
        """Publishes a lifecycle command to one picamera over MQTT."""
        return self._mqtt.publishCommand(name, action)

    @Slot(str, result=bool)
    def sendFleetCommand(self, action: str) -> bool:
        """Publishes a lifecycle command to every picamera over MQTT."""
        return self._mqtt.publishAll(action)

    @Slot(int, result=CameraBridge)
    def getCameraBridgeAtIndex(self, index: int) -> CameraBridge:
        """
        (Slot) Returns the camera bridge at a given index.

        Parameters
        ----------
        index: int
            Index of the camera bridge.

        Returns
        -------
        CameraBridge
        """
        return self.device_bridges[index]

    @Property(QObject, notify=deviceListChanged)
    def deviceList(self) -> QStringListModel:
        self.model = QStringListModel(sorted(self.device_list))
        return self.model

    @Slot(str, str, str)
    def _create_new_device(self, device_type: str, addr: str, name: str):
        """
        Slot creating a new device if device type is recognized.

        Meant to be connected to the signal `_registryNewDevice` as a QueuedConnection.
        """
        logger.debug(f"--> New device for {addr}: {device_type}, {name}")
        if device_type.lower() == "camera":
            logger.debug("New camera, creating bridge and adding to scanner.")
            new_bridge = CameraBridge(name, addr, self.context)
            self.device_list.append(name)
            self.device_bridges.append(new_bridge)
            self.deviceListChanged.emit()
            self.scanner.add_camera(new_bridge.camera)
            if not self._currentCamera:
                self.currentCamera = new_bridge
                self.currentCameraChanged.emit(new_bridge)
        logger.debug(f"<-- New device for {addr}: {device_type}, {name}")

    def _new_device_callback(self, device_type: str, addr: str, name: str):
        """
        Callback called by deviceregistry when a new device is registered.

        This must return immediately as to avoid deadlocks.

        Parameters
        ----------
        device_type
        addr
        name

        Returns
        -------

        """
        logger.debug(f"New device callback for {addr}: {device_type}, {name}")
        # emit a signal that is connected with QueuedConnection so that it doesn't block
        self._registryNewDevice.emit(device_type, addr, name)

    @Slot(str, str, str)
    def _remove_device(self, device_type: str, addr: str, name: str):
        """
        Slot removing an existing device.

        Meant to be connected to the signal `_registryRemoveDevice` as a QueuedConnection.
        """
        logger.debug(f"--> Removing device {name} of type {device_type} at {addr}")
        idx = self.device_list.index(name)
        device = self.device_bridges[idx]
        self.scanner.remove_camera(device.camera)
        del self.device_list[idx]
        del self.device_bridges[idx]
        if len(self.device_bridges) == 0:
            self._currentCamera = DummyCameraBridge(self)
            self.currentCameraChanged.emit(self._currentCamera)
        self.deviceListChanged.emit()
        logger.debug(f"<-- Removing device {name} of type {device_type} at {addr}")

    def _remove_device_callback(self, device_type: str, addr: str, name: str):
        """
        Callback called by deviceregistry when a device is unregistered.

        This must return immediately as to avoid deadlocks.
        Parameters
        ----------
        device_type
        addr
        name

        Returns
        -------

        """
        try:
            # in case callback is called when self underlying c++ object is already destroyed
            # emit a signal that is connected with QueuedConnection so that it doesn't block
            self._registryRemoveDevice.emit(device_type, addr, name)
        except RuntimeError:
            pass

    @Slot()
    def shutdown_host(self):
        """Shuts down the host."""
        subprocess.run(["poweroff"])

    @Slot()
    def reboot_host(self):
        """Reboots the host."""
        subprocess.run(["reboot"])

    @Slot()
    def restart_app(self):
        """Reboots the app."""
        subprocess.run(["systemctl", "--user", "restart", "plant-imager-app.service"])

    @Property(bool, constant=True)
    def is_systemd_service(self) -> bool:
        return subprocess.run(["systemctl", "--user", "is-active", "plant-imager-app.service",
                               "-q"]).returncode == 0 and is_systemd_process()
