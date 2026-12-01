# courier 不依赖 NoneBot

courier 作为独立包发布，不 import nonebot；基础设施依赖仅限白名单，所有 NoneBot 侧的适配（插件加载、Bot 获取、配置来源、调度宿主）留在 bison 里。代价是 NoneBot 现成的 `Dependent` 依赖注入、`require()` 插件加载与 `PluginMetadata` 都不能直接使用，收益是 courier 能在非 NoneBot 宿主里运行：单元测试、独立守护进程、以及将来把抓取与推送拆到不同机器的分布式运输器。

## Considered Options

- **直接复用 nonebot 的 `Dependent` 与插件系统**：省下自研 DI 的成本，但 courier 从此只能在 NoneBot 进程里活，第二条实现路径（分布式）被结构性堵死。
- **零 NoneBot 依赖**（采纳）：以白名单内的小型基础设施和自有适配层换取宿主无关。

## Consequences

courier 自己维护服务装配、注册中心与 inspect 出口。依赖注入直接执行启动时校验过的计划，不为复用事件框架而再编译一套参数。bison 可在自己的入口使用 NoneBot 或可选发送插件，无需将它们引入 courier。
