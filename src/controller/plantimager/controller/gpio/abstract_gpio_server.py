from abc import ABC, abstractmethod
from collections.abc import Iterable

IN, OUT = "in", "out"
LOW, HIGH = 0, 1


class AbstractGPIOServer(ABC):
    """GPIO contract shared by the root daemon and its client proxy."""

    @abstractmethod
    def setup(self, pins: int | Iterable[int], mode: str, initial: int = LOW) -> None:
        """Configure pins as input (``IN``) or output (``OUT``)."""
        ...

    @abstractmethod
    def set_pin(self, pin: int, level: bool) -> None:
        """Drive an output pin to ``HIGH`` (True) or ``LOW`` (False)."""
        ...

    @abstractmethod
    def get_pin(self, pin: int) -> int:
        """Return a pin level: ``LOW`` (0) or ``HIGH`` (1)."""
        ...
