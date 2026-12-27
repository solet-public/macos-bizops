import logging

from ananta.core.config.environment_config import FeatureFlags

logger = logging.getLogger(__name__)


class OrchestrationFeatureFlags:
    @staticmethod
    def use_metadata_registry() -> bool:
        enabled = FeatureFlags.use_metadata_registry()
        return enabled

    @staticmethod
    def use_new_template_engine() -> bool:
        enabled = FeatureFlags.use_new_template_engine()
        return enabled

    @staticmethod
    def enable_all_orchestration_features() -> bool:
        from ananta.core.config.environment_config import EnvironmentConfig

        enabled = EnvironmentConfig.enable_all_orchestration_features()
        return enabled
