"""业务应用：组件、调度、订阅、配置、存储。"""

from nonebot import get_driver, get_plugin_by_module_name, get_plugin_config, require

__all__: list[str] = []

# Importing a component contract alone must not create a database or require a running driver.
if get_plugin_by_module_name(__name__) is not None:
    _ = require("nonebot_plugin_orm")
    from nonebot_plugin_orm import plugin_config

    from .config import Config
    from .database import configure_database
    from .storage.backend import resolve_backend

    configure_database(get_driver(), plugin_config, resolve_backend(get_plugin_config(Config).bison_storage))
