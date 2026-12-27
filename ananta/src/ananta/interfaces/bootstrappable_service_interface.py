import logging
from abc import ABC, abstractmethod

logger = logging.getLogger(__name__)


class BootstrappableServiceInterface(ABC):
    def __init__(self, plugin_manager: object | None = None):
        self.plugin_manager = plugin_manager
        self.bootstrap_mode = plugin_manager is None

        if self.bootstrap_mode:
            logger.debug(f"{self.__class__.__name__} initializing in bootstrap mode")
            self._init_bootstrap()
        else:
            logger.debug(f"{self.__class__.__name__} initializing in plugin mode")
            self._init_plugin()

    @abstractmethod
    def _init_bootstrap(self) -> None: ...

    @abstractmethod
    def _init_plugin(self) -> None: ...
