# RPC Communication

## Overview
RPC or Remote Procedure Call is a communication pattern between a client and a server where the client can access an 
object provided by the server as if it was a local object. In a sense, the client serves as a proxy of an object and 
the server makes the actual object available.

In Plant-Imager3 this communication protocol is implemented in the module `plantimager.commons.RPC` with the main two 
classes `RPCClient` and `RPCServer` as well as other auxiliary classes `RPCSignal`, `RPCProperty`, `RPCSignalReceiver`,
`ClientState` and `RPCStateError`.

 - `RPCServer`: When used as a parent to a class, makes that class available as an RPC object
 - `RPCClient`: Proxy of an RPC object which connects to the `RPCServer` providing said object
 - `RPCSignal`: Declare signals for RPC objects which when emitted server-side are also emitted client-side, calling any connected method
 - `RPCProperty`: Declare python-style properties that are made available to the client
 - `RPCSignalReceiver`: Internal signal receiver client-side in charge of receiving and copying signals from the server
 - `ClientState`: Explicit client request/response state machine (`DISCONNECTED`, `IDLE`, `WAITING_REPLY`, `RECONNECTING`)
 - `RPCStateError`: Raised when a request is attempted from an illegal state

A client is constructed disconnected: the first call handshakes with the server. Every request carries a unique id
that the server echoes; stale replies are discarded. The server and the device registry answer every request exactly
once (enforced by `deal` contracts), and the client retries once after a transport failure.


## Communication diagram

### Class diagram

Class diagram for a typical implementation where we want to make available the class `AbstractDevice`. To that end we
implement `DeviceServer` which inherits from both `AbstractDevice` and `RPCServer` and in which we implement the various
methods defined in the abstract class; `DeviceServer` will serve the implementation.

Client-side we simply declare a class `DeviceClient` inheriting from both `AbstractDevice` and `RPCClient` and which must
be decorated with the classmethod `RPCClient.register_interface()`. Implementation of the abstract methods of `AbstractDevice`
is automatically handled, creating proxy methods which will call the proper methods from `DeviceServer`.

```mermaid
---
title: RPC device class diagram
---
classDiagram
    note for RPCClient "Construction never contacts the server. deal contracts guard _ensure_ready and _exchange."
    note for RPCServer "PUB socket bound at construction. deal ensures one reply per request in _dispatch."
    note for DeviceRegistry "loop survives any single request, callbacks run on a dedicated worker thread"

    RPCServer <|-- DeviceServer
    AbstractDevice <|-- DeviceServer
    AbstractDevice <|-- DeviceClient
    RPCClient <|-- DeviceClient
    RPCClient *-- RPCSignalReceiver
    RPCClient --> ClientState : _state
    RPCClient ..> RPCStateError : raises
    RPCServer ..> DeviceRegistry : register / alive check

    class ClientState {
        <<Enumeration>>
        DISCONNECTED
        IDLE
        WAITING_REPLY
        RECONNECTING
    }
    class RPCStateError {
        <<Exception>>
    }
    class RPCServer {
        +zmq.Context context
        +String url
        +int port
        +String name
        +String registry_addr
        +String peer_addr
        +int alive_timeout
        +int _unreachable_counter
        -zmq.Socket _socket
        -zmq.Socket _signal_socket
        -int _signal_port
        +register_to_registry(type_name, name, registry_url)
        +register_method_json(timeout)$
        +register_method_buffer(timeout)$
        +stop_server()
        +serve_forever()
        -_bind_socket(url)
        -_bind_signal_socket()
        -_setup_lifecycle_cleanup()
        -_dispatch(request)
        -_invoke(method, params, timeout_ms, multipart)
        -_exec_json(method, params)
        -_exec_buffer(method, params)
        -_handle_method_call(request)
        -_handle_init_signal_handling(request)
        -_handle_get_inventory()
        -_alive_check()
        -_send_reply(msg, multipart, request_id)
    }
    class RPCClient {
        +zmq.Context context
        +String url
        +int _timeout
        +zmq.Socket socket
        +ClientState _state
        +RLock _lock
        +int _signal_port
        +dict _cleanup_state
        +String own_address
        +String peer_address
        +String name
        +execute(method_name, params)
        +stop_server()
        +register_interface(interface)$
        -_ensure_ready()
        -_request(package, timeout, multipart, retry)
        -_exchange(package, timeout, multipart)
        -_reconnect()
        -_reset_socket()
        -_start_signal_receiver(signal_port)
        -_method_proxy(func, self, *args, **kwargs)$
        -_property_getter_proxy(property_name)
        -_property_setter_proxy(value, property_name)
    }
    class RPCSignalReceiver {
        +zmq.Context context
        +String url
        +dict[str, RPCSignal] signals
        +zmq.Socket socket
        +bool _stop_flag
        +run()
        +stop()
    }
    class DeviceRegistry {
        +run()
        +stop()
        -Queue _callback_queue
        -Thread _callback_thread
        -_handle_event(socket, event_type, payload)
        -_enqueue_callbacks()
        -_run_callbacks()
        -_prune_unhealthy_devices()
    }
    class AbstractDevice{
        <<Abstract>>
        +RPCSignal some_signal$
        +RPCProperty some_property*
        +some_method()*
    }
    class DeviceServer{
    }
    class DeviceClient{
    }
```

### Connection diagram

The client does not exchange anything during `__init__`; it only creates the REQ socket. The handshake below happens
on the first method or property call (`_ensure_ready()`), so a client can be constructed before its server exists.

```mermaid
sequenceDiagram
    participant signal_recv as RPCSignalReceiver
    participant client as Device Client
    participant server as Device Server
    activate client
    Note over client: __init__ creates the REQ socket only.<br/>state = DISCONNECTED

    Note over client, server: First call triggers _request() → _ensure_ready()
    Note right of client: state = RECONNECTING
    client->>+server: GET_INVENTORY (request_id)
    server->>server: _dispatch() → _handle_get_inventory()
    server->>-client: methods, timeouts, properties, signals, signal_port (request_id)

    opt RPCSignals declared
        Note over signal_recv, client: _start_signal_receiver(signal_port) subscribes to the PUB endpoint
        client->>+signal_recv: __init__(context, PUB url, signals)
        signal_recv-->>-client: started
    end
    Note right of client: state = IDLE (inventory loaded, signals subscribed)

    Note over client, server: INIT_SIGNALS_HANDLING is answered for legacy clients only <br/> the PUB socket is bound once at server construction
    deactivate client
```

### Method call

Every request goes through `_exchange()`, which adds a request id and discards replies with a different id. On a
transport failure `_request()` resets the socket, re-handshakes and re-sends the request once. The server dispatches
through `_dispatch()` (one reply per request) and runs timed methods in a worker thread via `_invoke()` (L2).

```mermaid
sequenceDiagram
    participant other
    participant client as Device Client
    participant server as Device Server

    Note over client, server: server.serve_forever() running, client handshakes on first call
    other->>+client: some_method()
    Note over client: proxy → execute() → _request()
    client->>client: _exchange() adds request_id, state = WAITING_REPLY
    client->>+server: METHOD_CALL (request_id)

    server->>server: _dispatch() → _handle_method_call() → _invoke()
    alt timeout configured
        server->>server: run method in worker thread with deadline
        alt method finishes in time
            server->>server: _exec_json() / _exec_buffer()
        else deadline expires
            server->>server: build explicit timeout error reply
        end
    else timeout=None
        server->>server: call method inline
    end
    server->>-client: reply (request_id, signal_port)

    Note over client: stale reply ids are discarded,<br/>state returns to IDLE
    opt transport failure
        client->>client: _reconnect(): reset socket, handshake, retry once
    end
    alt reply reports timeout
        client-->>other: raise TimeoutError
    else json or buffer result
        client-->>-other: result
    end
```

### Emitting a signal

The server PUB socket is bound once at construction by `_bind_signal_socket()`, not by a client request. The receiver
ignores unknown signal names and survives callback errors so it cannot be killed by a server-side signal change.

```mermaid
sequenceDiagram
    participant client_signal as Signal proxy
    participant recv as RPCSignalReceiver
    participant server as Device Server
    participant server_signal as Original Signal

    Note over server: PUB bound once at construction,<br/>forwarders connected in _bind_signal_socket()
    Note over recv, server: client subscribed at the port from the inventory

    Note over server_signal: emit() called
    server_signal->>+server: _send_signal()
    server->>+recv: EMIT_SIGNAL (topic, args)
    server-->>-server_signal: returned
    Note over recv: unknown topic → logged and ignored,<br/>callback error → logged, loop continues
    recv->>+client_signal: emit()
    client_signal-->>-recv:
    deactivate recv

    Note over client_signal, server: after a server restart the new signal_port is echoed<br/>on replies and the client restarts the receiver
```

### Property getter

Property calls use the same correlated, reconnect-aware path as method calls (`_request()` → `_exchange()`); a timeout
resets the socket instead of leaving the REQ state machine poisoned for later calls.

```mermaid
sequenceDiagram
    participant other
    participant client as Device Client
    participant server as Device Server

    Note over client, server: server.serve_forever() running, client handshakes on first call
    other->>+client: some_property getter()
    Note over client: proxy → _property_getter_proxy() → _request()
    client->>+server: PROPERTY_GET (request_id)
    server->>server: _dispatch() → _handle_property_get()
    server->>-client: result (request_id, signal_port)
    client-->>-other: result
```

### Property setter

```mermaid
sequenceDiagram
    participant other
    participant client as Device Client
    participant server as Device Server

    Note over client, server: server.serve_forever() running, client handshakes on first call
    other->>+client: some_property setter()
    Note over client: proxy → _property_setter_proxy() → _request()
    client->>+server: PROPERTY_SET (request_id, value)
    server->>server: _dispatch() → _handle_property_set()
    server->>-client: result (request_id, signal_port)
    client-->>-other: result
```

### Reconnect after a server restart

A clean restart may not raise a transport error. The client notices the new server through the `signal_port` echoed on
replies and re-subscribes; a failed exchange takes the explicit `_reconnect()` path instead.

```mermaid
sequenceDiagram
    participant client as Device Client
    participant old as Old Server
    participant new as New Server

    Note over client, old: normal traffic with request_id correlation
    client->>old: METHOD_CALL (id=1)
    old--xclient: connection lost / no reply
    Note over client: _exchange() resets the socket, state back to IDLE
    client->>client: _request() → _reconnect(): reset socket + _ensure_ready()
    client->>+new: GET_INVENTORY (id=2)
    new->>-client: inventory + signal_port (id=2)
    Note over client: state = IDLE, receiver restarted if PUB port changed
    client->>+new: METHOD_CALL (id=3)
    new->>-client: result (id=3)
    Note over client: replies with id != 3 are discarded as stale
```
