# AGENTS.md

给在本仓库工作的 agent（和人类）的操作纪律。**设计决策的权威在 [docs/adr/](docs/adr/)，规格在 [docs/specs/](docs/specs/)，术语在 [GLOSSARY.md](GLOSSARY.md)。** 本文只记录「不随设计演进变化的工作方式」和「不许越过的硬约束」。

## 项目

从 0 重建 MountainDash Logistics（原 `nonebot-bison`）：把社交媒体动态搬到聊天平台。两个包：

- `packages/courier` —— 运输内核，**零 NoneBot 依赖**
- `packages/bison` —— 业务应用，依赖 NoneBot

## 开工前先读

1. [GLOSSARY.md](GLOSSARY.md) —— 用里面的词，不要用 `_Avoid_` 里的词
2. [docs/specs/README.md](docs/specs/README.md) —— 范围、非目标、约束基线
3. 你这次要改的那一块的 spec（[courier](docs/specs/0001-courier.md) / [bison](docs/specs/0002-bison.md) / [运行](docs/specs/0003-operations.md)）
4. [docs/PLAN.md](docs/PLAN.md) —— 当前在哪个里程碑、哪些事还不能做

## 硬约束（不可违反）

1. **`courier` 不 import nonebot。** 有测试守着（`import courier` 之后 `sys.modules` 里不能有 `nonebot`）。见 [ADR 0001](docs/adr/0001-courier-has-no-nonebot-dependency.md)。
2. **`courier` 内核依赖白名单：`anyio`、`sqlalchemy`（声明式定义表、Core 读写）、`pydantic`、`loguru`。** 白名单仅约束 `courier` 内核；`bison` 是 NoneBot 业务应用，可按规格选用 NoneBot 及其生态基建插件（如 `nonebot-plugin-orm[sqlite]`、Alembic 等，见 [ADR 0004](docs/adr/0004-store-sqlalchemy-core.md)）。两包新增运行时依赖均须与规格/ADR 一致，不能顺手装。
3. **`Parcel` / `Receipt` 的全部字段必须能 `json` 往返。** 事件、锁、连接、任何运行时对象都不许进包裹。
4. **不做以吞吐为理由的优化。** 规模基线是 10 源 / 200 订阅 / 50 目的地 / <500 条每天（见 specs/README 的约束基线）。
5. **不跨 schema join。** courier 的表归 courier，bison 的表归 bison，共用 engine 但互不查询。
6. **迁移：绝不删旧表、绝不伪造历史、绝不伪造去重游标。**
7. **站点注册只能在 `courier.start(host_tg)` 之前。** 启动开始后调用 `register()` 必须抛错，不得静默生效。
8. **测试与实现在同一个 PR 里。** 不允许「先实现后补测」，也不允许「最后来个测试 PR 收口」（唯一例外是里程碑验收 PR，见 PLAN）。
9. **决策变了就在同一个 PR 里改 ADR / GLOSSARY。** 落后的 ADR 比没有 ADR 更糟。
10. **代码必须过三道门：`ruff check`、`ruff format --check`、`basedpyright`（0 error 0 warning）。** 不许用「关了这条规则」代替修代码；要关某条规则，得在 `pyproject.toml` 里写明理由。

## 工作方式：链式 PR 栈

- **一个里程碑 = 一个栈**，栈内 PR 逐层相接（每层 base 是下一层的分支），栈底指向 `main`。
- **一个 PR 一个理由**，标题能写成「为了 X 而 Y」，不需要「顺便」。
- **默认约 400 行实质变更**。测试、fixture、生成物/锁文件、纯 import/export、空行与纯格式调整不计；源代码注释和 docstring 只有在不承载新语义时才不计。行数用于提醒 review 成本，不是机械闸门：一个理由且可独立 review 的 PR 超预算可在描述中说明，含两个理由才必须拆。不得靠挪动逻辑到 import/export、删除必要说明或牺牲可读性凑数。
- **合并后主干必须全绿**；M3 之后还要求 bison 能启动。未接线的代码以「已实现但未注册」进主干。
- **行为变化必带测试**：courier 的每个 PR 至少新增或修改一个行为测试。

PR 描述里必须有这五行：

- [ ] 为了 X 而 Y
- [ ] 怎么验证（跑哪个测试 / 点哪个界面）
- [ ] 是否改变已发布接口
- [ ] 是否改变已记录决策（是则同 PR 更新 ADR / GLOSSARY）
- [ ] 实质 diff 是否约 400 行以内；超出是否仍为一个理由、可独立 review 且已说明

完整 PR 清单见 [PLAN.md](docs/PLAN.md)。

## 工作方式：类型边界

公开签名不得静默擦掉调用方的类型。每次 review 逐个检查 `object` / `Any`：每个出现点必须能归入以下四类之一，归不进就是要修的缺陷。

1. **词汇边界**：参数本身就是开放词汇（如 DI 键：类型 / Annotated 别名 / DependencyKey），`object` 是诚实上限；
2. **展示出口**：inspect、日志与网页投影，消费方是人不是类型系统；
3. **内部管道**：类型已在别的公开签名恢复（如 `resolve[T]`、`PreparedCall[T]`），不外泄；
4. **已知限制**：类型系统当前表达不了（如 overrides 值按参数名对应），必须注释说明。

**已知限制止步于边界**：不得沿参数传播进还能陈述不变量的下游类型。在相关性丢失的边界上用可执行检查拦下（窄而响，不变量被磨掉时当场报错）；放宽下游类型（宽而哑）或 cast（窄而哑）都是静默降级，不许。

配套规则：overload 的实现签名允许 `Any`，但必须注释「类型由 overload 承载」；关闭 basedpyright 规则一律先在 `pyproject.toml` 写明理由（同硬约束 10）。

## 工作方式：组合、注入与可替换

内核的形状是「宿主拥有运行时，内核拥有语义」：可替换部件由调用方传入实例，替换后由同一套行为测试证明等价。

- **复用行为靠组合，不靠基类。** 需要替换某个部件时，给它一个协议并把实现组合进使用者；使用者不从基类继承行为。继承只留给它擅长的场景：异常层级、框架要求的模型基类、协议签名校验。
- **协议可以显式继承，但基类不放实现。** `MemoryStore(Store[Parcel])` 继承协议是为了让 `@override` 有校验对象。共享逻辑留在各实现里，不上移到协议或公共基类。测试可以继承具体后端并只覆盖一个方法来注入故障，生产代码不这样做。
- **依赖只从宿主边界注入。** engine、logger sink、任务组、时钟由调用方创建并传入，courier 不自建、不从全局查找（[ADR 0003](docs/adr/0003-di-open-vocabulary-closed-mechanism.md) / [0004](docs/adr/0004-store-sqlalchemy-core.md) / [0009](docs/adr/0009-courier-logger-is-injected.md)）。内核内部的协作者由使用者自己构造，不为它们开放注入点。
- **可替换性由行为测试证明。** `Store` 的每个后端都要经 `Store[ParcelT]` 协议类型跑完同一套语义测试；后端独有的方法不进协议。增删协议方法时同步所有后端；换后端要重跑恢复矩阵（见 PLAN M2）。

## 工作方式：命名

给类型命名时先问：**去掉前缀是在删重复，还是在删含义？** 模块名已给足上下文时用短名，如 `station.Output`、`station.Route`。跨模块签名可用 `Mapping[station.Route, bool]`，由模块限定说明这是站点路由；`receipt.route` 表示投递凭据的途经链。调用方遇到同名类型时可用 `as` 区分。异常名应在单独出现在 traceback 或日志里时也能说明问题，如 `InvalidStationOutput`。

## 工作方式：注释与 docstring

**代码注释只写功能和注意点，不引用文档编号，也不写后续开发计划 / 路线图**（ADR、spec、PLAN、PR 以及「以后再加 XXX」一概不进代码）。出处、论证和规划归 ADR / 规格 / PLAN；代码里留下的是「这段代码怎么用、实现与调用时什么会咬人」，且不重复类型签名已经约束的内容。测试名同样不带文档引用。

## 不可自主执行的操作

以下操作**必须先在对话中获得明确同意，且每次单独确认**：

- `git push`（任何分支，**包括更新已开 PR 的分支**）
- `gh pr create` / `gh pr merge` / 关闭或标记 PR
- `git push --force` / `--force-with-lease`
- 删除远端分支、修改远端地址、修改仓库设置
- 打 tag、发布到 PyPI

**允许自主执行：** 本地提交、本地测试、本地分支与 rebase。

**本地提交不等于可以推送。** 提交是为了让工作可回退、可 bisect；推送是对外可见的动作，由人决定时机。做完一个 PR 该停下来说「这一层已经就绪，要推吗」，而不是推完再汇报。

## 停损条件（宁可停，不要绕）

- **M1 的顺序或隔离语义测试写不出来** → 停，回改 [ADR 0002](docs/adr/0002-channel-is-a-logical-lane.md)，不写 bison。
- **M1 的语义测试在 SQLite 上有任何一条变红** → 不进 M3。
- **第二个抓取器要改核心才能接入** → 停，重看「站点边界判据」。
- **任一里程碑超过 1.5 周** → 强制拆，不例外。

## 不要做

| 不要 | 原因 |
|---|---|
| 多进程 / 分布式运输器 | 非目标，接口已留口子 |
| 用 ORM Session 或关系加载执行运输读写 | 队列查询与写入使用显式 Core 语句 |
| Alembic（M2 之前） | 表稳定后再引 |
| entry points 发现子包 | 会是第二套发现机制 |
| 旧 admin 的 API 形状 | 16 条路由全绑旧模型 |
| 序列号 / Resequencer / 乱序窗口 | 已由「单在途」排除 |
| 运行时注册 | 地址标识处理类型，对象是数据 |
| 一次性吃掉多个里程碑 | 前五次的死法 |

## 目录

```
packages/courier/      内核
packages/bison/        应用
docs/specs/            规格（权威）
docs/adr/              决策（权威）
docs/research/         调研与考古（只读参考）
docs/PLAN.md           里程碑与 PR 清单
GLOSSARY.md            术语（权威）
```

## 验证

```bash
uv run pytest                    # 全部测试
uv run ruff check .              # 静态检查
uv run ruff format --check .     # 格式
uv run basedpyright              # 类型检查
```
