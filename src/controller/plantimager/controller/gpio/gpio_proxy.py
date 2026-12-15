import zmq

from plantimager.commons.RPC import RPCClient

from plantimager.controller.gpio.abstract_gpio_server import AbstractGPIOServer

GPIO_URL = "tcp://127.0.0.1:14568"


@RPCClient.register_interface(AbstractGPIOServer)
class GPIOProxy(AbstractGPIOServer, RPCClient):
    """Client for the root-owned GPIO daemon; raises on connection failure."""

    def __init__(self, context: zmq.Context, url: str = GPIO_URL, timeout: int = 500):
        RPCClient.__init__(self, context, url, timeout=timeout)


if __name__ == "__main__":
    ctx = zmq.Context()
    client = GPIOProxy(ctx, GPIO_URL)
    client.setup(11, "IN", 0)
    client.get_pin(11)
    from time import sleep
    sleep(1)