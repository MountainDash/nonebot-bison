# 依赖注入：绑定与校验解耦，直接执行冻结计划

courier 提供站点 DI，不依赖 NoneBot 或 arclet-letoderea。宿主拥有服务、客户端和连接；运输内核只负责把明确声明的依赖装配到调用中。同一进程的两个 Dispatcher 不共享注册表或缓存。

## 装配与执行

- `register` / `provider` 登记工厂；类型或带限定标记的 `Annotated` 归一成精确键。重复键立即报错，依赖允许前向声明。不凭参数名取上下文，也不把普通默认值当作缺失绑定的兜底。
- `prepare_station` 编译站点及本地 `Depends(fn)` 签名，但不绑定、不启动工厂。`PreparedStation.needs` 是该子图向宿主索取的服务键；服务工厂不能使用站点的本地派生。
- `BindingBackend` 选择已注册服务，`ValidationBackend` 只读快照和计划，汇总缺项、多个候选及直接/间接环。`freeze()` 成功后注册和重绑定都关闭；失败不产生部分冻结状态。替换后端不是放宽行为契约的开关。
- 执行器直接消费同一份计划，不再翻译成事件订阅或重新匹配参数。异步 callable 在当前任务 await，同步 callable 不阻塞事件循环。服务工厂返回 `None` 是合法值。
- 每个 singleton 键在 Dispatcher 内并发只构造一次，只缓存成功结果；transient 每次求值。站点签名及其本地 `Depends` 可接受显式 overrides，未知名报错，服务工厂不继承 overrides。`Depends(cache=True)` 的缓存仅属于一次站点调用。站点体异常原样透出，依赖求值失败带站点/参数/键链，取消继续传播。

## 权衡

- **复用 letoderea 的执行层**（原方案）：为了保持精确键、异常和调用隔离，需要把既有计划翻译成 `Subscriber`，再审计它产生的候选。现阶段没有业务消费者需要原生 arclet Provider，维护两套参数表示的成本超过复用收益。不保留原生 Provider API 或预建可选适配器。
- **直接使用 NoneBot 的 `Dependent`**：会让独立安装的 courier 加载 NoneBot，与 [宿主边界](./0001-courier-has-no-nonebot-dependency.md) 冲突。
- **直接执行计划**（采纳）：保留后端扩展点，不重建事件发布、全局 provider、生成器资源管理或按名猜参。Pydantic 用于数据边界，不替容器选择服务，也不转换服务实例。
