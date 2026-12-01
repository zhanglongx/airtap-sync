# airtap-sync 开发计划（v0.2）

> 范围：本期只做 GitLab 仓库同步（跨网电脑在线同步）；文件同步、U 盘介质、托盘常驻仅在架构上预留。
> 未决事项见第 8 节。

---

## 1. 运行模型

```
            网络 A                    跨网电脑                     网络 B
  GitLab-A (13.1.3-ee) <──HTTP──>  airtap-sync  <──HTTP──>  GitLab-B (13.1.3-ee)
                                    ├─ config.toml
                                    ├─ state.db   (SQLite：基准快照、工程映射、运行记录)
                                    ├─ cache/     (裸仓库 + LFS 对象，LRU，≤100G)
                                    └─ reports/   (每次运行的报告)
```

- 命令行程序，由 Windows 任务计划程序（Linux 用 cron/systemd timer）每天早上触发一次。
- 一次运行 = **观察**（两侧 API + `git ls-remote`）→ **规划**（纯函数，三方比较）→ **执行**（fetch / LFS / push）→ **报告**。
- 观察/规划与执行分离，为将来 U 盘模式留出接口，见第 5 节。
- 两端在配置中各有一个简短名字（如 `office`、`lab`），用于冲突分支名、报告和日志；下文用 A、B 指代。

## 2. 核心设计

### 2.1 提交身份

- 程序**从不创建、改写提交**（不 merge、不 rebase、不 cherry-pick），只移动 ref，因此每个提交的 Author、Committer 原样保留。
- Pusher 是同步账号，GitLab 推送事件里显示为同步账号，这是预期行为。
- 分叉时的合并由人完成（合并 `airtap/conflict/...` 分支），合并提交的作者是做合并的人；程序随后把结果原样快进到对端。

### 2.2 分支：三方比较（base / A / B）

每个 ref 记录上次同步成功时的值 `base`。对每个分支（排除 `airtap/` 命名空间）：

| 情况 | 动作 |
|---|---|
| A == B | 已同步，`base := A` |
| A == base，B 新建/前进 | B 是 A 的后代 → 快进 A；否则（B 被改写）→ 冲突 |
| A == base，B 删除 | 删除 A 上的分支 |
| 两边都变化，一方是另一方祖先 | 快进落后一方 |
| 两边都变化，分叉 | 冲突 |
| 一边删除，一边修改 | 修改优先：把修改后的分支推回删除方 |
| 无 base，两边都有且不同 | 按"两边都变化"处理 |

- 正常分支只快进、不强推。GitLab 服务端**不会**拒绝非保护分支上的非快进更新（M1 实测），保护靠三层：规划器判断祖先关系；执行前在缓存里再做一次 `git merge-base --is-ancestor old new`；推送一律带显式 lease：`--force-with-lease=<ref>:<expected>`（创建时 `expected` 为空，表示"必须不存在"；删除时是看到的那个提交）。旧值不符（`stale info`）记为"跳过，下次再试"。
- **冲突**：A 得到 `airtap/conflict/<B名>/<分支>`（B 的版本），B 得到 `airtap/conflict/<A名>/<分支>`（A 的版本）；两侧原分支不动，`base` 不变。

### 2.3 冲突分支

- `airtap/conflict/` 只在冲突时出现，正常同步不会产生。
- 该命名空间归程序所有：分叉持续期间，对方分支变化（包括 rebase）时程序**允许强制更新**冲突分支；"永不强推"只针对正常分支。但只更新**程序自己推过的值**（状态库里记录了每个冲突分支上次推的值）：冲突分支被人改过、或不是程序创建的 → 不动，报告。
- 人工解决（一侧合并冲突分支后，两侧变为相等或祖先关系）后，下次运行先快进，然后自动删除两侧对应的冲突分支（带 lease，只删程序上次推的那个值；被人改过则保留并报告）。
- 冲突分支不参与正常同步；整个 `refs/heads/airtap/` 命名空间都被排除在正常同步之外。
- 冲突没有解决时，每次运行都会再报告一次（退出码 1），直到人工处理。

### 2.4 Tag

- 一侧新建 → 推到另一侧。
- 同名不同提交 → 报告冲突，两侧都不动。
- 删除同步，规则同分支（一侧删除、另一侧仍等于 base → 删除另一侧）。
- 附注 tag 按 tag 对象 SHA 比较（原样推送，SHA 一致）。

### 2.5 工程层

- 映射键：初始化时按 `path_with_namespace`（不区分大小写）配对，之后以两侧**工程 ID 对**为准（存 SQLite）。
- 新工程（一侧有、映射里没有、对端同路径不存在）：在对端逐级创建缺失群组 → 创建工程（**立刻把工程对写入状态库**，这样后面推送失败也不会重复创建）→ **先推源端默认分支**（新工程里第一个被推送的分支会成为默认分支并被保护）→ 推送其余分支/tag/LFS。默认分支已经正确，不需要再设置。
  - 前提：同步账号对父群组的角色 ≥ Maintainer。建子群组需要 Maintainer；Developer 能建出工程但**无法做第一次推送**（GitLab 要求 Maintainer 创建默认分支），会留下空工程。创建前用 `GET /groups?min_access_level=40` 判断，不满足则只报告。顶层群组是否能创建看 `GET /user` 的 `can_create_group`。
  - 群组只复制 name、path、description、visibility；工程只复制 name、path、description、visibility，并开启 LFS。
  - 成员、受保护分支、CI 变量等设置一律不复制；新工程的保护规则用 GitLab 默认值（保护默认分支）。
  - 空工程（没有任何 ref）也会创建。
- 对端已有同路径但未映射（两边各自新建了同名工程）：直接配对，按"无 base"规则合并。
- 默认分支只在新建工程时确定一次（推送顺序决定），之后两侧各自改动只报告，不同步。默认分支那一次推送没成功时，其余分支**不再推送**（否则 GitLab 会把先推上去的分支当作默认分支并保护它）；下次运行时，只要一侧工程仍是空的（没有默认分支）而另一侧有，就同样先推默认分支，推完再校正默认分支。
- 工程删除：只报告，该工程对暂停同步，不重建、不删除对端；之后若另一侧也被删除，自动移除该工程对。
- 工程改名/移动（ID 不变，路径变了）：继续按 ID 对同步，报告中提示两侧路径不一致，是否对齐由人决定。
- 归档工程：跳过并报告（推送会失败）。
- 个人命名空间下的工程（`user/xxx`）：如果当前账号可以正常操作，正常处理；如果无法在别人的命名空间建工程 → 只报告。
- 配置支持 include/exclude 通配符过滤工程。

### 2.6 权限判断（GitLab 的坑）

- 工程列表里的 `permissions.project_access` / `group_access` **只反映直接成员关系**：从父群组继承来的角色不会出现（`group_access` 只看工程所在的直接群组），`permissions` 甚至可能为 `null`，而用户实际是 Owner。
- 因此**以服务端过滤为准**：`GET /projects?min_access_level=30&simple=true` 得到可推送的工程 ID 集合（M1 实测：继承、子群组、群组共享都包含在内）；`permissions` 字段只用于报告里显示角色。`simple=true` 不含 `archived`、`empty_repo`、`lfs_enabled`，需要这些字段时用非 simple 列表或 `archived` 过滤。
- 创建子群组/工程同理：用 `GET /groups?min_access_level=...` 判断对父群组是否有权限，而不是读 `permissions`（规则见 2.5）。
- 管理员 token 视为处处可写（`GET /user` 的 `is_admin`；非管理员**没有**这个字段，按假处理）。管理员列工程时**不能带** `min_access_level`，否则他人个人命名空间下的工程会被漏掉。
- 推送受保护分支是否允许还取决于保护规则，以推送结果为准，失败则报告。

### 2.7 无变化快速跳过

每个工程先用 `git ls-remote 'refs/heads/*' 'refs/tags/*'`（忽略 `refs/merge-requests`、`refs/keep-around` 等）对比 base；全部无变化则**不克隆**。附注 tag 会返回两行：`refs/tags/x`（tag 对象，用于比较）和 `refs/tags/x^{}`（peeled，忽略）。日常大部分工程走这条路径，缓存只为有变化的工程服务。

### 2.8 缓存

- 每个工程对一个裸仓库：`cache/<pair_id>.git`，两个 remote `a`、`b`。
  - refspec：`+refs/heads/*:refs/airtap/a/heads/*`、`+refs/tags/*:refs/airtap/a/tags/*`，`--no-tags`，避免两侧 tag 相互覆盖。
- LFS 对象**不进缓存**：传输时落在 `cache/tmp/` 的临时文件里，上传成功后删除（见 2.9）。缓存里只有裸仓库。
- LRU：SQLite 记录 `last_used` 与大小；每个工程处理完后检查上限，淘汰最久未用的（当前正在用的不淘汰）。上限可配置，默认 100G。单个工程超过上限时允许暂时超出，并在报告中提示。

### 2.9 LFS

- 顺序：先把新增提交涉及的 LFS 对象推到目标端，再推 ref（GitLab 推送时会检查 LFS 对象完整性，缺失则 `pre-receive` 拒绝）。
- **实现：自己用 httpx 实现 LFS batch 协议（basic 传输），不调用 `git lfs`，目标机也不需要装 git-lfs。** 原因（M1 实测，详见 `m1-verification.md`）：git-lfs 配合 `extraHeader` 上传会带两个 `Authorization` 头被拒；配合凭据助手时令牌失效会无限重试；`git lfs fetch` 没有按 oid 取对象的办法，无法只取增量。
- **只搬增量**：单个工程 LFS 可达 8G 以上，且有每天都活跃的 LFS 工程，全量搬运不可接受。流程：
  1. `git rev-list --objects <new> --not --glob='refs/airtap/<对端>/*'`，用 `git cat-file --batch-check` 取小于 1 KiB 的 blob，解析 LFS 指针，得到新增对象（含中间版本）。缓存未命中时 git 历史全量克隆，但 LFS 仍只取增量。
  2. 对目标端 batch `upload`：返回里没有 `actions` 的对象，目标端已有，跳过（连下载都省了）。
  3. 其余对象：从源端 batch `download`，流式写入临时文件并校验 sha256，再 `PUT` 到目标端；成功后删除临时文件。
  4. 再推 ref。
- batch 响应里的 `actions.*.header` 原样使用；单个对象的错误在 200 响应的 `objects[].error` 里；工程关闭 LFS 时 batch 返回 403（与权限不足相同），所以传输前先读工程的 `lfs_enabled`。

### 2.10 认证

- 每侧一个 Personal Access Token（`api` 范围），写在配置文件中。
- git 走 HTTP，通过环境变量（`GIT_CONFIG_COUNT`/`GIT_CONFIG_KEY_n`/`GIT_CONFIG_VALUE_n`，需要 Git ≥ 2.31）注入 `http.extraHeader: Authorization: Basic base64("oauth2:<token>")`：token 不进 URL、不进命令行、不进日志/报告。**只有 Basic 可用**，`PRIVATE-TOKEN` 头和 `Bearer` 对 git HTTP 无效。令牌错误时 git 立即失败（`Authentication failed`）。
- LFS 和 GitLab API 由 httpx 直接访问，同样使用令牌（API 用 `PRIVATE-TOKEN` 头，LFS batch 用同一个 Basic 头）。

### 2.11 其他

- 单实例锁（锁文件），防止任务计划重复触发。
- `--dry-run`：只观察和规划，输出将要做的动作。
- 退出码：0 成功；1 有冲突/需人工处理；2 有错误。方便任务计划程序识别。归档工程、无推送权限、仍处于暂停这类**常态**只记为"跳过"，不影响退出码；工程刚被删除、路径或默认分支刚变化、无法创建对端工程等**需要人决定**的事才记为需人工处理。
- 并发安全：观察和推送之间有人推送 → 带 lease 的推送因 `stale info` 被拒 → 记为"跳过，下次再试"，不算错误。
- `airtap/` 命名空间与同名普通分支的冲突（已有分支 `airtap` 时无法创建 `airtap/conflict/...`，反之亦然，git 的目录/文件冲突）：很少见，按错误报告。
- 报告：每次运行生成 Markdown 和 HTML（同一份内容），列出动作、冲突、暂停的工程、错误。
- 故障隔离：单个工程失败（超时、权限、网络）只记录错误，不影响其他工程。
- 子进程输出：git 输出按字节读取并以 UTF-8 解码（容错），设置 `core.quotepath=off`，避免 Windows 控制台编码问题。
- 代理：httpx 用 `trust_env=False`（需要时 `proxy=<url>`）；git 默认忽略系统代理，做法是给子进程设 `NO_PROXY=*`（和 `no_proxy`）；每侧可单独配置代理（两个网络的代理需求可能不同），做法是 `http.proxy=<url>` 配置并清空 `NO_PROXY`。
- 子模块：只同步代码，不改写 `.gitmodules`；子模块使用绝对 URL 指向某一侧时，在对端可能不可用（已知限制，写入文档）。
- 执行顺序：观察阶段（`ls-remote`，轻量、网络为主）并发，默认 8；执行阶段（fetch/LFS/push）逐个工程串行，**不提供并行选项**：状态库和缓存淘汰都按单线程设计，而每天真正要搬数据的工程只有二十个左右，并行的收益小于风险。
- 超时：git 不设总时长上限（大仓库首次克隆可能很久），用 `http.lowSpeedLimit`/`http.lowSpeedTime` 判断卡死；API 请求设普通超时并重试；LFS 传输用 httpx 的连接/读写超时（按进度，不设总时长）。
- 对端 LFS：源工程有 LFS 对象而目标工程关闭了 LFS 时，通过 API 开启（Maintainer 可以）；实例级禁用 LFS 则报告并跳过该工程（测试实例无法关闭实例级 LFS，未实测）。
- 对端同路径已被占用但同步账号看不到（无权限的私有工程）：创建会失败，报告"路径被占用"。
- 数据目录：状态库、缓存、报告、日志都放在配置文件所在目录下（可配置）；每次运行前备份 `state.db`（保留最近若干份），报告和日志按天数清理。
- 状态库丢失：可重新执行 `baseline` 恢复，代价是上次同步以来的删除无法识别（被删的分支/tag 会从另一侧"复活"），写入文档。

### 2.12 规模（2026-11-26，一侧实例统计）

| 指标 | 数值 |
|---|---|
| 工程 | 886（归档 15、个人命名空间 44、空仓库 141） |
| 代码总量 / LFS 总量 | 325.8 GiB / 31.2 GiB（LFS 集中在 6 个工程） |
| 大小分布 | <10M 521、10–100M 124、100M–1G 154、1–5G 69、>5G 18；最大 18.4 GiB |
| 近 1 / 7 / 30 / 90 天活跃 | 17 / 76 / 111 / 182 个工程，合计 4.7 / 17.5 / 33.7 / 111.3 GiB |

结论：
- 每天真正要搬数据的工程约 20 个，其余靠 `ls-remote` 快速跳过；886 × 2 次 `ls-remote` 串行约 10 分钟以上，所以观察阶段并发。
- 100G 缓存约容纳近 60–90 天的活跃工程，默认值合适。
- 冷门大仓库（5–18G）偶尔有变化时缓存未命中，需要整库克隆，单次可能几十分钟；可以接受，报告中记录耗时。
- 个人命名空间工程由整机恢复而来，两侧都已存在，可正常配对同步

## 3. 命令行

```
airtap-sync config init            # 生成配置模板
airtap-sync config check           # 检查两侧连通性、token、权限摘要、git 版本（≥ 2.31）
airtap-sync baseline               # 整机备份恢复后，用两侧当前状态初始化基准快照
airtap-sync sync [--dry-run] [--project GLOB]
airtap-sync status                 # 上次运行摘要、未解决冲突、暂停的工程
airtap-sync cache {list,gc,clear}
```

`baseline`：按路径配对两侧工程，两侧相等的 ref 写入 base；不相等的 ref 不写 base，之后按"无 base"规则处理（能快进则快进，分叉则冲突），并在报告中列出。

## 4. 配置示例

```toml
[sides.a]
name = "office"
url = "http://gitlab-a.example"
token = "glpat-..."

[sides.b]
name = "lab"
url = "http://gitlab-b.example"
token = "glpat-..."

[projects]
include = ["*"]
exclude = ["sandbox/*"]

[cache]
dir = "cache"
max_size = "100G"
```


## 5. 面向未来的架构约束（U 盘同步、普通文件同步）

U 盘同步和普通文件同步**本期不开发、不排进里程碑**，但下面这些约束本期就要遵守，避免将来推倒重来。

### 5.1 将来的场景

- **U 盘模式**：没有一台机器能同时看到两侧。程序分别在电脑 A、电脑 B 上运行，各自只访问本侧（本侧 GitLab、本侧目录），用 U 盘来回携带"包"。
  - 在 A 上：读取 U 盘上 B 的包 → 应用到 A → 把 A 的变化打包写回 U 盘。到 B 上做相同的事。
  - 因此在 A 上运行时只知道"B 上次被看到时的状态"，而且推送到 B 要延后，到 B 上应用时 B 可能已经又变了。
- **普通文件同步**：同步两个目录，也用 base / A / B 三方比较，但规则不同（较新者胜、冲突另存、删除前进 trash）。

### 5.2 本期必须遵守的约束

1. **规划只依赖快照，不依赖连接**。`planner` 的输入是 `(base, A 快照, B 快照, 祖先关系查询)`，不直接调用 GitLab 或 git。在线模式下快照是实时的；U 盘模式下对端快照来自包里的清单。
2. **动作是声明式、可序列化的数据**（如 `FastForward(side, ref, old, new)`、`DeleteRef(side, ref, expected)`），每个动作都带"期望旧值"。执行时如果目标端的当前值和期望旧值不一致，就跳过，下次重新规划。在线模式下这能处理推送竞争；U 盘模式下，到对端应用时同样靠它重新校验。
3. **"端"是接口，不是 GitLab 本身**。把对一侧的操作抽象成 `Side`：列工程、列 ref、取对象到缓存、带 CAS 更新 ref、推 LFS 对象、建群组/工程。本期只实现 `GitLabSide`。将来 U 盘模式下，对端由"包"代表：取对象就是读 `git bundle` 和 LFS 文件，推送就是写包。
4. **base 只在两侧都确认后推进**。在线模式下推送成功即确认。U 盘模式下要等对端应用成功后、下一个包带回确认才推进。状态表的设计要能表达"已发给对端、尚未确认"，本期可以不用这个状态，但字段要预留。
5. **状态与配置分离**。配置（含 token）只在本机，永远不写进将来的 U 盘包；状态库里有工程对标识和两端名字，将来用来校验包是不是发给本配对的。
6. **通用部分和 git 专用部分分开**。运行框架（锁、运行记录、报告、退出码、配置加载、日志）放在 `core`，GitLab 同步放在 `gitsync`。将来新增 `filesync` 时复用 `core`，不复制代码。
7. **报告和事件模型通用**。事件统一用（端、对象、动作、结果、说明）描述，不写死"工程/分支"，文件同步也能用同一份报告。
8. **缓存条目可"钉住"**。U 盘模式下对端拿不到的对象只能从本地缓存取，"已发出、未确认"的内容不能被 LRU 淘汰。本期 `cache_entry` 预留 pinned 字段，淘汰逻辑跳过被钉住的条目。

### 5.3 刻意不做的事

- 不为 U 盘模式提前写包格式、bundle 生成等代码。
- 不把 git 规则和文件规则硬凑成一个通用规划器。两者只共享"base + 两侧快照 → 声明式动作"这个形状，规则各写各的。

## 6. 代码结构

```
src/airtap_sync/
  __init__.py        # __version__ via importlib.metadata
  cli.py             # argparse 入口
  core/
    config.py        # TOML 加载与校验（dataclass）
    state.py         # SQLite 连接与通用表：run, event, pair_meta
    report.py        # 事件 -> Markdown/HTML
    lock.py
    proc.py          # 子进程封装（超时、字节输出、UTF-8 容错解码、环境变量注入）
  gitsync/
    gitlab.py        # GitLab v4 API 客户端（分页、权限、群组/工程创建）
    git.py           # git 命令（认证、代理通过环境变量注入）
    lfs.py           # LFS batch 协议客户端（httpx）、指针解析
    side.py          # Side 接口 + GitLabSide
    state.py         # project_pair, ref_base, conflict_ref, cache_entry
    observe.py       # 生成两侧快照
    actions.py       # 声明式动作（带期望旧值）
    planner.py       # 纯函数：引用快照 + base -> 每个 ref 的计划（RefPlan）
    project_planner.py  # 纯函数：两侧工程/群组快照 + 已有工程对 -> 配对、新建、暂停、跳过
    executor.py      # 执行动作，结果回写为事件
    cache.py         # 裸仓库管理与 LRU
    baseline.py
tests/
  unit/              # planner 穷举表格测试、config、state
  integration/       # 本地裸仓库（file://）+ 假 GitLab API
  e2e/               # 两个 gitlab-ee:13.1.3 实例（标记 slow，默认不跑）
```

依赖尽量少：标准库（`tomllib`、`sqlite3`、`argparse`、`subprocess`）+ `httpx`。开发依赖：`pytest`、`ruff`、`pyinstaller`。

## 7. 里程碑

| 阶段 | 内容 | 产出 |
|---|---|---|
| M0 骨架 | `pyproject.toml`、ruff 规则、pytest、CLI 空壳、版本号、CHANGELOG、日志、`core` 框架 | 可运行 `airtap-sync --version` |
| M1 验证 ✅ | 在测试 GitLab 上验证：群组/工程创建权限、`min_access_level` 行为、PAT 走 git HTTP、`http.extraHeader` 对 LFS 生效、LFS 完整性检查、`git lfs fetch/push` 参数、大仓库 HTTP 推送限制、Windows 长路径 | [验证记录](m1-verification.md)（已据此调整设计；Windows 长路径留到最后在 Windows 上测） |
| M2 基础层 ✅ | config、gitlab 客户端、git 封装、state.db，以及 `config init` / `config check` | 单元测试 + 本地裸仓库集成测试；`config check` 已在两个测试实例上验证 |
| M3 规划器 ✅ | actions + planner（引用）+ project_planner（工程）+ 全情况表格测试 | 覆盖第 2.2–2.5 节所有情况；引用规划另有穷举不变量测试（任何输入组合下：每个动作都带期望旧值、删除只删未变化的值、执行后再规划不再有动作） |
| M4 执行与缓存 ✅ | Side/GitLabSide、executor、cache、LFS 客户端、快速跳过 | 集成测试（本地裸仓库 + 假 LFS）；另有对两个测试实例的端到端测试（`pytest -m slow`，初始复制含 LFS/tag/中文分支、双向增量、删除、冲突及解决均已跑通） |
| M5 工程层 ✅ | 发现、新建群组/工程、改名/删除报告、`baseline` 命令 | 集成测试（内存版 GitLab + 本地裸仓库）；对测试实例的真机运行（baseline → dry-run → sync → 再 sync 无新动作）和端到端测试均已通过 |
| M6 运维 ✅ | dry-run、锁、报告、退出码、`status`、`cache` 子命令、任务计划程序说明 | [使用说明](../README.md)；命令行端到端测试（内存版 GitLab） |
| M7 发布（进行中） | PyInstaller 单 exe（Windows + Linux）、e2e 验证 | 0.2.0。Linux 单文件可执行已打包并验证（`packaging/build.py`；`--version`、`config check`、`sync`、`status` 均已用二进制跑过）；Windows exe 与上面的清单留到最后 |

M1 依赖测试 GitLab；在环境就绪前可先做 M0、M2、M3（规划器是纯函数，不依赖服务端）。

## 8. 未决事项

暂无阻塞开发的未决事项。M1 已完成（见 [m1-verification.md](m1-verification.md)），尚未验证的是：

- **Windows**（按约定留到最后，需要在 Windows 上完成下面的清单）。说明：缓存是裸仓库、从不检出工作区，所以 Windows 的长路径限制基本不涉及仓库内容，只与数据目录本身的深度有关。
- 生产环境同步账号的实际角色和保护分支规则；生产环境的吞吐；实例级禁用 LFS 时的表现。

**Windows 验证清单**（Linux 上已验证全部功能和打包；以下是只能在 Windows 上确认的点）：

1. 构建：`python -m venv .venv`，`.venv\Scripts\pip install -e ".[dev]"`，`python packaging\build.py`，得到 `dist\airtap-sync.exe`；`airtap-sync.exe --version` 能显示版本号（`--copy-metadata` 生效）。
2. `config init` / `config check`：Git for Windows 版本 ≥ 2.31；认证头通过 `GIT_CONFIG_COUNT` 环境变量注入能生效；`GIT_ASKPASS`、`NO_PROXY` 等空值环境变量不出问题；**故意写错令牌**，确认 git 立即失败而不是弹出 Git Credential Manager 的窗口。
3. `baseline`、`sync --dry-run`、`sync` 对两个测试实例的完整流程；`pytest -m slow` 的端到端测试。
4. 单实例锁（`msvcrt` 分支）：同时启动两个实例，第二个应立即退出并提示；`cache gc/clear` 在同步运行时被拒绝。
5. `cache clear` 能删除 git 只读的对象文件；中文控制台显示正常；重定向到文件时是 UTF-8。
6. 任务计划程序：按 [README](../README.md) 建任务，确认能运行、退出码 1/2 的含义、日志和报告落在预期目录。
7. 数据目录放在较深的路径下也能工作。

## 9. 测试环境

两个 13.1.3-ee 测试实例，可以随意操作。地址和 root 令牌在仓库根目录的 `gitlab-test`（已加入 `.gitignore`，不入库）。`scripts/seed_test_gitlab.py` 会创建普通用户 `airtap-sync`（同步账号）、模拟令牌（写入 `sync-tokens-test.json`，不入库）和一套权限测试数据，可重复执行。
