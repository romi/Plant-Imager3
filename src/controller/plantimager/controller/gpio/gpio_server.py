import gpio
import zmq

from plantimager.commons.logging import create_logger
from plantimager.commons.RPC import RPCServer

from plantimager.controller.gpio.abstract_gpio_server import AbstractGPIOServer

logger = create_logger(__name__)

GPIO_URL = "tcp://127.0.0.1:14568"


class GPIOServer(AbstractGPIOServer, RPCServer):
    """Root-owned daemon exposing sysfs GPIO over RPC."""

    def __init__(self, context: zmq.Context, url: str = GPIO_URL):
        RPCServer.__init__(self, context, url)

    @RPCServer.register_method_json
    def setup(self, pins, mode, initial=0):
        logger.info(f"Setup pins {pins}, {mode}, initial: {initial}")
        gpio.setup(pins, mode, initial=initial)

    @RPCServer.register_method_json
    def set_pin(self, pin, level):
        logger.info(f"Setting pin {pin} -> {level}")
        gpio.write(pin, level)

    @RPCServer.register_method_json
    def get_pin(self, pin):
        logger.info(f"Reading pin {pin}")
        return gpio.read(pin)


def main():
    context = zmq.Context()
    server = GPIOServer(context, GPIO_URL)
    logger.info(f"GPIO server listening on {GPIO_URL}")
    server.serve_forever()


if __name__ == "__main__":
    main()
