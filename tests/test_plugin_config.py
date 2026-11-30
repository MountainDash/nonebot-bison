from nonebug.app import App


def test_parse_alias(app: App):
    from nonebot_bison.plugin_config import PlugConfig

    cfg = PlugConfig.model_validate({"bison_theme_use_browser": True})
    assert cfg.bison_use_browser

    cfg = PlugConfig.model_validate({"bison_use_browser": True})
    assert cfg.bison_use_browser
