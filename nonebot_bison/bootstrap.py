from nonebot import get_driver
from nonebot.log import logger

from .scheduler.manager import init_scheduler

driver = get_driver()


@driver.on_startup
async def post():
    # init scheduler
    await init_scheduler()
    logger.info("nonebot-bison bootstrap done")
