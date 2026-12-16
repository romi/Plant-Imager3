"""
Remote Procedure Call (RPC) Framework.

This module provides a lightweight RPC framework built on top of ZeroMQ.
It supports method execution (both JSON-serializable and binary buffers),
property proxying, and a publish-subscribe signaling mechanism.

Clients boot disconnected and handshake lazily on first use. Requests carry a
unique id that servers echo; stale replies are discarded. Server dispatch and
the registry loop guarantee one reply per request, and client calls run under
an explicit state machine guarded by runtime contracts (``deal``).

Classes
-------
NoResult
    Represents an operation failure with error details.
RPCSignal
    Lightweight publish-subscribe signal implementation.
RPCProperty
    RPC-enabled property descriptor for proxying attribute access.
RPCClient
    Abstract client class for connecting to and interacting with an RPC server.
RPCServer
    Server class that exposes methods, properties, and signals over the network.
"""
import copy
import inspect
import json
import logging
import re
import sys
import time
import traceback
import weakref
from enum import StrEnum
from functools import partial
from functools import wraps
from queue import Empty
from queue import Queue
from threading import RLock
from threading import Thread
from typing import Any
from typing import Callable
from uuid import uuid4
from weakref import WeakMethod
from weakref import finalize

import deal
import zmq
from decorator import decorate
from zmq import ZMQBindError

from plantimager.commons.deviceregistry import AliveCheckState
from plantimager.commons.deviceregistry import register_device
from plantimager.commons.deviceregistry import send_alive_check
from plantimager.commons.deviceregistry import unregister_device
from plantimager.commons.logging import create_logger
from plantimager.commons.systemd import notify_watchdog
from plantimager.commons.utils import coerce_to_generic
from plantimager.commons.utils import is_instance_of_generic

__all__ = ["RPCClient", "RPCServer", "RPCProperty", "RPCSignal", "NoResult", "ClientState", "RPCStateError"]

logger = create_logger("RPC", level=logging.INFO)

PROPERTY_TIMEOUT_MS = 10000
CLIENT_TIMEOUT_GRACE_MS = 500


class RPCEvents(StrEnum):
    """
    Enumeration of valid RPC event types used for communication
    between clients and servers.
    """
    PROPERTY_GET = "PROPERTY_GET"
    PROPERTY_SET = "PROPERTY_SET"
    METHOD_CALL = "METHOD_CALL"
    GET_INVENTORY = "GET_INVENTORY"
    STOP_SERVER = "STOP_SERVER"
    INIT_SIGNALS_HANDLING = "INIT_SIGNALS_HANDLING"
    EMIT_SIGNAL = "EMIT_SIGNAL"


class ClientState(StrEnum):
    """States of the client request/response state machine.

    ``DISCONNECTED`` is the weakest legal state: construction never contacts
    the server. ``IDLE`` means the inventory and signal subscription are ready
    and a request may be sent. ``WAITING_REPLY`` is owned by the thread inside
    :meth:`RPCClient._exchange`; ``RECONNECTING`` is the handshake state after
    a transport failure. The transition guards make a desynchronized REQ
    socket an invariant violation instead of a silent wrong reply.
    """

    DISCONNECTED = "DISCONNECTED"
    IDLE = "IDLE"
    WAITING_REPLY = "WAITING_REPLY"
    RECONNECTING = "RECONNECTING"


class RPCStateError(RuntimeError):
    """Raised when a request is attempted from an illegal client state."""


def _may_send(self, package: dict, timeout: int | None, multipart: bool) -> bool:
    """Contract: a send may only start from IDLE or the reconnect handshake."""
    return self._state in (ClientState.IDLE, ClientState.RECONNECTING)


def _still_sendable(self, package: dict, timeout: int | None, multipart: bool, result) -> bool:
    """Contract: a request cycle restores its pre-send state on exit."""
    return self._state in (ClientState.IDLE, ClientState.RECONNECTING)


def _one_reply_sent(self, request: dict, result: int) -> bool:
    """Contract: every dispatched request produces exactly one reply."""
    return result == 1


def _lock_held(self, package: dict, timeout: int | None, multipart: bool) -> bool:
    """Contract: a REQ exchange only happens while holding the client lock."""
    return self._lock._is_owned()


def _valid_timeout(self, method, params, timeout_ms: int | None, multipart: bool) -> bool:
    """Contract: a registered timeout is positive or None (inline execution)."""
    return timeout_ms is None or timeout_ms > 0


def _cleanup_state_matches(self, *args, result) -> bool:
    """Contract: the finalizer tracks the live client socket and receiver."""
    if self._cleanup_state.get("socket") is not self.socket:
        return False
    receiver = self._signal_receiver
    return receiver is None or self._cleanup_state.get("signal_receiver") is receiver


def _registration_consistent(self, *args, result) -> bool:
    """Contract: registration identity and its finalizer mirror agree."""
    state = self._cleanup_state
    name = getattr(self, "name", "")
    uuid = getattr(self, "uuid", None)
    registry_addr = getattr(self, "registry_addr", "")
    return (
        (state.get("uuid") or "") == (uuid or "")
        and (state.get("registry_addr") or "") == (registry_addr or "")
        and bool(name) == bool(uuid) == bool(registry_addr)
    )


url_parser = re.compile(r"([a-zA-Z]*)://([a-zA-Z.0-9]*):?(\d*)")


class NoResult:
    """
    Represents an outcome with no result, typically used to indicate
    an operation failure along with associated error details.

    This class encapsulates the error message and traceback information
    to provide a structured representation of operation failures, useful
    for logging or debugging purposes.

    This class is Falsey

    Attributes
    ----------
    error : str
        A string containing the error message describing the nature
        of the failure.
    traceback : str
        A string containing the traceback or detailed information
        about where and why the failure occurred.
    """

    def __init__(self, error: str, traceback: str):
        self.error = error
        self.traceback = traceback

    def __bool__(self):
        return False


class RPCSignal:
    """
    Lightweight publish‑subscribe signal implementation.

    This class stores either strong or weak references to callables and invokes
    them with supplied arguments.

    Instances are created with a variable number of *type specifications* that
    describe the expected arguments for the signal. These specifications are
    stored unchanged in the :attr:`args` attribute; they are **not** validated at
    runtime but may be used by callers for documentation or static checking.

    Connections are added via :meth:`connect` and removed via :meth:`disconnect`.
    When the signal is emitted with :meth:`emit`, each stored connection is called
    in the order it was added. Weak references that have been garbage‑collected
    are silently ignored.

    Parameters
    ----------
    *arg_types : tuple
        Positional argument type specifications supplied at construction time.
        The contents are opaque to the implementation - they are kept only for
        external introspection.

    Attributes
    ----------
    arg_types : tuple
        The positional argument type specifications supplied to ``__init__``.
        Callers may inspect this attribute for documentation or validation
        purposes.
    connections : list
        A mutable list of connected callables or weak references. Each entry is
        either a callable object or a :class:`weakref.WeakMethod`. The list is
        modified by :meth:`connect` and :meth:`disconnect`. Callables are
        invoked in the order they were added when :meth:`emit` is called.

    See Also
    --------
    weakref.WeakMethod : Standard library class used to store weak references to bound methods.

    Examples
    --------
    >>> from plantimager.commons.RPC import RPCSignal
    >>> def listener(x, y): print(f"Received: {x}, {y}")
    >>> signal = RPCSignal(int, str)
    >>> signal.connect(listener)
    >>> signal.emit(10, "hello")
    Received: 10, hello
    >>> signal.disconnect(listener)
    """

    def __init__(self, *arg_types):
        """
        Initialize a new ``RPCSignal`` instance.

        Parameters
        ----------
        *arg_types : tuple
            Positional argument type specifications. The values are stored in
            :attr:`args` but are otherwise not interpreted by the signal.

        Notes
        -----
        ``arg_types`` can be any hashable objects (e.g., ``int``, ``str``,
        ``numpy.ndarray``) that the user wishes to document as the expected
        argument types for the signal.
        """
        self.arg_types = arg_types
        self.connections: list[Callable | WeakMethod] = []

    def emit(self, *args):
        """
        Emit the signal, invoking all connected callables.

        Parameters
        ----------
        *args : tuple
            Positional arguments that will be forwarded to each connected
            callable. The number and type of arguments should match the
            specifications stored in :attr:`args`, but this is not enforced.

        Notes
        -----
        - Weak references stored as :class:`weakref.WeakMethod` are dereferenced
          before the call; if the underlying object has been garbage‑collected,
          the entry is simply skipped.
        - Any exception raised by a connected callable propagates to the caller
          of :meth:`emit`. The method does **not** catch or suppress errors.

        Examples
        --------
        >>> from plantimager.commons.RPC import RPCSignal
        >>> def listener(x, y): print(f"Received: {x}, {y}")
        >>> signal = RPCSignal(int, str)
        >>> signal.connect(listener)
        >>> signal.emit(10, "hello")
        Received: 10, hello
        """
        args = self.validate_args(*args, coerce=True)
        for conn in self.connections:
            if isinstance(conn, WeakMethod) and (func := conn()):
                # If the onnection is a WeakMethod and the method still lives
                func(*args)
            elif not isinstance(conn, weakref.WeakMethod):
                # If this is not a weak method (ergo an actual method)
                conn(*args)

    def validate_args(self, *args, coerce=False) -> tuple:
        """
        Validates and coerces input arguments based on expected types.

        This method validates the provided `args` against the expected types specified
        in `self.arg_types`. If `coerce` is set to `True`, it attempts to coerce the
        arguments to the expected types when a mismatch occurs. If validation or coercion
        fails, the method raises appropriate exceptions.

        Parameters
        ----------
        *args
            Positional arguments to be validated against `self.arg_types`. The number
            of arguments must match the number of expected types.
        coerce : bool, optional
            If `True`, attempts to coerce arguments to the expected type in case of a
            mismatch. Defaults to `False`.

        Returns
        -------
        tuple
            A tuple of validated (or coerced) arguments in the same order as the input.

        Raises
        ------
        RuntimeError
            Raised if the number of provided arguments does not match the number of
            expected types in `self.arg_types`.
        TypeError
            Raised if an argument type mismatch occurs and `coerce` is `False`, or if
            coercion fails when `coerce` is `True`.

        See Also
        --------
        coerce_to_generic : Function used to coerce arguments to generic types.
        is_instance_of_generic : Function to check whether an argument matches an expected type.
        """
        if len(args) != len(self.arg_types):
            logger.error(f"Expected {len(self.arg_types)} arguments, got {len(args)}.")
            raise RuntimeError(f"Expected {len(self.arg_types)} arguments, got {len(args)}.")
        new_args = []
        # Validates and coerces each argument; errors on type mismatch
        for i, (arg, arg_type) in enumerate(zip(args, self.arg_types)):
            if coerce:
                new_args.append(coerce_to_generic(arg, arg_type))
            elif is_instance_of_generic(arg, arg_type):
                new_args.append(arg)
            else:
                logger.error(f"Argument {i} of type {type(arg)} is not an instance of {arg_type}.")
                raise TypeError(f"Argument {i} of type {type(arg)} is not an instance of {arg_type}.")
        return tuple(new_args)

    def connect(self, conn: Callable | WeakMethod):
        """
        Connect a callable (or weak reference) to the signal.

        Parameters
        ----------
        conn : Callable or weakref.WeakMethod
            The function, bound method, or weak reference that should be called
            when the signal is emitted.

        Raises
        ------
        TypeError
            If ``conn`` is neither a callable nor a :class:`weakref.WeakMethod`.

        Notes
        -----
        The same ``conn`` is added only once; duplicate connections are ignored.

        Examples
        --------
        >>> from plantimager.commons.RPC import RPCSignal
        >>> def listener(x, y): print(f"Received: {x}, {y}")
        >>> signal = RPCSignal(int, str)
        >>> signal.connect(listener)
        >>> signal.emit(10, "hello")
        Received: 10, hello
        """
        if not isinstance(conn, (weakref.WeakMethod, Callable)):
            raise TypeError("Expected callable or weakref.WeakMethod, got {}".format(type(conn)))
        if conn not in self.connections:
            self.connections.append(conn)

    def disconnect(self, conn: Callable = None):
        """
        Remove a previously connected callable or clear all connections.

        Parameters
        ----------
        conn : Callable, optional
            The specific callable or weak reference to remove. If omitted (or
            ``None``), *all* connections are cleared.

        Raises
        ------
        ValueError
            If ``conn`` is provided but is not present in :attr:`connections`.

        Notes
        -----
        After a successful call, the target is no longer invoked by future
        :meth:`emit` calls.

        Examples
        --------
        >>> from plantimager.commons.RPC import RPCSignal
        >>> def listener(x, y): print(f"Received: {x}, {y}")
        >>> signal = RPCSignal(int, str)
        >>> signal.connect(listener)
        >>> signal.emit(10, "hello")
        Received: 10, hello
        >>> signal.disconnect(listener)
        >>> signal.emit(10, "hello")
        """
        if conn:
            self.connections.remove(conn)
        else:
            self.connections.clear()


class RPCProperty(property):
    """
    RPC-enabled property descriptor.

    This subclass of :class:`property` adds optional notification support
    via an :class:`RPCSignal`. When a property created with ``RPCProperty``
    is assigned a new value, the supplied ``notify`` signal (if provided)
    can be emitted to inform remote listeners of the change. The class is
    typically used as a decorator on a getter function; the optional
    ``notify`` argument is stored on the resulting property object and can
    be accessed by custom setter implementations.
    The setter must explicitly emit the ''notify'' signal if a change occurred.

    Attributes
    ----------
    _notifier : RPCSignal or None
        Signal that will be emitted when the property's value changes.
        It is initialized from the ``notify`` argument of ``__init__`` and
        may be ``None`` when no notification is required.
    _auto_notify: bool
        When True, when the setter of the property is called and the value is
          modified, the _notifier is emitted.
    """

    def __init__(self, fget=None, fset=None, fdel=None, doc=None, notify: RPCSignal = None, auto_notify=False):
        """
        Initialize the property with optional RPC notification.

        This subclass of ``property`` adds support for emitting an RPC signal
        when the property value changes. If ``auto_notify`` is ``True`` the
        signal provided via ``notify`` is emitted automatically after a successful
        set operation; otherwise the caller must trigger the notification
        manually.

        Parameters
        ----------
        fget : callable, optional
            Getter function that receives the instance and returns the attribute
            value.
        fset : callable, optional
            Setter function that receives the instance and the value to assign.
        fdel : callable, optional
            Deleter function that receives the instance and removes the attribute.
        doc : str, optional
            Documentation string for the property.
        notify : RPCSignal, optional
            RPC signal emitted when the property value is changed.
        auto_notify : bool, default: ``False``
            When ``True``, automatically emit ``notify`` after a successful set.

        See Also
        --------
        property
            Built‑in ``property`` class that this class extends.
        """
        super().__init__(fget=fget, fset=fset, fdel=fdel, doc=doc)
        self._notifier: RPCSignal | None = notify
        self._auto_notify: bool = auto_notify

    def __call__(self, func: Callable):
        return RPCProperty(fget=func, notify=self._notifier, auto_notify=self._auto_notify)

    def getter(self, fget):
        prop = super().getter(fget)
        prop._notifier = self._notifier
        prop._auto_notify = self._auto_notify
        return prop

    def setter(self, fset):
        prop = super().setter(fset)
        prop._notifier = self._notifier
        prop._auto_notify = self._auto_notify
        return prop

    def deleter(self, fdel):
        prop = super().deleter(fdel)
        prop._notifier = self._notifier
        prop._auto_notify = self._auto_notify
        return prop

    def __set__(self, obj, value):
        """
        Set the property on *obj* and emit the ``_notifier`` signal if the
        observable value actually changes.

        The logic is:
        1. Retrieve the old value via the getter (if any).
        2. Call the original setter.
        3. Retrieve the new value via the getter.
        4. If ``old != new`` and a notifier exists, emit the signal with the
           new value.
        """
        # Step 1 - capture the old value (may be None if no getter)
        old_val = None
        if self._auto_notify and self.fget is not None:
            try:
                old_val = self.fget(obj)
            except Exception:
                # If the getter fails we simply ignore the old value;
                # the change‑detection will fall back to always emit.
                old_val = object()  # unique sentinel

        # Step 2 - invoke the original setter (if any)
        super().__set__(obj, value)

        # Step 3 - capture the new value via the getter (if any)
        new_val = None
        if self._auto_notify and self.fget is not None:
            try:
                new_val = self.fget(obj)
            except Exception:
                new_val = object()  # unique sentinel

        # Step 4 - emit if changed and a notifier is present
        if self._auto_notify and self._notifier is not None and old_val != new_val:
            try:
                self._notifier.emit(new_val)
            except Exception as exc:
                # We never want a notification failure to break the setter.
                logger.error(f"Failed to emit RPCProperty change signal: {exc}")


class RPCSignalReceiver(Thread):
    """
    Background thread that listens for and dispatches RPC signals from the server.

    This thread binds a ZeroMQ `REP` socket to a random port and continuously
    polls for incoming signal events. When a signal is received, it emits the
    corresponding proxy signal on the client side.

    Attributes
    ----------
    context : zmq.Context
        The ZeroMQ context used to create the socket.
    url : str
        The base URL to bind the receiver socket (e.g., "tcp://127.0.0.1").
    signals : dict[str, RPCSignal]
        A dictionary mapping signal names to their corresponding `RPCSignal`
        instances on the client.
    socket : zmq.Socket
        A ZeroMQ SUB socket that receives broadcasted signal events from the server.
    _stop_flag : bool
        A flag used by `run()` to know when to exit the loop.
    """

    def __init__(self, context: zmq.Context, url: str, signals: dict[str, RPCSignal]):
        """
        Initialize a new `RPCSignalReceiver`.

        Parameters
        ----------
        context : zmq.Context
            The ZeroMQ context used to create the socket.
        url : str
            The base URL of the server's ``PUB`` endpoint (e.g. ``"tcp://127.0.0.1"``).
        signals : dict[str, RPCSignal]
            Dictionary mapping signal names to the corresponding
            `RPCSignal` instances on the client.

        Notes
        -----
        The underlying socket is a ``SUB`` socket that subscribes to *all*
        topics (``socket.setsockopt_string(zmq.SUBSCRIBE, "")``). This class
        does not expose the socket directly; use the public attributes if
        custom behaviour is required.

        Raises
        ------
        TypeError
            If ``context`` is not a :class:`zmq.Context` instance, ``url`` is not
            a string, or ``signals`` is not a ``dict`` with string keys.
        """
        super().__init__(name="RPCSignalReceiver")
        self.context = context
        self.url = url  # now the server's PUB endpoint
        self._stop_flag = False
        self.signals = signals
        self.socket: zmq.Socket = context.socket(zmq.SUB)
        self.socket.setsockopt(zmq.LINGER, 0)
        self.socket.connect(url)  # connect to the server's PUB endpoint
        self.socket.setsockopt_string(zmq.SUBSCRIBE, "")  # subscribe to all

    def run(self):
        """
        Continuously processes incoming socket requests to emit signals.

        This method runs an event loop that listens for incoming JSON requests via
        a ZeroMQ socket. Requests are expected to contain an event key and
        associated data such as signals and arguments. If a request matches the
        expected event type (`RPCEvents.EMIT_SIGNAL`), a corresponding signal
        is emitted. The loop runs until the `_stop_flag` is set to `True`.

        Notes
        -----
        - Signals with no local proxy are logged and ignored, and a failing
          callback is logged without stopping the loop. The receiver must keep
          running for the lifetime of the client regardless of server signals.

        Raises
        ------
        zmq.ZMQError
            If there is an issue receiving data via the ZeroMQ socket.

        Examples
        --------
        >>> import zmq
        >>> from threading import Thread
        >>> from plantimager.commons.RPC import RPCSignal
        >>> from plantimager.commons.RPC import RPCSignalReceiver
        >>> ctx = zmq.Context()
        >>> signals = {"update": RPCSignal()}
        >>> receiver = RPCSignalReceiver(ctx, "tcp://127.0.0.1:5555", signals)
        >>> receiver.start()               # start the background thread
        >>> # ... elsewhere, the server publishes a signal ...
        >>> receiver.stop()                # request graceful shutdown
        >>> receiver.join()                # wait for the thread to finish
        """
        try:
            while not self._stop_flag:
                if self.socket.poll(100, zmq.POLLIN) == 0:
                    continue
                request = self.socket.recv_json()
                if request["event"] != RPCEvents.EMIT_SIGNAL:
                    logger.error(f"Expected event {RPCEvents.EMIT_SIGNAL}, got {request['event']} instead.")
                    continue
                signal = request["signal"]
                args = request["args"]
                local_signal = self.signals.get(signal)
                if local_signal is None:
                    # A server may expose signals this client does not proxy;
                    # unknown topics must not kill the receiver thread (P5).
                    logger.warning(f"Ignoring unknown signal {signal}")
                    continue
                logger.debug(f"Emitting signal {signal} with args {args}")
                try:
                    local_signal.emit(*args)
                except Exception as exc:
                    logger.error(f"Failed to emit signal {signal}: {exc}")
        finally:
            try:
                self.socket.close(linger=0)
            except Exception:
                try:
                    self.socket.close()
                except Exception:
                    pass
            del self.socket
        logger.debug(f"Stopping signal receiver {self}")

    def stop(self):
        """
        Signal the receiver thread to stop polling and shut down.
        """
        self._stop_flag = True


class RPCClient:
    """
    Abstract base class for RPC clients.

    This class sets up a ZeroMQ `REQ` socket to communicate with an `RPCServer`.
    To use this, create a subclass that inherits from both a target interface
    and this class, and decorate it with `@RPCClient.register_interface`.

    Construction never contacts the server: the first call performs the
    inventory/signal handshake (lazy boot), so a client can outlive a server
    restart. All socket work is serialized under :attr:`_lock` and performed
    through the :attr:`_state` state machine.

    Attributes
    ----------
    context : zmq.Context
        The ZeroMQ context used for creating sockets and managing connections.
    url : str
        The full URL (e.g., ``tcp://127.0.0.1:5555``) of the target RPC server.
    socket : zmq.Socket
        A ``REQ`` socket connected to ``url`` used for all RPC communication.
    _state : ClientState
        Current state of the request/response state machine.
    _timeout : int
        Handshake and request timeout in milliseconds.
    _cleanup_state : dict
        Mutable state read by the finalizer (socket and signal receiver).
    _json_methods : dict[str, int | None]
        Mapping of JSON‑serialisable remote method names to their timeout values
        (in milliseconds). Populated from the server inventory.
    _buffer_methods : dict[str, int | None]
        Mapping of buffer‑based remote method names to their timeout values.
        Populated from the server inventory.
    _signals : dict[str, RPCSignal]
        Signals discovered from the server inventory; keys are signal names and
        values are the corresponding ``RPCSignal`` instances bound to this client.
    _properties : list
        List of property names exposed by the server.
    name : str
        The designated name of the connected RPC server (provided by the server
        during inventory exchange).
    own_address : str
        The local IP address of the client (retrieved from the server inventory).
    peer_address : str
        The IP address of the connected RPC server (retrieved from the server inventory).
    _signal_receiver : RPCSignalReceiver | None
        Background thread that receives and dispatches signals from the server.
        ``None`` if the server does not expose any signals.
    """

    def __init__(self, context: zmq.Context, url: str, timeout=1000):
        """
        Initialize a new RPCClient.

        Parameters
        ----------
        context : zmq.Context
            The ZeroMQ context used for networking.
        url : str
            The URL of the target RPC server to connect to.
        timeout : int, optional
            Handshake and request timeout in milliseconds. Defaults to 1000.

        Notes
        -----
        No request is sent here. The inventory and signal subscription are
        fetched on first use by :meth:`_ensure_ready`, which makes a client
        constructible before its server is running.
        """
        super().__init__()
        self.context: zmq.Context = context
        self.url: str = url
        self._timeout = timeout
        self.socket: zmq.Socket = context.socket(zmq.REQ)
        self.socket.setsockopt(zmq.LINGER, 0)
        self.socket.connect(self.url)
        self._lock: RLock = RLock()
        self._state = ClientState.DISCONNECTED
        if not hasattr(self, "_interface"):
            self._interface = "RPCClient"

        # Inventory fields are populated by the lazy handshake.
        self._json_methods: dict[str, int | None] = {}
        self._buffer_methods: dict[str, int | None] = {}
        self._properties: list = []
        self._signals: dict[str, RPCSignal] = {}
        self.name: str = ""
        self.own_address: str = ""
        self.peer_address: str = ""
        self._signal_receiver: RPCSignalReceiver | None = None
        self._signal_port: int | None = None

        # Replacing class attribute signals with instance signals.
        for base in self.__class__.__bases__:
            for key, value in base.__dict__.items():
                if isinstance(value, RPCSignal):
                    setattr(self, key, copy.deepcopy(value))

        # The finalizer reads mutable state so sockets/receivers created by a
        # later handshake are cleaned up too.
        self._cleanup_state = {"socket": self.socket, "signal_receiver": None}

        def _finalizer(state):
            sock = state["socket"]
            try:
                sock.close(linger=0)
            except Exception:
                try:
                    sock.close()
                except Exception:
                    pass
            receiver = state["signal_receiver"]
            if receiver:
                receiver.stop()
                receiver.join(2)
            logger.debug("Client finalized")

        finalize(self, _finalizer, self._cleanup_state)

    @classmethod
    def register_interface(cls, interface: type):
        """
        Class decorator to bind an interface to an RPCClient subclass.

        This decorator inspects the provided `interface` and dynamically
        proxies its methods and properties so that calls are forwarded
        over the network to the RPC server.

        Parameters
        ----------
        interface : type
            The interface class defining the methods and properties to proxy.

        Returns
        -------
        callable
            A class decorator that applies the proxy logic.

        Raises
        ------
        RuntimeError
            If the decorated class does not inherit from both `interface`
            and `RPCClient`.
        """

        def _decorator(target_cls: type):
            if interface not in target_cls.__bases__ or cls not in target_cls.__bases__:
                raise RuntimeError(f"{target_cls} must inherit from {interface} and {cls}.")
            for key, val in interface.__dict__.items():
                if inspect.isfunction(val) and not (key.startswith("__") and key.endswith("__")):
                    logger.debug(f"registering method {key} in {target_cls}")
                    func = decorate(val, cls._method_proxy)
                    func.__isabstractmethod__ = False  # Counts as en actual implementation
                    setattr(target_cls, key, func)
                elif isinstance(val, RPCSignal):
                    pass  # nothing to do at this stage
                elif isinstance(val, RPCProperty):
                    fget = wraps(val.fget)(partial(cls._property_getter_proxy, property_name=key))
                    fset = wraps(val.fset)(partial(cls._property_setter_proxy, property_name=key))
                    prop = RPCProperty(fget=fget, fset=fset, fdel=val.fdel, doc=val.__doc__, notify=val._notifier)
                    setattr(target_cls, key, prop)
            # abstract methods have been implemented
            target_cls.__abstractmethods__ = frozenset()
            target_cls._interface = interface.__name__
            return target_cls

        return _decorator

    @deal.ensure(lambda self, result: self._state == ClientState.IDLE)
    def _ensure_ready(self):
        """Handshake with the server on first use, or after a reset.

        Caller must hold :attr:`_lock`. A successful handshake leaves the
        client ``IDLE``: inventory loaded and signal receiver started (P4/P5).
        A failed handshake returns the client to ``DISCONNECTED`` so the next
        call retries instead of reusing a poisoned REQ socket.
        """
        if self._state != ClientState.DISCONNECTED:
            return
        self._state = ClientState.RECONNECTING
        try:
            logger.debug("--> Getting Inventory")
            reply = self._exchange({"event": RPCEvents.GET_INVENTORY}, self._timeout, False)
            self._json_methods = reply["json_methods"]
            self._buffer_methods = reply["buffer_methods"]
            self._signals = {sig: getattr(self, sig) for sig in reply["signals"] if hasattr(self, sig)}
            self._properties = reply["properties"]
            self.name = reply["name"]
            self.own_address = reply.get("own_address", "")
            self.peer_address = reply.get("peer_address", "")
            self._signal_port = reply["signal_port"]
            self._start_signal_receiver(self._signal_port)
            logger.debug("<-- Inventory Received")
            self._state = ClientState.IDLE
        except Exception:
            self._state = ClientState.DISCONNECTED
            raise

    @deal.ensure(_cleanup_state_matches)
    def _start_signal_receiver(self, signal_port: int):
        """Start the SUB receiver at the port advertised in the inventory.

        The server binds its PUB socket once, so the port comes with the
        inventory and no second INIT_SIGNALS_HANDLING round trip is needed.
        An existing receiver is stopped first, making this safe on reconnect.
        """
        if self._signal_receiver is not None:
            self._signal_receiver.stop()
            self._signal_receiver.join(2)
            self._signal_receiver = None
        if not self._signals:
            return
        proto, addr, _ = url_parser.search(self.url).groups()
        receiver = RPCSignalReceiver(
            context=self.context,
            url=f"{proto}://{addr}:{signal_port}",
            signals=self._signals,
        )
        receiver.daemon = True
        receiver.start()
        self._signal_receiver = receiver
        self._cleanup_state["signal_receiver"] = receiver

    @deal.pre(_may_send, exception=RPCStateError)
    @deal.pre(_lock_held)
    @deal.ensure(_still_sendable)
    def _exchange(self, package: dict, timeout: int | None, multipart: bool):
        """Send one request and return its correlated reply.

        Parameters
        ----------
        package : dict
            Request event and payload; a fresh ``request_id`` is added.
        timeout : int or None
            Maximum wait in milliseconds; ``None`` waits indefinitely.
        multipart : bool
            When True return raw reply frames (buffer method), else JSON.

        Returns
        -------
        dict or list[zmq.Frame]
            The reply whose ``request_id`` matches the outstanding request.

        Raises
        ------
        RPCStateError
            If called outside IDLE/RECONNECTING (the send guard).
        TimeoutError
            If no matching reply arrives before ``timeout``; the socket is
            reset so the next request starts from a clean REQ state.

        Notes
        -----
        Caller holds :attr:`_lock`. Replies carrying any other id are stale
        (e.g. from a server that died mid-request) and are discarded, never
        mis-attributed to this call. State is restored in ``finally`` so a
        failed exchange cannot strand the client in ``WAITING_REPLY``.
        """
        request_id = uuid4().hex
        package = dict(package, request_id=request_id)
        previous = self._state
        self._state = ClientState.WAITING_REPLY
        try:
            if self.socket.poll(timeout=1000, flags=zmq.POLLOUT) == 0:
                raise TimeoutError(f"Proxy of {self._interface} at {self.url} did not respond")
            self.socket.send_json(package, flags=zmq.NOBLOCK)
            deadline = None if timeout is None else time.monotonic() + max(1, timeout) / 1000
            while True:
                remaining = 1000 if deadline is None else max(1, int((deadline - time.monotonic()) * 1000))
                if self.socket.poll(timeout=remaining, flags=zmq.POLLIN) == 0:
                    raise TimeoutError(f"Proxy of {self._interface} at {self.url} did not respond")
                if multipart:
                    frames = self.socket.recv_multipart(copy=False)
                    reply_id = json.loads(frames[0].bytes).get("request_id")
                else:
                    reply = self.socket.recv_json()
                    reply_id = reply.get("request_id")
                if reply_id not in (None, request_id):
                    logger.warning(f"Discarding stale reply {reply_id} for request {request_id}")
                    continue
                return frames if multipart else reply
        except (TimeoutError, zmq.ZMQError):
            self._reset_socket()
            raise
        finally:
            self._state = previous

    @deal.ensure(lambda self, result: self._state == ClientState.IDLE)
    def _reconnect(self):
        """Reset the socket and redo the handshake after a transport failure.

        Caller holds :attr:`_lock`. This is the single transparent retry: the
        caller re-sends its request once against the freshly handshaken peer.
        """
        logger.warning(f"Reconnecting to {self.url}")
        self._reset_socket()
        self._state = ClientState.DISCONNECTED
        self._ensure_ready()

    @staticmethod
    def _method_proxy(func: Callable, self, *args, **kwargs) -> Any:
        params = {
            "args": args,
            "kwargs": kwargs,
        }
        method = func.__name__
        success, res = self.execute(method, params)
        if success:
            return res
        else:
            err, trace = res
            logger.error(f"Failed to execute {method} on remote due to {err}")
            if logger.level == logging.DEBUG:
                RPCClient._print_traceback_from_remote(trace)
            return NoResult(err, trace)

    @staticmethod
    def _print_traceback_from_remote(trace: str):
        print("Traceback from remote --->", file=sys.stderr)
        print(trace, file=sys.stderr, end="")
        print("<------------", file=sys.stderr)

    def _request(self, package: dict, timeout: int | None, multipart: bool, retry: bool = True):
        """Run one request with lazy handshake and a single reconnect retry.

        Parameters
        ----------
        package : dict
            Request fields (event, method/property/value).
        timeout : int or None
            Maximum reply wait in milliseconds.
        multipart : bool
            Whether the reply is a buffer/multipart message.
        retry : bool, optional
            Internal flag; the retry attempt passes ``False``.

        Returns
        -------
        dict or list[zmq.Frame]
            The correlated reply from the server.

        Raises
        ------
        TimeoutError
            If both the first attempt and the post-reconnect retry fail.

        Notes
        -----
        A transport failure (timeout or ZMQ error) resets the socket,
        re-handshakes and re-sends the request once. A server-reported
        method timeout is a normal reply and is handled by the caller, never
        retried here.
        """
        with self._lock:
            try:
                self._ensure_ready()
                reply = self._exchange(package, timeout, multipart)
                if isinstance(reply, dict):
                    port = reply.get("signal_port")
                    if port is not None and port != self._signal_port:
                        # A clean server restart may not produce a transport
                        # error, so detect the new PUB endpoint from the reply
                        # and re-subscribe instead of silently losing signals.
                        logger.info(f"Server signal port changed to {port}; restarting receiver")
                        self._signal_port = port
                        self._start_signal_receiver(port)
                return reply
            except (TimeoutError, zmq.ZMQError) as exc:
                if not retry:
                    raise
                logger.warning(f"Request to {self.url} failed ({exc}); reconnecting and retrying once")
                self._reconnect()
                return self._request(package, timeout, multipart, retry=False)

    def _property_getter_proxy(self, property_name: str) -> Any:
        """Fetch a property value from the remote server.

        Notes
        -----
        Uses the same correlated, reconnect-aware request path as
        :meth:`execute`; a timeout now resets the socket instead of leaving
        the REQ state machine poisoned for every later call (P2).
        """
        package = {
            "event": RPCEvents.PROPERTY_GET,
            "property": property_name
        }
        logger.debug(f"getting property {property_name}")
        reply = self._request(package, PROPERTY_TIMEOUT_MS, False)
        if reply["success"]:
            return reply["value"]
        err, traceback_ = reply["error"], reply.get("traceback", "")
        logger.error(f"Failed to get property {property_name} on remote due to {err}")
        if logger.level == logging.DEBUG:
            RPCClient._print_traceback_from_remote(traceback_)
        return NoResult(err, traceback_)

    def _property_setter_proxy(self, value: Any, property_name: str) -> None:
        """Set a property value on the remote server.

        Notes
        -----
        See :meth:`_property_getter_proxy`: property calls share the same
        state machine and retry behaviour as method calls.
        """
        package = {
            "event": RPCEvents.PROPERTY_SET,
            "property": property_name,
            "value": value
        }
        logger.debug(f"setting property {property_name} to {value}")
        reply = self._request(package, PROPERTY_TIMEOUT_MS, False)
        if not reply["success"]:
            err, traceback_ = reply["error"], reply.get("traceback", "")
            logger.error(f"Failed to set property {property_name} on remote due to {err}")
            if logger.level == logging.DEBUG:
                RPCClient._print_traceback_from_remote(traceback_)

    def execute(self, method_name: str, params: dict) -> tuple[bool, object]:
        """
        Execute a remote method on the RPC server.

        Parameters
        ----------
        method_name : str
            The name of the method to execute.
        params : dict
            A dictionary containing the `args` and `kwargs` for the method.

        Returns
        -------
        tuple
            A 2-tuple `(success, result)`. If `success` is True, `result`
            contains the return value of the method. If False, `result`
            is a tuple containing the `(error_message, traceback)`.

        Raises
        ------
        TimeoutError
            If the transport fails twice, or the server reports that the
            method exceeded its registered timeout.

        Notes
        -----
        The full request/response cycle runs under :attr:`_lock` so calls
        from multiple threads are serialized on the single shared REQ socket.
        ZMQ REQ sockets are not thread-safe: concurrent send/receive
        interleaving corrupts the socket state machine and surfaces as a
        `POLLOUT`/`POLLIN` timeout even when the server is healthy.

        The first call also performs the inventory/signal handshake. A small
        grace margin is added to the registered per-method timeout so the
        server's explicit timeout reply wins the race over the client poll.
        """
        with self._lock:
            self._ensure_ready()
            multipart = method_name in self._buffer_methods
            registry = self._buffer_methods if multipart else self._json_methods
            timeout = registry.get(method_name, self._timeout)
            wait = None if timeout is None else timeout + CLIENT_TIMEOUT_GRACE_MS
        package = {
            "event": RPCEvents.METHOD_CALL,
            "method": method_name,
            "params": params,
        }
        logger.debug(f"Executing {package}")
        reply = self._request(package, wait, multipart)
        if multipart:
            info = json.loads(reply[0].bytes)
            if info.get("timeout"):
                raise TimeoutError(info.get("error", "Method timed out"))
            if "error" in info:
                return False, (info["error"], info.get("traceback", ""))
            return True, (reply[1].buffer, info)
        if reply.get("timeout"):
            raise TimeoutError(reply.get("error", "Method timed out"))
        if reply["success"]:
            return True, reply["result"]
        return False, (reply["error"], reply.get("traceback", ""))

    @deal.ensure(_cleanup_state_matches)
    def _reset_socket(self):
        """Reset REQ socket after timeout to avoid REQ/REP desync."""
        try:
            self.socket.setsockopt(zmq.LINGER, 0)
        except Exception:
            pass
        try:
            self.socket.close(linger=0)
        except Exception:
            try:
                self.socket.close()
            except Exception:
                pass
        try:
            self.socket = self.context.socket(zmq.REQ)
            self.socket.setsockopt(zmq.LINGER, 0)
            self.socket.connect(self.url)
            self._cleanup_state["socket"] = self.socket
        except Exception as e:
            logger.error(f"Failed to reset socket: {e}")

    def stop_server(self):
        """
        Request the connected RPC server to shut down.

        Sends a `STOP_SERVER` event to the remote server and logs the reply.
        If this client never handshook, there is nothing to stop.

        Notes
        -----
        Serialized under :attr:`_lock` for the same reason as
        :meth:`execute`: it touches the shared REQ socket and must not
        interleave with concurrent requests from other threads. A dead server
        is treated as already stopped rather than as an error.
        """
        logger.info(f"Stopping server {self.url}")
        with self._lock:
            if self._state == ClientState.DISCONNECTED:
                logger.info(f"Server {self.url} was never contacted; nothing to stop")
                return
            try:
                reply = self._exchange({"event": RPCEvents.STOP_SERVER}, 1000, False)
            except (TimeoutError, zmq.ZMQError):
                logger.info(f"Server {self.url} could not be joined (might already be dead)")
                return
        logger.debug(f"Got stop reply {reply}")


class RPCServer:
    """
    RPCServer to use in combination with RPCClient.

    The server holds the concrete implementation of an interface that is made available on the network.
    To create an RPCServer create a class inheriting from an interface and RPCServer. Callable
    methods must be decorated using `RPCServer.register_method_buffer` or `RPCServer.register_method_json`.
    The server is also capable of sending signals defined by the RPCSignal class and proxying properties
    defined with RPCProperty.

    Attributes
    ----------
    context: zmq.Context
        ZMQ context used to make the various sockets necessary for communicating with the client.
    url: str
        The base URL where the RPCServer is opened.
        The url should include the port in the form ``tcp://<ip>:<port>``.
    alive_timeout : int
        Timeout (in seconds) used for ``alive`` checks against the device
        registry. An unreachable registry is logged but never stops the
        server; a registry restart is handled by re-registering (L1).
    uuid : str | None
        Unique identifier provided by the registry.  ``None`` until the server
        is registered.
    name: str
        Name of the RPCServer assigned by the device registry after successful registration.
    registry_addr : str
        URL of the device registry to which the server is registered.
        Empty string if the server has not been registered.
    peer_addr : str | None
        IP address of the connected client once a peer discovery request has
        been processed.
    _unreachable_counter : int
        Counter of consecutive failed ``alive`` checks against the registry.
        It is diagnostic only: blips must not stop the server (L1).
    _json_methods : dict[str, Callable]
        Mapping of method names to the underlying callables that are exposed as
        JSON‑based RPC procedures.
    _buffer_methods : dict[str, Callable]
        Mapping of method names to the underlying callables that are exposed as
        buffer‑based RPC procedures.
    _rpc_properties : dict[str, RPCProperty]
        RPC properties discovered on the class.
    _signals : dict[str, RPCSignal]
        Signal objects discovered on the class.
    _socket : zmq.Socket[zmq.REP]
        REP socket bound to ``url`` (or to a randomly chosen port when ``url`` does not
        specify one) that receives incoming RPC requests.
    port : int
        The TCP port selected by :meth:`_bind_socket`. If the ``url`` does not
        contain an explicit port, a random one in the range 10000-12000 is
        chosen.
    _signal_socket : zmq.Socket[zmq.PUB] | None
        Socket used for publishing signal notifications to clients; bound once
        at construction so its port can be advertised in the inventory.
    _stop : bool
        Flag controlling the termination of :meth:`serve_forever`.
    _dead : bool
        Indicates whether the server has already been shut down.
    """
    def __init__(self, context: zmq.Context, url: str, alive_timeout: int = 60):
        """
        Initialize a new RPCServer.

        Parameters
        ----------
        context: zmq.Context
            ZMQ context used to make the various sockets necessary for communicating with the client.
        url: str
            Url where the RPCServer should listen. It should be of the form "tcp://<ip>" where ip is one
            of the local network interface ip which must be accessible from the client.
        alive_timeout: int, optional
            Time in seconds after which the device_registry will consider this service dead or unreachable.
        """
        super().__init__()

        self._type = None
        self.context: zmq.Context = context
        self.url: str = url
        self.alive_timeout = alive_timeout
        self.uuid: str | None = None
        self.name = ""
        self.registry_addr = ""
        self.peer_addr: str | None = None
        self._unreachable_counter = 0

        # Containers for RPC members
        self._json_methods: dict[str, Callable] = {}
        self._buffer_methods: dict[str, Callable] = {}
        self._rpc_properties: dict[str, property] = {}
        self._signals: dict[str, RPCSignal] = {}

        # Initialize internals
        self._initialize_rpc_members()
        self._socket, self.port = self._bind_socket(url)
        self._signal_socket: zmq.Socket[zmq.PUB] | None = None
        self._signal_port: int | None = None
        self._stop = False

        self._setup_lifecycle_cleanup()
        self._bind_signal_socket()
        self._dead = False

    def _initialize_rpc_members(self):
        """Scans class and bases for Signals, Properties, and RPC methods."""
        # 1. Inherit signals from base classes (instance-specific copy)
        for base in self.__class__.__bases__:
            for key, value in base.__dict__.items():
                if isinstance(value, RPCSignal):
                    setattr(self, key, copy.deepcopy(value))
                    self._signals[key] = getattr(self, key)

        # 2. Register members defined in this class
        for key, val in self.__class__.__dict__.items():
            if inspect.isfunction(val) and hasattr(val, "_is_json_method") and val._is_json_method:
                self._json_methods[key] = val
            elif inspect.isfunction(val) and hasattr(val, "_is_buffer_method") and val._is_buffer_method:
                self._buffer_methods[key] = val
            elif isinstance(val, RPCProperty):
                self._rpc_properties[key] = val
            elif isinstance(val, RPCSignal):
                # replacing class attribute signal with instance specific copy
                setattr(self, key, copy.deepcopy(val))
                self._signals[key] = getattr(self, key)

    def _bind_socket(self, url: str) -> tuple[zmq.Socket, int]:
        """Creates and binds the ZMQ REP socket."""
        socket: zmq.Socket[zmq.REP] = self.context.socket(zmq.REP)
        socket.setsockopt(zmq.LINGER, 0)
        _, ip_addr, port_str = url_parser.match(url).groups()

        if port_str:
            port = int(port_str)
            try:
                socket.bind(url)
            except ZMQBindError:
                logger.error(f"Failed to bind to {url}")
                raise
        else:
            port = socket.bind_to_random_port(url, 10000, 12000)

        logger.debug(f"RPCServer of type {type(self)} bound to {ip_addr} on port {port}")
        return socket, port

    def _bind_signal_socket(self):
        """Bind the PUB socket once and connect the signal forwarders.

        Binding here (rather than on the first INIT_SIGNALS_HANDLING request)
        lets :meth:`_handle_get_inventory` advertise ``signal_port``, so a
        reconnecting client needs only one handshake round trip and the PUB
        endpoint never moves underneath an existing subscriber.
        """
        if self._signal_socket is not None:
            return
        self._signal_socket = self.context.socket(zmq.PUB)
        self._signal_socket.setsockopt(zmq.LINGER, 0)
        protocol, addr, _ = url_parser.search(self.url).groups()
        self._signal_port = self._signal_socket.bind_to_random_port(f"{protocol}://{addr}")
        self._cleanup_state["signal_socket"] = self._signal_socket

        weak_send_signal = WeakMethod(self._send_signal)
        for sig_name, sig in self._signals.items():
            sig.connect(
                lambda *args, _sig_name=sig_name, **kwargs: weak_send_signal()(_sig_name, *args, **kwargs)
            )

    def _setup_lifecycle_cleanup(self):
        """Configures weakref finalizer to handle cleanup without capturing 'self'."""
        self._cleanup_state = {
            "uuid": None,
            "registry_addr": "",
            "context": self.context,
            "socket": self._socket,
            "signal_socket": None
        }

        def _server_finalizer(state, signals):
            # This function does not capture 'self'
            for signal in signals.values():
                signal.disconnect()
            if state["uuid"] and state["registry_addr"]:
                unregister_device(state["context"], state["uuid"], state["registry_addr"])
                logger.info("Device unregistered successfully")
            state["socket"].close()
            if state["signal_socket"]:
                state["signal_socket"].close()
            logger.info("Server deleted")

        finalize(self, _server_finalizer, self._cleanup_state, self._signals)

    @deal.ensure(_registration_consistent)
    def register_to_registry(self, type_: str, name: str, registry_url: str, overwrite=True) -> str:
        """
        Register this RPCServer to the registry at `registry_address` as a device of type `type_` and name `name`.

        Note: The name not be accepted as is and may be modified by the registry to avoid duplicate. This method
        returns the accepted name of this device.

        Parameters
        ----------
        type_: str
            Name of the device type.
        name: str
            Proposed name of the device.
        registry_url: str
            Url of the device registry. Must have the form "tcp://<ip>:<port>" if the registry uses tcp
        overwrite: bool, optional
            Wether or not this device should take preference for the use of this name and overwrite other
            conflicting devices.

        Returns
        -------
        str
            Name of this device as accepted by the registry.
        """
        logger.debug(f"Register device {name} of type {type_} to {registry_url}")
        self._type = type_
        self.name, self.uuid = register_device(
            self.context, type_,
            f"{self.url}:{self.port}",
            name, registry_url,
            overwrite=overwrite,
        )
        if not self.name:
            logger.warning(f"Failed to register device {name} of type {type_} as {registry_url}")
        self.registry_addr = registry_url if self.name else ""

        # Update cleanup state so finalizer knows what to unregister
        self._cleanup_state["uuid"] = self.uuid
        self._cleanup_state["registry_addr"] = self.registry_addr

        logger.info(f"Successfully registered device {name} of type {type_} to {registry_url}")

        return self.name

    @staticmethod
    def register_method_json(timeout: int | None = 10000):
        """
        Registers this method as remote callable procedure which will transmit its output via json.

        It is advised to only send basic types and containers as output (int, float, str, bool, list, tuple, dict, ...)
        Arguments are also serialized via json.

        Parameters
        ----------
        timeout: int | None
            Specifies how much time in ms a client is expected to wait for the method to finish. If None, waits indefinitely.

        Returns
        -------
        Callable[Callable[..., Any], Callable[..., Any]]

        """
        if inspect.isfunction(timeout):
            timeout._is_json_method = True
            timeout._timeout = 10000
            return timeout

        def _decorator(method: Callable[..., Any]):
            method._is_json_method = True
            method._timeout = timeout
            return method

        return _decorator

    @staticmethod
    def register_method_buffer(timeout: int | None = 10000):
        """
        Registers this method as remote callable procedure which will transmit its output as a buffer-like object
        as well as a buffer_info dictionary.

        `method` may take any input which will be serialized via json and must output a 2-tuple:
        (memoryview or bytes, dict).


        Parameters
        ----------
        timeout: int | None
            Specifies how much time in ms a client is expected to wait for the method to finish. If None, waits indefinitely.

        Returns
        -------
        decorator: Callable[Callable[..., tuple[memoryview|bytes, dict]], Callable[..., tuple[memoryview|bytes, dict]]]

        """
        if inspect.isfunction(timeout):
            timeout._is_buffer_method = True
            timeout._timeout = 10000
            return timeout

        def _decorator(method: Callable[..., tuple[memoryview | bytes, dict]]):
            method._is_buffer_method = True
            method._timeout = timeout
            return method

        return _decorator

    def _send_signal(self, signal_name: str, *args):
        if not self._signal_socket:
            logger.error("Signal socket not initialized")
            raise RuntimeError("Signal socket not initialized")
        # Validate that we send a signal with arguments matching the expected types
        signal: RPCSignal = getattr(self, signal_name)
        signal.validate_args(*args)
        logger.debug(f"sending signal {signal_name} with args {args}")
        self._signal_socket.send_json({
            "event": RPCEvents.EMIT_SIGNAL,
            "signal": signal_name,
            "args": args,
            "blocking": False,
        })

    def _exec_json(self, method: Callable, params: dict) -> dict:
        args = params["args"]
        kwargs = params["kwargs"]
        try:
            result = method(*args, **kwargs)
        except Exception as e:
            logger.error(f"Failed to execute {method} due to {e}")
            traceback_str = traceback.format_exc(limit=10)
            print(traceback_str, file=sys.stderr)
            print(e, file=sys.stderr)
            return {"success": False, "error": str(e), "traceback": traceback_str}
        else:
            return {"success": True, "result": result}

    def _exec_buffer(self, method: Callable, params: dict) -> list[bytes]:
        args = params["args"]
        kwargs = params["kwargs"]
        try:
            buffer, buffer_info = method(*args, **kwargs)
        except Exception as e:
            logger.error(f"Failed to execute {method} due to {e}")
            traceback_str = traceback.format_exc(limit=10)
            print(traceback_str, file=sys.stderr)
            print(e, file=sys.stderr)
            return [json.dumps({"success": False, "error": str(e), "traceback": traceback_str}).encode("utf-8")]
        else:
            return [json.dumps(buffer_info).encode("utf-8"), buffer]

    @deal.pre(_valid_timeout)
    def _invoke(self, method: Callable, params: dict, timeout_ms: int | None, multipart: bool):
        """Call a registered method, enforcing its registered timeout (L2).

        Parameters
        ----------
        method : Callable
            Bound RPC method implementation.
        params : dict
            ``args``/``kwargs`` mapping from the request.
        timeout_ms : int or None
            Maximum time to wait for the method; ``None`` calls it inline.
        multipart : bool
            Whether the method returns a buffer reply.

        Returns
        -------
        dict or list[bytes]
            JSON reply or multipart frames, including an explicit timeout
            error reply when the deadline expires.

        Notes
        -----
        A worker thread keeps a hung method from stalling the serve loop, so
        the watchdog keeps being fed and other requests can still be served.
        Python cannot kill a thread: a genuinely hung worker is left as a
        daemon, and systemd's watchdog remains the last resort for that case.
        """
        if timeout_ms is None:
            return self._exec_buffer(method, params) if multipart else self._exec_json(method, params)

        result: Queue = Queue(maxsize=1)

        def worker():
            try:
                reply = self._exec_buffer(method, params) if multipart else self._exec_json(method, params)
                result.put((reply, None))
            except Exception as exc:
                result.put((None, exc))

        thread = Thread(target=worker, daemon=True, name=f"rpc-{method.__name__}")
        thread.start()
        try:
            reply, error = result.get(timeout=timeout_ms / 1000)
        except Empty:
            err = f"Method {method.__name__} timed out after {timeout_ms}ms"
            logger.warning(err)
            if multipart:
                return [json.dumps({"success": False, "error": err, "traceback": "", "timeout": True}).encode("utf-8")]
            return {"success": False, "error": err, "traceback": "", "timeout": True}
        if error is not None:
            return self._make_error_reply(error, method.__name__)
        return reply

    @deal.ensure(_one_reply_sent)
    def _dispatch(self, request: dict) -> int:
        """Dispatch one request and send exactly one reply.

        Parameters
        ----------
        request : dict
            Parsed request, including an optional ``request_id`` to echo.

        Returns
        -------
        int
            Number of replies sent; the postcondition requires exactly one.

        Notes
        -----
        Unknown events and handler errors get an explicit error reply, so a
        client is never left waiting for a reply that will not arrive (the
        wire contract). A broken peer that disappeared before the reply is
        logged rather than propagated into the serve loop.
        """
        event = request.get("event")
        request_id = request.get("request_id")
        replied = 0
        try:
            t0 = time.monotonic()
            match event:
                case RPCEvents.GET_INVENTORY:
                    self._send_reply(self._handle_get_inventory(), request_id=request_id)
                    replied = 1
                case RPCEvents.INIT_SIGNALS_HANDLING:
                    self._send_reply(self._handle_init_signal_handling(request), request_id=request_id)
                    replied = 1
                case RPCEvents.METHOD_CALL:
                    reply, use_multipart = self._handle_method_call(request)
                    self._send_reply(reply, use_multipart, request_id=request_id)
                    replied = 1
                case RPCEvents.PROPERTY_GET:
                    self._send_reply(self._handle_property_get(request), request_id=request_id)
                    replied = 1
                case RPCEvents.PROPERTY_SET:
                    self._send_reply(self._handle_property_set(request), request_id=request_id)
                    replied = 1
                case RPCEvents.STOP_SERVER:
                    self._send_reply({"success": True}, request_id=request_id)
                    replied = 1
                    self._stop = True
                case _:
                    logger.warning(f"Unknown event type: {event}")
                    self._send_reply(
                        {"success": False, "error": f"Unsupported event {event}", "traceback": ""},
                        request_id=request_id,
                    )
                    replied = 1
            logger.debug(f"Event {event} treated in {time.monotonic() - t0}s")
        except Exception as exc:
            logger.error(f"Unexpected error while handling {event}: {exc}")
            if replied == 0:
                try:
                    self._send_reply(self._make_error_reply(exc, str(event)), request_id=request_id)
                except zmq.ZMQError:
                    logger.warning("Client gone before the error reply could be sent")
                replied = 1
        return replied

    @deal.ensure(_registration_consistent)
    def stop_server(self):
        """
        Stop the server and unregister the device if it has been registered.

        The method sets the internal stop flag, optionally calls
        :func:`unregister_device` to remove the device from a remote registry,
        clears the identifying attributes (``name``, ``uuid``, ``registry_addr``),
        and resets the corresponding entries in ``_cleanup_state`` to ``None``.
        This prevents a second unregister attempt during cleanup.

        Raises
        ------
        Exception
            Propagates any exception raised by :func:`unregister_device`, e.g.
            network errors or authentication failures.

        Notes
        -----
        * The device is only unregistered when all three attributes
          ``self.name``, ``self.registry_addr`` and ``self.uuid`` evaluate to
          ``True``. If any of them is falsy, the function simply sets the
          stop flag and returns.
        * ``self._cleanup_state`` is updated after a successful unregister to
          avoid duplicate cleanup actions later in the object's lifecycle.

        See Also
        --------
        unregister_device : Function that removes a device from the registry.
        """
        self._stop = True
        if self.name and self.registry_addr and self.uuid:
            unregister_device(self.context, self.uuid, self.registry_addr)
            self.name = ""
            self.uuid = ""
            self.registry_addr = ""

            # Clear cleanup state to avoid double unregister
            self._cleanup_state["uuid"] = None
            self._cleanup_state["registry_addr"] = None

            logger.info("Device unregistered successfully")

    def serve_forever(self):
        """
        Serve the RPC server indefinitely, handling incoming requests until a stop signal is
        received.

        The method enters a loop that repeatedly notifies the watchdog, checks the server's
        liveness, waits for a request, and dispatches the request through
        :meth:`_dispatch`. Supported events include inventory retrieval,
        signal handling initialization, method invocation, property access,
        and server shutdown. Upon a ``STOP_SERVER`` event the loop terminates,
        sockets are closed, and a log entry is written.

        Returns
        -------
        None
            The server runs until it is stopped; no value is returned.

        Notes
        -----
        * ``_stop`` controls loop termination and is set only by ``STOP_SERVER``
          or by :meth:`stop_server`. A registry blip no longer stops the loop
          (L1); a timed-out method no longer stalls the watchdog feed (L2).
        * ``_socket`` and ``_signal_socket`` are closed during cleanup; if either
          attribute is ``None`` the corresponding ``close`` call is skipped.
        * ``notify_watchdog`` and ``_alive_check`` are called on every iteration;
          the latter re-registers after a registry restart but never exits.
        * A malformed request or a broken peer is logged and skipped rather than
          aborting the loop.

        See Also
        --------
        RPCEvents : Enum defining the possible request events.
        _handle_find_peer_address, _handle_get_inventory, _handle_init_signal_handling,
        _handle_method_call, _handle_property_get, _handle_property_set :
            Private helper methods that implement the handling logic for each event type.
        """
        if self._dead:
            logger.error("RPCServer is in dead state. A new instance must be created.")
            raise RuntimeError("RPCServer is in dead state. A new instance must be created.")
        self._stop = False
        while not self._stop:
            notify_watchdog()
            self._alive_check()  # L1: re-register on recovery, never self-destruct on blips
            request = self._wait_for_request()
            if not request:
                continue
            try:
                logger.debug(f"Received request: {request.get('event')}")
                self._dispatch(request)
            except Exception as exc:
                # A broken request must not kill the loop; the watchdog still
                # needs feeding and the next client must still be served.
                logger.exception(f"Failed to dispatch request: {exc}")

        # cleanup
        if self._socket:
            try:
                self._socket.close(linger=0)
            except Exception:
                try:
                    self._socket.close()
                except Exception:
                    pass
        if self._signal_socket:
            try:
                self._signal_socket.close(linger=0)
            except Exception:
                try:
                    self._signal_socket.close()
                except Exception:
                    pass
        self._dead = True
        logger.info("Server stopped")

    def _handle_property_set(self, request: dict) -> dict:
        """
        Set an attribute on the instance based on a request dictionary.

        Parameters
        ----------
        request
            Mapping containing the keys ``"property"`` and ``"value"``. The
            ``"property"`` entry specifies the name of the attribute to set on
            ``self`` and ``"value"`` is the value to assign.

        Returns
        -------
        dict
            ``{"success": True}`` if the attribute was set successfully, or an
            error reply dictionary generated by :meth:`_make_error_reply` when an
            exception occurs.
        """
        prop_name: str = request["property"]
        val = request["value"]
        logger.debug(f"Setting property {prop_name} to {val}")
        try:
            setattr(self, prop_name, val)
        except Exception as e:
            return self._make_error_reply(e, "set_property")
        else:
            return {"success": True}

    def _handle_property_get(self, request: dict) -> dict:
        """
        Retrieve the value of a named attribute from the instance.

        The function expects ``request`` to contain a ``"property"`` key whose
        value is the name of the attribute to read. It logs the operation, attempts
        to obtain the attribute via :func:`getattr`, and returns a JSON‑serialisable
        response. Any exception raised while accessing the attribute is caught and
        transformed into an error reply using :meth:`_make_error_reply`.

        Parameters
        ----------
        request
            Mapping that must include the key ``"property"`` identifying the
            attribute whose value should be returned.

        Returns
        -------
        dict
            A dictionary with the shape ``{"success": True, "value": <attr>}`` when
            the attribute is successfully retrieved, where ``<attr>`` is the value
            of the requested property. If an exception occurs, the dictionary is
            the result of ``_make_error_reply`` and contains error information.

        Notes
        -----
        * The method never propagates exceptions; all errors are captured and
          reported via the error‑reply structure.
        * The returned dictionary is intended to be JSON‑serialisable.

        See Also
        --------
        _make_error_reply : Helper that formats a standardized error reply for
            failed property accesses.

        Examples
        --------
        >>> class Demo:
        ...     def __init__(self):
        ...         self.answer = 42
        ...     def _make_error_reply(self, exc, op):
        ...         return {"success": False, "error": str(exc), "operation": op}
        ...     _handle_property_get = _handle_property_get
        >>> d = Demo()
        >>> d._handle_property_get({"property": "answer"})
        {'success': True, 'value': 42}
        >>> d._handle_property_get({"property": "missing"})
        {'success': False, 'error': "...'"}  # error reply generated by _make_error_reply
        """
        prop_name: str = request["property"]
        logger.debug(f"Getting property {prop_name}")
        try:
            val = getattr(self, prop_name)
        except Exception as e:
            return self._make_error_reply(e, "get_property")
        else:
            return {"success": True, "value": val}

    def _handle_method_call(self, request: dict) -> tuple[dict | list[bytes], bool]:
        """
        Dispatch a JSON‑RPC request to the appropriate handler.

        The function extracts the ``method`` name and ``params`` from *request*,
        looks up the method in the internal registries and executes it using the
        appropriate execution helper. The return value indicates both the reply
        payload and whether the payload should be sent as a multipart (buffer)
        response.

        Parameters
        ----------
        request : dict
            Mapping that must contain the keys ``"method"`` (a ``str``) and
            ``"params"`` (a ``dict`` mapping ``str`` to ``bytes``). The method name
            determines which registered handler is invoked.

        Returns
        -------
        tuple
            ``(reply, use_buffer)`` where:

            * ``reply`` : ``dict`` or ``list[bytes]``
                If the method is registered as a JSON handler, ``reply`` is a JSON‑
                serialisable ``dict`` produced by :meth:`_exec_json`. If the method
                is a buffer handler, ``reply`` is a ``list`` of ``bytes`` objects
                returned by :meth:`_exec_buffer`.

            * ``use_buffer`` : ``bool``
                ``True`` if the reply should be transmitted as a multipart/buffer
                response, ``False`` for a regular JSON response.

        See Also
        --------
        _invoke : Enforce the registered method timeout (L2).
        _exec_json : Execute a method that returns a JSON‑serialisable payload.
        _exec_buffer : Execute a method that returns raw byte buffers.
        """
        method: str = request["method"]
        params: dict[str, bytes] = request["params"]
        logger.debug(f"Executing {method} with params {params}")
        if method in self._json_methods:
            func = getattr(self, method)
            return self._invoke(func, params, func._timeout, False), False
        elif method in self._buffer_methods:
            func = getattr(self, method)
            return self._invoke(func, params, func._timeout, True), True
        else:
            err = f"Method {method} not implemented"
            logger.error(err)
            return {"success": False, "error": err}, False

    def _handle_init_signal_handling(self, request: dict) -> dict:
        """
        Report the already-bound signal endpoint (kept for compatibility).

        The PUB socket and signal forwarders are set up once by
        :meth:`_bind_signal_socket` at construction, and the port is advertised
        in the inventory. This event still answers legacy clients that ask for
        it explicitly, but it performs no new binding and is safe to repeat.

        Parameters
        ----------
        request
            Unused request mapping; accepted so legacy clients keep working.

        Returns
        -------
        dict
            ``{'success': True, 'signal_port': int}``.
        """
        logger.info("Replying with signal handling port")
        return {"success": True, "signal_port": self._signal_port}

    def _handle_get_inventory(self) -> dict:
        """
        Retrieve a dictionary describing the current RPC inventory.

        Returns
        -------
        dict
            Mapping with the following keys:

            - ``json_methods``: ``dict`` mapping method names to their timeout values.
            - ``buffer_methods``: ``dict`` mapping method names to their timeout values.
            - ``signals``: ``list`` of registered signal names.
            - ``properties``: ``list`` of RPCProperty names.
            - ``name``: ``str`` representing the RPC object's identifier.
            - ``signal_port``: ``int`` PUB port for the client's SUB receiver.
        """
        logger.info("Sending inventory")
        response = {
            "json_methods": {name: func._timeout for name, func in self._json_methods.items()},
            "buffer_methods": {name: func._timeout for name, func in self._buffer_methods.items()},
            "signals": list(self._signals.keys()),
            "properties": list(self._rpc_properties.keys()),
            "name": self.name,
            "signal_port": self._signal_port,
        }
        logger.debug(response)
        return response

    def _wait_for_request(self) -> dict | None:
        if self._socket.poll(2000, zmq.POLLIN) == 0:
            return None
        return self._socket.recv_json()

    def _alive_check(self) -> bool:
        """
        Perform a health check to determine if the service is alive and registered.

        This method sends an alive check request to the registry server. An
        unreachable registry is only logged (a blip must not amplify into a
        restart cycle); a registry that does not know this service triggers a
        re-registration with the existing name and uuid (L1). Identity is
        never wiped here, so the serve loop keeps running and keeps feeding
        the watchdog through registry outages.

        Returns
        -------
        bool
            Always ``True``: liveness of the server no longer depends on the
            registry being reachable. The return value is kept for callers
            that still inspect it.

        Notes
        -----
        ``_unreachable_counter`` is diagnostic only. A long registry outage is
        eventually reconciled by the registry's own prune TTL, not by this
        server stopping itself.
        """
        if self.registry_addr:
            res = send_alive_check(self.context, self.uuid, self.registry_addr, self.alive_timeout)
            if res == AliveCheckState.UNREACHABLE:
                logger.warning("Check Alive failed. Got no response from registry; continuing to serve.")
                self._unreachable_counter += 1
            elif res == AliveCheckState.UNKNOWN:
                logger.warning(f"Registry at {self.registry_addr} does not know this service. Re-registering.")
                self.register_to_registry(self._type, self.name, self.registry_addr, False)
                self._unreachable_counter = 0
            else:
                self._unreachable_counter = 0
        return True

    # --------------------------------------------------------------------- #
    #  Utility - error reporting
    # --------------------------------------------------------------------- #
    @staticmethod
    def _make_error_reply(exc: Exception, context: str) -> dict:
        """
        Generate a structured error reply dictionary for logging and debugging.

        When an exception occurs during execution of a particular operation, this
        helper creates a response containing a failure flag, a string representation
        of the exception, and a truncated traceback. The traceback is limited to the
        most recent ten frames to keep the output concise.

        Parameters
        ----------
        `exc`
            The caught :class:`Exception` instance.
        `context`
            Description of the operation being performed when ``exc`` was raised.

        Returns
        -------
        dict
            Mapping with keys ``success`` (always ``False``), ``error`` containing the
            exception message, and ``traceback`` containing the formatted traceback.

        Notes
        -----
        The function logs the error via the module‑level ``logger`` and prints the
        traceback to ``stderr`` to aid post‑mortem analysis.
        """
        logger.error(f"Failed to execute '{context}' - {exc}")
        tb = traceback.format_exc(limit=10)
        print(tb, file=sys.stderr)
        return {"success": False, "error": str(exc), "traceback": tb}

    def _send_reply(self, msg: dict | list[bytes], multipart=False, request_id: str | None = None) -> None:
        """
        Send a reply message through the internal ZeroMQ socket.

        Parameters
        ----------
        msg
            Message to be transmitted. If ``multipart`` is ``True`` the value
            must be a ``list`` of ``bytes`` objects; otherwise a JSON‑serialisable
            ``dict`` is expected.
        multipart
            When ``True`` use ``send_multipart``; otherwise use ``send_json``.
            Defaults to ``False``.
        request_id : str or None, optional
            Id of the request being answered. When present it is echoed in the
            reply, along with the PUB ``signal_port``, so the client can
            discard stale replies and notice a restarted server's signals.

        Returns
        -------
        None
            No value is returned; the message is sent directly on the socket.

        Raises
        ------
        zmq.ZMQError
            Propagated from the underlying ZeroMQ socket if the send operation
            fails.
        """
        if request_id is not None:
            if multipart:
                info = json.loads(bytes(msg[0]))
                info["request_id"] = request_id
                info["signal_port"] = self._signal_port
                msg = [json.dumps(info).encode("utf-8"), *msg[1:]]
            else:
                msg = dict(msg, request_id=request_id, signal_port=self._signal_port)
        if multipart:
            self._socket.send_multipart(msg, copy=False)
        else:
            self._socket.send_json(msg)
