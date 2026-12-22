# courier — 运输内核

零 NoneBot 依赖（[ADR 0001](../adr/0001-courier-has-no-nonebot-dependency.md)）。内核依赖白名单为 `anyio`、`sqlalchemy`（声明表和 Core 读写）、`pydantic` 和用于[实例日志](../adr/0009-courier-logger-is-injected.md)的 `loguru`，不依赖事件框架。

## 1. 职责与非职责

**职责：** 接收「包裹 + 地址」，按信道保序、按资源共享节流，以单 worker 串行执行站点，统一结算每次执行，直到包裹终结并留下相应死信记录；保证已提交的运输状态活过进程重启。

**非职责：** 不认识消息内容、社交平台、聊天平台；不做抓取/渲染/发送策略；不加载业务配置；不依赖任何 web 框架；不解释 Renderer 的内部技术或凭证内容。

## 2. 概念

| 概念 | 定义 |
|---|---|
| 地址 | 站点标识，字符串。标识**哪一类处理**，不标识**哪一个对象** |
| 包裹 | 一次投递的完整单位，含稳定的执行身份与血缘 |
| 面单 | 目的地与投递身份，包括业务内容摘要、血缘和创建时间；不记录投递状态 |
| 投递凭据 | 状态、途经地址链、每站尝试次数、`next_attempt_at` 与最后错误 |
| 信道 | 按**信道键**划分的保序范围，每个键一行调度投影 |
| 资源键 | 入队时由包裹算出并随包裹冻结的不透明字符串，决定共享限流与冷却的边界 |
| 站点 | 地址对应的处理函数 |
| 死信记录 | 自动运输以 `DEAD` 终止时随包裹状态一起写入的持久审计记录，不是站点 |

地址的粒度仍然是设计地基：`fetch:bilibili` 处理所有 B 站源，源是包裹里的参数。新增订阅产生新对象，不产生新处理类型，因此注册表可以在启动后冻结。

## 3. 包裹与投递凭据

```python
Parcel {
  id          : str          # 确定性幂等键，不是随机值
  waybill     : Waybill
  payload     : 不透明        # courier 不解释，但必须可 JSON 往返
  metadata    : dict         # 宿主随行数据，不得放运行时对象
  receipt     : Receipt
}

Waybill {
  content_hash: str          # 业务内容摘要，不含执行血缘与调度字段
  parent_id   : str | None   # 直接来源，供审计
  root_id     : str          # 后代预算根；新预算根的 root_id 是自己的 id
  redelivery_of: str | None  # 人工重投来源的死信包裹
  restart_at   : str | None  # 创建重投根时宿主选定的接入点
  generation  : int          # 自动重试不增加，人工重投增加
  address     : str          # 当前目的地
  kind        : str          # 不透明标签，词汇归宿主
  created_at  : datetime
}

ReceiptState = {status: DELIVERING, phase: waiting | held | executing, next_attempt_at: datetime | null}
             | {status: DELIVERED}
             | {status: DEAD}
             | {status: CANCELLED}
             | {status: DROPPED}

Receipt {
  state           : ReceiptState
  route           : list[str]              # 已途经地址，供间接循环检测
  attempts        : dict[address, int]     # 每站独立预算
  last_failure    : {kind: ErrorKind, message: str} | null
  outcome_unknown : bool                  # 曾有外部副作用结果不可知，后续成功也不清除
}
```

**硬约束：整条包裹必须能 `json` 往返。** 事件、锁、连接、task、client、文件句柄与任何其他运行时对象都不许进入包裹。文件只能以符合 bison 产物协议的持久引用出现。

`Parcel.new(id=..., address=..., kind=..., payload=...)` 从散装字段填面单；省略摘要时只对业务载荷求哈希，预算根默认为包裹 id。也可传 `Parcel.new(id=..., waybill=已有面单, payload=...)`；不重算该面单的摘要、时间或血缘，不能同时再传任何面单字段。两种写法产生同一种 JSON，面单字段仅出现在 `waybill` 内。

面单的 `created_at` 必须带时区，构造时统一为 UTC。结算按时间点核对创建时间，夏令时回拨时重复出现的本地时间可能对应两个不同的时间点。

状态含义：

- `DELIVERING`：尚未产生终态。`phase` 只取 `waiting`（等待，包括退避）、`held`（暂停，不占活动 head）、`executing`（执行已开始、尚未结算）之一。暂停不清除 `next_attempt_at`；没有包裹级期限时该值为 `null`。
- `DELIVERED`：本阶段已经正常结算。
- `DEAD`：自动运输终止，保留审计；不直接复活。
- `CANCELLED`：因源、订阅或目的地被删除等管理动作，在产生外部副作用前取消。
- `DROPPED`：被明确的容量策略放弃；不是处理异常，也不是管理员取消。

## 4. 身份、血缘与冲突

- 子包裹默认由 `(父包裹 id, 目标地址, 显式变异维度)` 派生确定性 id。站点必须为每个输出提供稳定且互不相同的变异维度。
- 宿主可以在业务身份发生变化时开启新预算根：子包裹仍保留 `parent_id`，但 `root_id` 改为自己的 id。bison 的每个 Report 都这样脱离轮询预算根。
- **轮询执行身份不能直接成为后续内容的去重身份。** bison 必须让稳定内容身份进入 Report 及后续 id，规则见 [bison §3](./0002-bison.md)。
- `content_hash` 由输出站点用稳定、可版本化的算法计算，只覆盖业务内容。`parent_id`、轮询 id、`root_id`、信道键、resource、Receipt、调度时间与配置快照存储位置等执行元数据不得进入；会影响实际投递语义的配置值必须已经体现在业务载荷或 id 中。
- Store 重复写入同一 id 且 `content_hash` 相同，是幂等成功，不重复占用后代预算；首次写入的 `parent_id` 等审计字段保持不变，后续重放不改写血缘。同一 id 但摘要不同是冲突错误，**不得用 `ON CONFLICT DO NOTHING` 静默保留旧值**。
- 幂等记录的保留期不得短于任何合法重试、补抓或人工重投仍可能引用它的期间。

`parent.derive(address=..., kind=..., variant=..., payload=...)` 构造子包裹。`variant` 是非空字符串，例如订阅身份。`child:` 后接 `[父 id, 地址, variant]` 的紧凑 ASCII 转义 JSON 的 SHA-256 小写十六进制摘要。相同输入在重跑或输出换序时仍得到相同 ID。载荷按业务内容单独计算摘要，因此相同输出身份改了内容仍能被 Store 检出。每一跳都用直接父件的 ID 派生下一件，血缘由 `parent_id` 串起。子件继承根、投递代和已途经路线，从等待和空尝试记录开始。宿主显式提供子件需要的 metadata。

`route` 在每个新地址执行前追加。重试当前地址不重复追加；返回任何已经出现在 `route` 中的地址都构成循环，包括 `A → B → A`，以 `routing` 进死信。人工重投是新一代，重置当前执行路线，但通过 `redelivery_of` 保留完整审计关系。

## 5. 注册与依赖注入

`courier.station.Registry` 按地址登记站点。内存 Store 和运输器使用宿主创建的同一份注册表；需要区分其他注册表时可在导入处起别名：

```python
from loguru import logger  # 也可以传宿主已有的 Loguru logger

from courier import Courier
from courier.di import FromPayload
from courier.presets.memory_store import MemoryStore
from courier.station import Registry as StationRegistry

registry = StationRegistry(dispatcher)  # 不传 dispatcher 则由本实例创建 DI
store = MemoryStore(registry.resources)
register = registry.register

@register("send", channel="destination", kind="report", resource=select_resource, side_effecting=True)
async def send(sender: Sender, content: SendPayload = FromPayload()) -> None:
    await sender.send(content)

courier = Courier(store, registry, logger=logger, delivery_timeout=30)
await courier.start(host_tg)
await courier.post(parcel)
```

装饰器在定义时登记地址，返回原函数本身。`registry.register("send", send, ...)` 是等价的显式登记方式，不要对同一地址登记两次。`register` 绑定到实例，没有全局站点表；两种写法都要求显式提供地址、种类、资源画像和选择器，都受启动冻结约束。

`registry.resources` 是随注册更新的只读视图，启动后不能再注册。`min_interval` 默认零；共享同一 `channel` 的声明不得给出不同的资源级间隔。`delivery_timeout` 是有限正秒数。`now=` 可注入返回带时区 `datetime` 的时钟，用于比较与保存投递和资源期限；执行超时由 AnyIO 单调时钟计量，不随日历或测试时钟跳变。

- `address`、`kind` 与 `resource` 必须显式给出。`resource` 是站点声明的 `courier.station.ResourceSelector`（`Parcel -> str`），不是注册期固定资源值。
- `channel` 是站点声明的资源画像名称，供装配校验与 inspect 使用；可选的 `order_by(parcel) -> str` 选择实际信道键。未指定时复用资源键，资源选择器只调用一次。两个键都必须是非空的不透明字符串。`side_effecting=True` 表示即使本地没有收到确定结果，外部动作也可能已经发生，例如聊天平台已接受发送。纯解析、纯渲染通常取 `False`；发送站必须声明 `True`。这不是授予副作用权限、指定重试次数或宣布投递失败，而是决定执行中断、超时或断连时是否留下 `outcome_unknown`。恢复遇到未登记的路由不能当作 `False`。
- 一条信道可以承载多个地址的包裹，实现不得假设「信道 ↔ 地址」一一对应。
- 站点须在调用 `courier.start(host_tg)` 前注册。启动开始后调用 `register()` 直接抛 `RuntimeError`。

启动期一次性校验，失败时列出全部缺失项并拒绝启动：

1. 每个地址有站点且无重复注册，每个 `(address, kind)` 组合有效。
2. 每个 `kind` 至少有一个可处理它的站点。
3. 每个站点的依赖都能被注入器满足。
4. 配置中的组件名都已注册，且每个源的抓取器 + 解析器配对成立。
5. 声明共享同一资源画像的站点必须使用一致的资源级 pacing；不同画像应拆站点，不能用源轮询间隔冒充资源限流。
6. `DEAD` 与脱敏死信记录在同一事务提交；`DELIVERED`、`CANCELLED` 和 `DROPPED` 不创建死信记录。通知观察者可替换，但不能替换耐久记录。死信记录不是站点，也不执行后续投递。

DI 见 [ADR 0003](../adr/0003-di-open-vocabulary-closed-mechanism.md)。实例化 `DependencyDispatcher` 先生成不可变 `BindingPlan`，再由可插拔 `ValidationBackend` 聚合校验，成功后冻结，运行时直接执行已选定的调用计划。`BindingBackend` 负责参数匹配，`ValidationBackend` 负责全图可满足性；二者与执行器消费同一计划，不保留旧模块级 DI 或兼容入口。

### 站点如何声明服务和包裹输入

```python
async def send(
    sender: Sender,
    content: Annotated[SendPayload, FromPayload()],
    trace: Annotated[str | None, MetaKey("trace_id")],
) -> None: ...
```

`Sender` 是宿主注册的服务。`current: Parcel`（不限定参数名）是当前包裹；`FromPayload()`、`FromMetadata()` 和 `MetaKey("key")` 分别从中取载荷、整份 metadata 或一个指定键。后两者不根据参数名猜键。组件适配器可以完成这一步，bison 的普通组件无需读取包裹字段。

通过地址投递时，`content: SendPayload = FromPayload()` 与上例的 `Annotated` 写法等价；`FromMetadata()` 和 `MetaKey("key")` 也可用在默认值位置。注册表在登记时调用 `di.prepare(fn)` 准备参数，运输时才用当前包裹执行；不需要再给站点套一层 DI 装饰器。直接调用装饰后的原函数仍须显式传业务值，省略实参得到的是 Python 默认标记，不会解包。单独使用 DI 时，`di.prepare(fn)`（或 `@di.prepare`）得到可在冻结后执行的 `PreparedCall[T]`，不登记地址。重复、冲突或未标类型的输入来源在准备时即报 `SignatureError`；服务工厂不能读取逐包输入。

静态检查若提示“不要在默认值中调用函数”，可先声明 `PAYLOAD = FromPayload()`，再写 `content: SendPayload = PAYLOAD`。标记不可变，这与直接写法等价。

运行时按注解使用严格 JSON 规则解码输入；Pydantic 只校验数据，不转换服务实例。缺键即失败，**即使目标类型是 `T | None`**；键存在且为 `null` 才按可空类型处理。缺包裹、缺键或类型不符均在相应站点体执行前抛 `ParcelInputError`，指出声明位置、参数和来源，不回显数据。

## 6. 信道与执行模型

```python
lane {
  key                  : str         # 信道键
  resource             : str         # 当前 head 的资源，空信道保留最近的资源供查看
  head                 : parcel_id | null
  resource_available_at: timestamp   # 跨 head 的资源节奏/风控状态，独立持久化
  parcel_due_at        : timestamp   # 仅缓存 head 凭据上的包裹期限
  next_attempt_at      : timestamp   # 查询时取包裹与共享资源期限的较晚者
  attempt_count        : int         # 当前 head 的投影，换 head 即重建
  last_error
  last_error_kind
}
```

包裹表按 `(lane, seq)` 保序。没有包裹正在执行时，lane 的活动 `head` 是最老的**非 held** 未结算包裹。held 保持原 seq 与 `DELIVERING`，不挡住其他包裹；解除 held 时按原顺序重新参与，但不能抢走正在执行的 head。例如 A 先暂停、B 已开始执行，再恢复 A，仍先结算 B，然后才按原顺序选下一件。

`head`、尝试计数与 head 错误是可重建投影；换 head 时从新包裹的 Receipt 读取，不继承上一件的历史。`resource_available_at` 属于资源本身，即使 lane 变空或重建也保留。对活动 head，实际到期时间取包裹期限 `head.receipt.state.next_attempt_at` 与资源期限中较晚的一项；只有一项就用该项。无 head 就没有可调度的包裹，不能据此清零资源期限。

**当前只支持一个 worker。** 不开放 `worker_count > 1`，因此不存在两个执行者同时取同一 head 的路径。未来若开放多 worker，必须先另立 ADR，定义数据库原子 claim、owner、lease、崩溃 reclaim 与 fencing；仅限制「取 head」不构成占用。

执行分为两个角色：

- **调度器**：计算最早到期项、接收唤醒、选择下一条到期信道，不直接执行站点。
- **唯一 worker**：先用一个短事务把 head 的阶段记为 `executing`，再执行站点并调用统一结算；标记失败不得调用站点。该标记只用于恢复与竞态审计，不是多 worker lease。站点有有限执行超时，可取消；取消后必须等待任务真正结束。

到期信道采用公平轮转，不能让持续可到期的信道饿死其他信道。承诺是「失败或卡住不得造成其他信道的**无界**阻塞」，不是物理执行上「跨信道永不等待」。

独立运行时，运输服务负责等到期、选择信道，把一个 head 交给唯一 worker。选到的快照不是执行许可：worker 必须重新核对该 head 仍在原信道等待且已到期，短事务提交前不调用站点。以最后一次交接的信道为游标，在当前到期的信道之间轮转；不依赖后端遍历顺序。

宿主组合调度时用 `Courier(store, registry, logger=logger, automated=False)`；`start(host_tg)` 仍启动唯一 worker，但不扫描信道。宿主先用 `wait = courier.subscribe_wakeup()` 捕获本轮通知，再用 `await courier.next_due_at()` 比较源与信道期限；选择信道时 `await courier.dispatch_one()` 至多交接一个 head，立即返回是否已交接，不等待站点完成。无工作时把 `wait()` 纳入同一调度循环的等待。必须**先订阅后查询**，否则查询与等待之间的提交可能丢失通知。worker 忙时不交接第二件；结束时重新唤醒。

宿主创建并启动一个 `Courier` 实例。只负责投递的入口点可在构造时接收绑定方法 `post=courier.post`（`Callable[[Parcel], Awaitable[EnqueueOutcome]]`），随后 `await post(parcel)`；需要调度能力的组件才接收整个实例，不从全局查找运输器。

`courier.post()` 在独立入队成功后通知；入队失败不通知。参与宿主事务时，宿主直接调用 `store.enqueue(..., connection=...)`，提交后才调用 `courier.wake()`，回滚不得唤醒。宿主解除暂停或推进假时钟后也可用 `wake()` 重算期限。

`await courier.post_many((a, b, ...))` 是入口点的一次独立批量提交，使用已排好序的 tuple。返回值按输入位置给出 `ENQUEUED` 或 `ALREADY_EXISTS`，批内重放也参与判重。任一项冲突、路由无效或存储写入失败，整批回滚。空批返回空 tuple。包含新行的批次在成功后唤醒一次。参与外部事务时调用 `store.enqueue_many(..., connection=conn)`，由宿主在提交后唤醒。中转站的扇出仍通过返回或产出有序子件进入父结算。

## 7. 站点执行与统一结算

站点的 `courier.station.Output` 是 `None`、一个包裹，或有限、有序的同步/异步包裹序列。中转站既可 `return (main, branch)`，也可在生成器中先 `yield branch`，继续处理主线，再 `yield main`。异步生成器可在两次 `yield` 之间 `await`，不可再 `return main`。每一件都在产出时取快照；禁止以 `set` 等无序容器决定投递顺序。

`yield` 只声明本次投递的输出，不单独入队。假设已产出发往归档站的分支，渲染主线还未完成，此时归档站看不到分支。只有站点正常结束，所有输出才与父凭据一起结算；若主线中断或输出被拒，不能留下这次未交接的分支。结算后不同信道独立推进，不承诺跨信道的执行顺序。

直接 `await courier.post(branch)` 是独立入队，不属于这次父结算；不能用它实现上述分支语义。需要显式延期或分类错误时使用结构化结果/异常，不把业务控制流编码进 payload。

站点执行、网络请求、渲染与外部发送均在数据库事务外完成。执行结果只经过一个 `settle` 边界。`Settlement(parcel, produced=(), *, resource_available_at=None)` 是已经整理好的写集：`produced` 必须是按投递顺序排列的 tuple，Store 不消费站点的迭代器。只有正常交付（请求将父包裹记为 `DELIVERED`）可以产生子包裹。

只允许结算**父包裹所在信道的当前活动 head**。以父 id 找原存储行，信道和资源都取该行入队时冻结的值，不用调用方传回的面单或 metadata 重选。对父包裹只更新 Receipt：面单要与已存的一致；站点本地副本的载荷与 metadata 不写回，资源与次序不变。父不存在、面单不一致、不是活动 head 或非正常交付却附带输出，都属于结算调用错误：抛异常、不写入，不把父改成 `DEAD`。

站点不得为新子件设置 `phase=executing`，只有 `begin_attempt` 能标记执行。新子件带有该阶段时，按 `permanent` 拒绝整批输出，不留下可被误恢复的执行标记。已存在的同 ID 同摘要重放仍保留首次凭据。

一次结算把以下变化一起写入：

1. 按顺序保存全部新子包裹；同 id 同摘要的重放保留首次记录。
2. 更新父 Receipt，包含重试、延期或终态；父进入 `DEAD` 时同时记录死信。
3. 按各受影响信道的新 head 重建调度投影；没有 head 时清空该投影，不清空资源约束。
4. `resource_available_at` 只影响原父行的资源。省略或 `None` 表示保留已有约束；给定值必须带时区，取它与已有期限的较晚者，不得缩短等待。

内存 Store 在不对外可见的候选状态中计算这些变化，完成后一次替换原状态；数据库 Store 使用同一事务。**业务拒绝也是一次有效结算；意外故障则没有结算结果**：

- **明确拒绝子输出**（例如未知 `(address, kind)`、同 id 不同摘要、循环或额度超限）：丢弃本批全部子输出，包括拒绝前已暂存的子行。在不含这批输出的状态上一起写父 `DEAD`、死信和 head 推进，返回 `ParcelStatus(DEAD)`，不能把前几个子包裹留在信道里。
- **存储或系统故障**（包括选择器内部抛错，或写子行、父行、死信、信道投影失败）：丢弃整次候选状态，抛出异常，原父、子、head 和资源时间均不变。即便出错点是在写业务拒绝的死信，也不能返回 `DEAD`。

站点已经返回、但 Store 没能结算时，运行服务保留本次写集，按原信道做有界本地退避；在本进程内重试的是**结算写入**，不是站点的外部副作用，其他到期信道仍可执行。待提交写集中已知的资源期限约束所有共享该资源的站点调用，不延迟结算写入本身。进程退出后只有已提交的冷却期限能恢复。若连有效写集也没有（例如 worker 漏传当前包裹或服务工厂故障），报告系统错误，保留未结算的 head 待修复和恢复，不冒充投递失败。进程退出则不能依赖本地写集，按存储中的 `executing` 标记恢复。

`await store.settle(...)` 返回 `ParcelStatus`，取自实际写入的父 Receipt，不回显请求的状态。若传入外部 SQL connection，它只说明本次在**宿主事务内**写了什么，不代表事务已提交。

事务提交前崩溃会重入站点；提交后崩溃不重入。外部副作用与数据库提交不可能组成一个本地事务，其重复窗口见 §14。

管理动作与执行竞态必须保守处理：

- `CANCELLED` 与 `DROPPED` 只能作用于未在执行、且不存在不可知外部结果的包裹。正在执行的 head 先等待本次结算，不能直接把可能已经发送的内容改写成未发送。
- `side_effecting` 站点发生超时、断连或进程崩溃时，持久化 `outcome_unknown=True`；这类包裹继续按 at-least-once 处理，不得直接 `CANCELLED` 或 `DROPPED`。后续明确成功也不能抹去曾经不可知的审计事实。
- 溢出只淘汰尚未执行的合格排队项；若最老项正在执行或结果不可知，允许暂时超过容量一个执行中的位置，等其结算后再淘汰。不得为了严格凑够 200 条而伪造终态。
- 设置或解除 `held` 与 lane 重建在同一事务完成并唤醒调度器。执行中的包裹先结算，再根据最新暂停意图决定是否 held。

## 8. 重试、错误与 pacing

- 「每站 3 次」指总共最多调用三次：首次 + 两次重试，退避为 5s / 30s。
- `transient` 才消耗自动重试预算；`Retry-After` 与默认退避取较晚者。jitter 不得将执行时间提前到 `Retry-After` 以下。
- `permanent`、`routing`、`fanout_exceeded` 立即进死信。
- 站点体执行前的输入错误按原因处理，不能把所有 `ParcelInputError` 一律算作包裹错误。已持久化的包裹缺少必需的 metadata 键，或其中的数据不满足声明的类型，原样重试不会改变结果：按 `permanent` 统一结算 `DEAD`、耐久死信与 head 推进，不安排自动重试。若是 worker 调用需要包裹的站点却没有传入当前包裹，则是执行器接线故障：报告系统错误，保留未结算的包裹和 head，不写包裹死信，也不消耗它的重试预算。
- `credential` 表示当前凭证不可继续使用，不盲目打满预算；进死信并等待修复后人工重投。单纯限流必须归类为带 `Retry-After` 的 `transient`。
- 进程在站点执行中崩溃时，不伪造一次已记录失败；包裹按未结算状态重入，并接受外部副作用重复窗口。
- Receipt 是每站尝试历史的真源；lane 只投影当前 head 的计数与错误，换 head 时不得继承上一个包裹的预算。资源可用时间不属于某个 head，必须独立保留。

pacing 分三类，不得互相覆盖：

1. 源级轮询间隔只修改 bison 的 `source.next_poll_at`。
2. 资源级 `min_interval`、风控退避与资源相关 `Retry-After` 只修改该资源持久化的 `resource_available_at`。
3. 暂时失败时，`StationFailure(Transient(parcel_retry_after=timedelta(seconds=10)), outcome_unknown=False)` 指定单个包裹的最短等待。`Transient` 的两个延期字段均接受非负时长。包裹期限取默认退避（含 jitter）与该时长的较晚者，仍用原包裹、原投递代和剩余预算。`resource_retry_after` 指定共享资源的冷却。两项可分别省略或同时指定，独立计算，从本次调用结束计时，重试预算耗尽时仍须保留资源期限。

成功路径使用资源画像声明的间隔与显式延期；失败路径使用重试公式。统一 jitter 由 courier 施加并受配置夹紧，但任何夹紧都不得违反上游 `Retry-After`。

站点适配器用 `courier.station.StationFailure(reason, *, outcome_unknown)` 分别声明失败原因和本次外部结果。`FailureReason` 是 `Transient | Permanent | Credential | Routing | FanoutExceeded` 的封闭联合。各变体不可变，分别固定对应 `ErrorKind`，构造时无须传入分类。只有 `Transient` 携带 `resource_retry_after` 与 `parcel_retry_after`，其余变体无延期字段。worker 缩窄到 `Transient` 后读取延期，写入 Receipt 的 `Failure(kind, message)` 格式保持不变。

`outcome_unknown` 是所有失败共有的必填关键字，表示本次请求是否有可能已经生效。平台确认拒绝请求并要求等待时，抛出 `StationFailure(Transient(resource_retry_after=timedelta(minutes=2)), outcome_unknown=False)`。请求发出后等回执超时时，抛出 `StationFailure(Transient(), outcome_unknown=True) from exc`。等待连接池期间能确认尚未发送时填 `False`。多步外部操作中，即使最终遇到凭证或永久错误，先前已发出请求的结果仍可能未知。worker 将本次结果与历史标记取或。对于已进入的站点，执行期限到达、局部中断或裸超时与断连仍按登记的 `side_effecting` 判断。运输记录只保存安全的错误分类与说明。

`Courier(..., retry_jitter=timedelta(...))` 为包裹的 5s / 30s 退避增加零到配置上限之间的随机时长。默认上限为零。资源的 `Retry-After` 从本次调用结束计时，写入 `resource_available_at`。即使第三次调用耗尽预算，同资源的下一件也须等到该期限。实际到期取包裹与资源期限的较晚者。

`await prepared.bind(parcel)` 按冻结计划为这一次调用解析实参，返回 `BoundCall[T]`。`await call.invoke()` 执行一次，`call.started` 在异步目标获得控制或同步目标取得线程名额、即将调用时置位。等待依赖、等待线程名额以及站点调用共享本次投递的执行期限。普通调用方可直接 `await prepared(parcel)`。

每站 `attempts` 统计站点已经实际调用且提交结算的次数，包括结算为失败的调用。站点体执行前的输入拒绝可以形成零次调用的死信。恢复的等待包裹如果已在该站记满三次，worker 直接结算死信并保留已有失败记录。未分类的异常走系统故障路径，保留执行标记和原预算。

## 9. 扇出与后代预算

三条硬约束：

1. **原子写入与结算。** 全部子包裹、去重、父结算和 head 推进使用 §7 的同一事务。
2. **确定性 id 与冲突检查。** 同父重跑不重复，同 id 不同内容不静默吞掉。
3. **按根累计的后代预算。** 默认每个预算根 1000 个实际新后代；fetch 批次另有限额，bison 让每个 Report 成为新预算根，因此合法的多跳订阅不会被整次轮询的总预算误伤。

额度在写入新子包裹时原子预留；幂等重放不重复扣减。超限整批回滚，父包裹以 `fanout_exceeded` 进死信。预算根计数在可能重放的整个期间持久保存，不能随单个 head 推进而消失。

各后端统一使用 `courier.store.DEFAULT_DESCENDANT_LIMIT` 作为每个预算根的默认额度。宿主可在构造内存后端时显式传 `descendant_limit`。新增后端须以默认配置运行同一条预算边界契约测试。`parent.derive(..., new_root=True)` 保留直接父件与投递代，并让子件以自身 ID 开始独立预算。每次父结算为每个首次写入的子件占用父预算根的一份额度，包括该子件成为新根的情形。此后由新根承担其下游输出。独立批量入队时，携带其他 `root_id` 的包裹占用该根额度。容量耗尽则该批入队失败。内存计数随对应存储实例保留，额度与新行一起发布或回滚。

结算使用已存父件的路线与当前地址核对每个目标。返回途经地址时整批以 `routing` 拒绝，包含改用新预算根和重放已有 ID 的情形。新子件从这条已验证的父路线继续。普通无直接来源的站点输出在交接时补齐父 ID、父预算根与投递代。显式给出的直接来源须为当前父件，根须为继承的根或子件自身。

## 10. 死信记录与人工重投

死信记录是包裹以 `DEAD` 结算时一同写入的脱敏审计记录，不是站点或额外投递阶段。原包裹 `DEAD`、死信记录与 head 推进必须同事务完成。每条死信至少携带：

- `stage`、`attempt_count`、`last_error`、`last_error_kind`；
- 原包裹 id、血缘、当前地址与路线游标；
- 可安全展示的上下文；secret 与凭证原文不得进入。

宿主可在提交后的观察者中发送通知或建立额外投影，但它不能删除内建耐久记录，也不参与运输结算。观察者失败只记日志和指标，不会再生成新死信，也不改变原包裹已经持久化的 `DEAD`。若数据库本身不可用，结算不提交、head 不推进；调度器使用有界本地退避避免热循环并主动告警。

**人工重投为一条死信创建一个新预算根。** 原包裹保留 `DEAD` 和死亡时的凭据。死信的 `stage` 取自死亡面单的站点路由，`outcome_unknown` 保留该代曾有过不可知结果的事实。成功重投只在原死信上补记去向 `successor_id`。

宿主在重投时传入确定性新 ID、重新进入点 `restart_at`、目标站点路由和该阶段所需的载荷，可按需附上 metadata 和业务摘要。例如从发送退回渲染时可写：

```python
from courier.station import Route

successor = await courier.redeliver(
    dead_id, new_id="report:42:g1", restart_at="render", route=Route("render:basic", "report"), payload=report
)
```

Store 先读取原死信。已有 `successor_id` 时直接返回该后继包裹的当前快照，即使另一个请求选择了不同接入点。首次重投才调用 `DeadLetter.repack(*, new_id, restart_at, route, payload, now, metadata=None, content_hash=None)` 构造候选包裹。原死信提供血缘，`redelivery_of` 指向原包裹，`generation` 加一。新根的 `root_id` 等于新 ID，`parent_id` 留空，创建时间取 `now`，凭据从 `waiting`、空路线、零次尝试开始。

`repack` 是纯构造。Store 负责检查新 ID 未被占用（包括同 ID 同摘要的情况），按新包裹选择并冻结信道与资源，在一次条件写入中登记原死信的 `successor_id` 并将新根入队。并发重投以首先提交的后继为准。路由、选择器或写入失败时，死信仍可重投。

`redelivery_of` 标识新代根。新建带 `redelivery_of` 的包裹须经 `redeliver`。普通入队与站点输出仍按同 ID 同摘要规则处理已存在包裹的重放。`courier.redeliver` 在独立提交后唤醒调度器。业务需与重投共享事务时，宿主用相同的重投字段调用 `store.redeliver` 并显式传入 `now=now, connection=conn`，使用返回的实际新代更新业务引用，提交后调用 `courier.wake()`。

bison 根据死亡阶段、必要快照和当前有效计划选择 `restart_at = fetch | parse | render | send`，规则见 [bison §8](./0002-bison.md)。只有继续复用原 artifact 的 send 重投才在重投事务中复制 artifact_ref，退回 render 的路径按正常文件发布协议后建引用。

## 11. 存储与事务组合

见 [ADR 0004](../adr/0004-store-sqlalchemy-core.md)。

`Store` 协议约束已创建实例的运输行为，不包含数据库方言参数，也不统一后端构造签名。首版提供进程内的 `MemoryStore` 和持久化的 `courier.presets.sqlite_store.SQLiteStore`。后者仅支持 SQLite，通过 SQLAlchemy 2.0 async **Core** 读写宿主提供的 `AsyncEngine`。传入其他方言时，建表入口和 Store 构造器都必须拒绝。

`courier.store` 定义可以在后端之间复用的存储数据：`StoredParcel` 是包裹与其冻结的资源键、信道键，`Lane` 是信道的调度视图，`DeadLetter` 是终止投递代的审计记录。`waiting_heads()` 返回 `WaitingHead(lane, resource, parcel_id, due_at)`：每项都是真实存在的等待包裹，`due_at=None` 表示现在可执行，未来的期限供计算下一次唤醒。worker 只向 `begin_attempt(parcel_id, *, now)` 传要执行的包裹；Store 从原行读取信道与资源并检查最新资源期限，原子重核、标记 `executing` 并返回快照。陈旧、已暂停或未到期的选择返回 `None`，不得改取下一件。启动时 `recover_interrupted(side_effecting_by_route)` 一次性还原中断的执行，返回本次成功恢复的包裹 ID 以便提交后记录。映射键是 `station.Route(address, kind)`，`False` 表示明确无外部副作用；缺项不是 `False`。这三种操作由 Store 自行完成，不能交给尚未提交的宿主外部事务。共享数据类型不等于共享访问方式：`MemoryStore.read()`、`lane()`、`dead_letter()` 和 `set_held()` 是该实现的入口，不要求其他后端照搬。只有调用方确实需要所有后端承诺相同行为时，才把方法加入 `Store` 协议。

courier 与 bison 各自拥有表定义，宿主可统一执行迁移；双方共用 engine，**绝不跨 schema join**。但 bison 可以开启一个 SQLAlchemy 事务，把 connection 显式传给 Store，使以下业务写入与运输写入共享提交点：

- 推后 `next_poll_at` + 入队抓取包裹；
- 内容去重/游标推进 + 内容子包裹入队 + 父结算；
- artifact 引用 + 发送包裹入队 + 父结算；
- 死信重投标记 + 新投递代入队 + **仅当直接复用旧 artifact 时**的新 artifact 引用。

connection 只作为方法参数存在，绝不进入 Parcel。事务由 bison 开启与提交，courier 不在嵌套边界偷偷提交。

`SQLiteStore` 在读取入队次序、预算或死信去向之前取得写入权。SQLite 尚未开启事务时使用 `BEGIN IMMEDIATE`。已有事务时沿用它，在保存点内执行本次运输写入，宿主仍能回滚整个事务。如果宿主先读到的快照已过期，SQLite 可能拒绝升级为写事务，此时宿主需要回滚并从头重试整个业务事务。

等待 Store 的写锁时可以取消。已经开始的短数据库操作及连接清理屏蔽 AnyIO 取消，完成提交或回滚后再返回，避免驱动清理任务脱离宿主生命周期。已提交的写入返回后，调用方可先完成同步唤醒和结果通知，取消在下一个检查点传播。worker 在执行标记返回后、进入站点前检查取消，已取消的调用不能因此开始外部副作用。网络、渲染和站点执行均不进入该屏蔽范围。

无数据库的 `MemoryStore` 只保存进程内状态，不能参与宿主数据库事务；传入 `connection` 时必须拒绝操作，不能在外部事务回滚后留下已入队的包裹。

独立使用 SQLite 时，`install_schema(connection)` 在宿主事务内按当前声明创建初始版本 1 的表结构并写入版本记录。重复调用时确认已有版本一致，不修改已有数据。由宿主管理迁移时，可从 `courier.presets.sqlite_store.schema.metadata` 复制表定义，宿主迁移同时维护运输版本记录，启动时只校验兼容性。资源冷却直接保存在 `courier_resources`，信道只保存当前 head 的包裹期限。

入队配置是 `Mapping[station.Route, station.AdmissionSelector]`。可以为一个路由提供单一 `ResourceSelector`，或者 `station.Selectors(resource=..., order_by=...)`。`station.Route.from_waybill(waybill)` 只取面单上的地址与种类，与调度时的资源、包裹 ID 无关。入队先按 id 与业务摘要判重；仅首次写入才按这对键**精确匹配**，用选中的回调计算信道与资源，与快照一并保存。没有按地址或 kind 的单项回退。未知组合是路由错误；已匹配的回调内部抛出 `KeyError` 不表示组合缺失，属于意外故障，不得捕获后转成路由死信。重放和冲突都不重新选键。选择器只返回不透明标识，不返回凭证原文；两个键都是存储行的字段，不改变包裹的 JSON 或业务摘要。

存储契约只规定原子性、已提交状态的耐久性与恢复语义。WAL、`synchronous=FULL`、busy timeout 等属于 [运行规格](./0003-operations.md)的 SQLite 部署档案，不进入 `Store` Protocol。

## 12. inspect、状态查询与事件

**纯数据出口：`inspect() -> dict`。** courier 不依赖任何 web 框架；bison 负责授权、脱敏并变成 HTTP 与对话命令。

至少包含：

```python
{
  "stations": [{"address", "kind", "channel", "needs"}],
  "channels": [{"lane", "resource", "head_age_seconds", "attempt_count", "held_count",
                "resource_available_at", "next_attempt_at", "last_error_kind",
                "outcome_unknown"}],
  "dead_letters": {"count_by_reason_kind", "recent"},
  "terminal_counts": {"delivered", "cancelled", "dropped"},
  "scheduler": {"last_progress_at", "worker_state"},
  "config": {"..."},
}
```

`lane` 与 `resource` 必须是不透明标识。bison 在出口重新脱敏，不能把这里的 `config` 自动等同于可公开配置。

`Courier(..., logger=...)` 只使用调用方提供的 Loguru logger，保留其绑定上下文。运输事件另带 `component=courier` 和事件名：就绪/停止、中断恢复、入队及执行开始、结算和故障。`delivery_settled.status` 来自 Store 的实际返回值，不把已拒绝的输出记成成功，不把写入故障记成死信。日志的过滤、输出和生命周期归调用方；日志失败不触发业务重试，也不取代存储事实。

宿主可在构造时传 `observe: Callable[[Event], None]`，从 `courier.events` 导入 `Event`、`ExecutionRecovered` 和 `DeliverySettled`。恢复提交后每个恢复的包裹触发一次 `ExecutionRecovered(parcel_id)`。worker 结算提交后触发 `DeliverySettled(parcel_id, status)`，包含重试的 `DELIVERING` 和输出被拒的 `DEAD`。观察器在服务任务中同步执行，应快速返回。异常记录为 `observer_failed`，后续投递继续。宿主直接调用 Store 并持有外部事务时，由宿主在自身提交成功后通知观察器。

排查一次已派发的投递时，`selection_not_started`（DEBUG）表示 Store 复核后未开始执行，不推断是暂停、换了 head 还是尚未到期。`settlement_retry_started`（DEBUG）表示 worker 正在重试已有写集，不是再次调用站点，也不代表结算已经成功。

`parcel_status(ids)` 只投影 `receipt.state.status` 的五态标签，不展开运输阶段或失败详情。它提供批量状态对账，供 bison GC 使用，避免跨 schema join。运输事件可用于指标和日志，但 GC 的正确性不得依赖事件零丢失；周期状态对账才是兜底。

一次对账只读一个快照。即使 ID 太多需要拆成多条查询，也不能拼出「父件已交付、同一次交接的子件尚不存在」的结果。传入 `connection` 时仍可读到该宿主事务自己的写入。更换数据库的部署档案时，跨语句查询须使用能保持事务级快照的隔离级别。

## 13. 启动与关闭

统一的公开启动入口是 `await courier.start(host_tg)`；`host_tg` 是宿主已进入的 `anyio.abc.TaskGroup`。内部通过 `await host_tg.start(self._run)` 启动运输服务。只有注册校验成功并冻结、**中断恢复事务**已提交、调度与唯一 worker 已就绪，`_run` 才调用 `task_status.started()`；就绪前失败，`start` 向调用方抛出异常，不留下后台 worker。

服务在自己的子任务组中管理长驻工作。单次投递在 worker 的调用作用域内 `await`，必须并行的短工作在该次调用内创建子组并等待退出，不挂到宿主根组。站点等待的子调用自行取消，不等于宿主取消服务；单件超时或中断在等待所属工作退出后才释放 worker。有副作用的站点此时保留 `outcome_unknown`。宿主取消根组则覆盖整个服务，留下未结算的执行标记，不伪造本次失败。投递超时是开始取消的期限，不是强制抢占线程：同步 I/O 必须有底层超时，异步站点、输出迭代和清理也必须能在有限时间内退出。

恢复事务必须处理所有遗留 `state.phase=executing` 的包裹：

- 对应 `side_effecting=True` 的站点，原子写入 `outcome_unknown=True`，因为无法排除平台已经接受结果。
- 非 side-effecting 站点只记录一次中断执行，不伪造外部未知结果。
- 在同一恢复事务中将阶段改回 `waiting`，保留原尝试计数、head、路由与退避，让包裹重新参与调度。

恢复事务提交前不得调用任何站点。进程无法在崩溃当时主动写 `outcome_unknown`，所以启动恢复是该状态迁移的必要组成部分，不是可选清理。

`close()`：

1. 标记 closing，拒绝新的 `post()`、`post_many()`、重投与手动派发。
2. 停止取新 head，唤醒调度器。
3. 给当前投递和结算 `drain_timeout` 秒排干，默认 10 秒。零表示立即开始取消。期限使用单调时钟，从第一次 `close()` 起算。
4. 等 worker 真正退出后才返回，由 bison 继续关闭组件资源和 engine。

`await courier.close()` 只停止并等待运输服务自己的任务，不能取消或退出 `host_tg`；正常关闭后宿主仍能用该组启动其他任务。重复关闭幂等。未结算包裹留在表中，重启继续；不能留下 detached 站点任务。

并发关闭者等待同一个退出信号。尚未启动的实例也可以关闭，关闭后重新启动需要新建实例。宿主先停止并等待外部生产者，再调用 `close()`。

## 14. 交付边界

采用 [ADR 0008](../adr/0008-at-least-once-with-explicit-losses.md) 的**带显式例外的 at-least-once**：

- 已提交运输状态不得出现未报告丢失。
- 「外部平台可能已接受，但本地没有确定结果」允许重发，包括响应超时、断连，以及发送后本地结算前崩溃；所有有外部副作用的站点必须容忍重入，并保留 `outcome_unknown` 审计。
- `DROPPED`、`CANCELLED`、迁移截断和补抓缺口必须分别记录，不能被算作静默成功。
- 正常关闭、结算提交前崩溃、结算提交后崩溃、发送超时/断连与发送后崩溃必须分别验收，不用一句「重启不重复」混为一谈。

## 15. 非目标

- 多进程 / 远程运输器，以及当前开放多 worker。
- 传输级全序、序列号、Resequencer、乱序窗口。
- 多资源门控。
- 运行时注册。
- 认识浏览器、Cookie、社交动态或聊天平台等宿主概念。
