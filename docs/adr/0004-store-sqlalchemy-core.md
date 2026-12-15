# SQLAlchemy Core、共享事务与后端耐久契约

courier 定义 `Store` Protocol。持久化实现接收宿主注入的 `AsyncEngine`，通过 SQLAlchemy 2.0 async **Core** 读写数据库。courier 与 bison 各自拥有自己的表和迁移，不跨 schema join。两者可以在同一个 SQLAlchemy connection/transaction 中完成一次业务原子写入。

**用声明类定义表，用 Core 执行读写。** 每张表的列、约束和索引只在 `DeclarativeBase` 的子类中声明一次。首次安装时，同一份 `MetaData` 生成 DDL，Store 查询使用其中的 `Table` 对象。声明类只描述库表，包裹和凭据继续使用领域模型。当前实现首次安装和版本一致性检查。已有数据库按记录的版本打开，表结构变更须显式迁移。

**首版持久化只支持 SQLite。** `Store` 协议保持方言无关。内建的 `SQLiteStore` 可以使用 SQLite 的事务、锁和快照机制，按 SQLite 部署档案验收。进程内的 `MemoryStore` 继续用于无需持久化的场景。只有出现具体需求时才增加其他数据库后端，各后端须通过同一套运输语义测试和各自的恢复矩阵。

**宿主拥有数据库运行时。** bison 与 courier 共用宿主管理的 SQLite `AsyncEngine` 和连接池。需要共同提交时，宿主显式传递同一事务的 `AsyncConnection`。courier 不创建 engine、不提供默认连接串、不另开数据库。宿主提供不支持的方言时，建表和装配都应明确拒绝。

**每次站点结果都必须统一原子结算。** 父 Receipt、信道 head 推进、全部子包裹与去重、下一跳或重试时间、终态与死信记录必须在同一事务中提交。业务校验拒绝时丢弃全部输出，但提交父 DEAD 与 head 推进；存储/系统失败才整体回滚并保持 head。网络请求、渲染和聊天发送等外部副作用不得放进这个数据库事务；运行时唤醒只能在提交成功后发出。

`Store.settle` 返回**实际写入的父投递状态**（`ParcelStatus`），而不是请求中的状态。例如，请求 `DELIVERED` 但子包裹发生内容冲突，返回 `DEAD`；若连死信都没写成则抛异常，不返回一个虚假的 `DEAD`。以普通返回值表示已处理的业务拒绝，宿主才能在同一事务按真实状态写业务记录，而不会因异常误回滚父死信。

bison 的源调度、内容去重、游标推进与 courier 入队需要原子完成时，由 bison 开启事务并传入 connection。此时 `settle` 返回只表示**在该事务中已写入**，不表示已经提交：宿主仍可回滚，回滚会同时撤销父、子、信道与业务写入。共享事务不意味着共享表结构或跨 schema 查询。

## Considered Options

- **一个实现适配任意 SQL 方言**：SQLAlchemy 能复用查询表达式，各数据库的写锁、快照和崩溃恢复仍需分别设计和验收。首版只为 SQLite 做这份承诺。
- **裸 `sqlite3` / `aiosqlite`**：会形成两套连接、事务与迁移基础设施。
- **用 ORM Session 持久化对象**：队列操作是少量显式 SQL，Session 会引入额外的生命周期、身份映射与懒加载。
- **只做内存实现**：直接丢失重启恢复能力。
- **各包独立提交**：会在父结算与子入队、游标推进与内容入队之间留下崩溃分叉。
- **把跨 schema join 当作组合方式**：破坏包边界；这里需要的是共同提交，不是关系查询。

## Consequences

- Store 的持久契约是**原子提交与声明的耐久性**，不包含某个数据库的 journal 参数。进程崩溃、提交前后崩溃与外部发送后未结算必须分别验收。
- 内建 SQLite 部署档案使用 WAL、`synchronous=FULL`、busy timeout 与短事务，并据此定义恢复测试。这些参数属于 SQLite，而不是 `Store` Protocol。
- 未来替换数据库或 Store 时，必须声明等价的原子性与耐久保证，并替换相应部署档案和崩溃验收；更换后端不自动意味着语义不变。
- 文件、渲染产物等外部资源不能只靠数据库事务获得一致性，必须有独立的发布与对账协议。
- 「零 NoneBot 依赖」（[ADR 0001](./0001-courier-has-no-nonebot-dependency.md)）不受影响；courier 的 schema 仍能独立迁移。
