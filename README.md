# airtap-sync

在物理隔离的两个网络之间同步 GitLab 仓库（分支、tag、LFS 对象）。
程序运行在**能同时访问两个 GitLab 的电脑**上，每天由任务计划触发一次。

## 它做什么、不做什么

- 通过 GitLab API 发现两端所有工程；对端缺少的群组和工程会自动新建（只复制名称、路径、描述、可见性，并开启 LFS）。
- 同步分支和 tag。程序**从不创建、改写提交**（不 merge、不 rebase），只移动引用，所以每个提交的作者、提交者原样保留；GitLab 的推送事件里显示的是同步账号，这是正常的。
- 分支只做快进，**永不强推**。两边都改了且无法快进（分叉）时，把对方的版本推到 `airtap/conflict/<对端名>/<分支>`，两侧原分支都不动，等人合并。
- 删除会同步（一端删除、另一端自上次同步后没变过 → 删除另一端）。一端删除、另一端有新提交时**修改优先**，会把分支恢复回去并在报告里提示。
- tag 不会被覆盖：同名 tag 两端指向不同对象时只报告冲突。
- 不同步：成员、受保护分支、CI 变量、议题、合并请求、wiki 等一切非代码内容。子模块只同步代码，`.gitmodules` 里若是指向某一端的绝对地址，在另一端可能不可用。

## 准备

**软件**：目标机器上需要 Git ≥ 2.31（Windows 的 Git for Windows 即可），不需要 git-lfs。

**同步账号**：在两个 GitLab 上各建一个普通用户，并各生成一个 Personal Access Token（范围 `api`）。账号权限决定能同步什么：

| 需要做的事 | 账号至少需要 |
|---|---|
| 同步一个已有工程（推送分支、tag） | 该工程的 Developer（受保护分支另看保护规则） |
| 在对端新建工程并完成首次推送 | 对端父群组的 Maintainer |
| 在对端新建子群组 | 对端父群组的 Maintainer |
| 在对端新建顶层群组 | 账号允许创建群组（`can_create_group`） |

没有足够权限的工程会被跳过或报告，不会出错。

## 配置

用 `airtap-sync config init` 生成模板，再填写。配置文件是 UTF-8 的 TOML；**相对路径都以配置文件所在目录为准**。

**配置文件位置**：用 `-c` 指定时只用它；不指定时依次查找

1. 当前目录下的 `config.toml`；
2. 用户配置目录下的 `config.toml`：Windows 是 `%LOCALAPPDATA%\airtap-sync\`，Linux 是 `$XDG_CONFIG_HOME/airtap-sync/`（未设置时为 `~/.config/airtap-sync/`）。

都找不到时程序会列出查找过的路径。`config init` 默认写到当前目录，加 `--user` 写到用户配置目录，加 `-c` 写到指定路径；`config check` 第一行会显示实际使用的配置文件。

状态库、缓存、报告、日志默认都放在配置文件所在目录。Linux 上如果配置放在 `~/.config/airtap-sync/`，建议用 `data_dir` 把数据放到别处（缓存可能很大）。

```toml
[sides.a]
name = "office"                 # 两端各一个简短的名字，用于冲突分支名、报告和日志
url = "http://gitlab-a.example"
token = "glpat-..."
# proxy = "http://proxy-a:8080" # 需要代理才填；不填则忽略系统代理

[sides.b]
name = "lab"
url = "http://gitlab-b.example"
token = "glpat-..."

[projects]
include = ["*"]                 # 通配符，匹配 group/project 路径，不区分大小写，* 也匹配 /
exclude = ["sandbox/*"]

[cache]
dir = "cache"
max_size = "100G"               # 超过后按最近最少使用淘汰
```

可选项（都有默认值）：

| 配置项 | 默认 | 说明 |
|---|---|---|
| `data_dir` | 配置文件所在目录 | 状态库、缓存、报告、日志的位置 |
| `[sync] observe_concurrency` | 8 | 读取各工程引用时的并发数（真正搬数据的执行阶段逐个工程串行） |
| `[network] api_timeout` | 30 秒 | 单次 API 请求超时 |
| `[network] api_retries` | 3 | API 读请求的重试次数 |
| `[network] git_low_speed_limit` / `git_low_speed_time` | 1000 字节/秒 / 60 秒 | git 传输低于该速度持续这么久就判定卡死 |
| `[retention] log_days` / `report_days` / `state_backups` | 30 / 90 / 7 | 日志、报告保留天数；`state.db` 备份保留份数 |

**两端的名字（`name`）确定后不要再改**：冲突分支名和状态库里都包含它们，改了之后程序会拒绝运行。令牌写在配置文件里，请限制文件的访问权限。

## 第一次使用

1. `airtap-sync config check`：检查 git 版本、两端连通性、令牌、账号角色和权限摘要，并实际用 git 访问一个工程。全部显示 `[通过]` 再继续。
2. **两个 GitLab 的数据由整机备份恢复而来**时，先运行 `airtap-sync baseline`：按路径把两端的工程配对，两端引用相同的 ref 写入基准快照；不相同的 ref 不写，之后按“无基准”规则处理（能快进就快进，分叉就生成冲突分支）。baseline 只读取远端，不推送。
   这一步让程序以后能区分“被删除了”和“从未存在过”。
3. `airtap-sync sync --dry-run`：只观察和规划，列出将要做的动作，不改任何东西（本地缓存可能会拉取数据）。
4. `airtap-sync sync`：正式同步。大工程第一次变化时需要整库拉取，可能要几十分钟，这是正常的。

`sync` 和 `baseline` 都支持 `--project GLOB`（可重复）只处理路径匹配的工程，适合先拿一两个工程试。

## 每天自动运行

程序是普通命令行程序，由系统的计划任务每天触发一次即可。同一时间只允许一个实例运行（锁文件），重复触发的会直接退出并提示。

**退出码**：

| 退出码 | 含义 |
|---|---|
| 0 | 成功（没有需要人处理的事） |
| 1 | 有冲突，或有需要人决定的事（工程被删除、路径或默认分支变化、无法在对端创建等） |
| 2 | 有错误（推送被拒、网络、认证等），或无法启动 |

计划任务里看到上次结果为 `0x1` / `0x2` 并不表示程序崩溃，而是这里的 1 / 2，请查看报告。

**Windows 任务计划程序**（每天早上 7:30，请用实际路径替换）：

```
schtasks /Create /TN "airtap-sync" /SC DAILY /ST 07:30 ^
  /TR "\"C:\airtap\airtap-sync.exe\" -c \"C:\airtap\config.toml\" sync"
```

用有权限访问两个网络和配置目录的账号运行任务。

**Linux cron**：

```
30 7 * * *  /opt/airtap/airtap-sync -c /opt/airtap/config.toml sync >> /opt/airtap/cron.log 2>&1
```

**Linux systemd timer**：`airtap-sync.service` 里 `ExecStart=/opt/airtap/airtap-sync -c /opt/airtap/config.toml sync`，`airtap-sync.timer` 里 `OnCalendar=*-*-* 07:30:00`、`Persistent=true`。

## 看结果

- **控制台**：运行结束时输出事件统计，并逐条列出错误、冲突和需人工处理的事项。
- **报告**：每次运行在 `<data_dir>/reports/` 下生成 `report-<时间>.md` 和 `.html`（内容相同），按“错误 / 冲突 / 需人工处理 / 动作 / 跳过”分组。处理时间不短于 30 秒的工程（比如冷门大仓库整库拉取）会多一行“耗时”。
- **`airtap-sync status`**：上次真正同步的摘要、未解决的冲突分支、暂停的工程、缓存用量。
- **日志**：`<data_dir>/logs/airtap-sync.log`，按天轮转；加 `-v` 在控制台输出调试日志。
- **状态库备份**：每次运行前备份 `state.db` 到 `<data_dir>/state-backups/`，保留最近几份。

## 遇到事项怎么办

**冲突（分叉的分支）**。报告里是“冲突”，两端各多出一个冲突分支：A 端有 `airtap/conflict/<B名>/<分支>`（B 的版本），B 端有 `airtap/conflict/<A名>/<分支>`（A 的版本）。

1. 在任意一端克隆或更新工程，把对方的版本合并进来：`git merge origin/airtap/conflict/lab/main`（在 office 端），解决冲突，推送到原分支。
2. 下次同步时，程序先把合并结果快进到另一端，然后自动删除两端的冲突分支。
3. 在冲突持续期间，对方分支再变化（包括 rebase），程序会跟着更新自己创建的冲突分支；如果有人手动改过冲突分支，程序不再动它，只在报告里提示，确认后请手动删除。

**tag 冲突**。同名 tag 在两端指向不同对象，程序不动任何一端。删除你不想要的那一端的 tag，下次同步会把另一端的复制过去。

**工程被删除（暂停）**。一端的工程不见了（或同步账号失去了访问权限），该工程对暂停同步，对端不会被删除或重建；报告里每天提示“暂停中”。要么恢复它（恢复后自动继续），要么把另一端也删掉（两端都不在了会自动移除工程对）。

**路径或默认分支变化**。工程改名、移动或换了默认分支，程序继续按工程 ID 同步，只在变化当次报告一次；是否在另一端也改成一样，由人决定。

**归档工程**、**同步账号对某端没有推送权限的工程**：跳过，只记录在报告的“跳过”里，不影响退出码。

**删除受保护分支失败**。分支在一端被删除时，程序会去删另一端；如果那是受保护分支或默认分支，GitLab 会拒绝，报告里是错误。取消保护（或认为不需要同步这次删除）后处理。

**常见错误信息**：

| 信息 | 原因 |
|---|---|
| `401` / `Authentication failed` | 令牌错误或已失效 |
| 同步账号在 xx 端的群组 … 里不是 Maintainer | 账号在对端父群组里权限不够，无法新建工程（Developer 能建工程但无法完成首次推送） |
| xx 端已有同路径的群组/工程，但同步账号看不到它 | 对端有同路径的私有对象，需要人工处理（给账号授权，或改名） |
| `LFS 访问被拒绝` | 工程关闭了 LFS，且账号无法开启（需要 Maintainer） |
| `LFS 对象 … 在源端不可用` | 源端工程里引用了不存在的 LFS 对象 |
| `引用名冲突` | 已有分支 `airtap`（或 `airtap/…` 下的普通名字）与程序的 `airtap/conflict/` 命名空间冲突 |

## 维护

- **缓存**：`airtap-sync cache list` 查看；`cache gc` 淘汰到上限以内并清理无主目录和残留的临时文件；`cache clear` 清空。缓存只是加速用的，随时可以删除，下次工程有变化时重新拉取。`gc` 和 `clear` 在有同步在运行时会拒绝执行。
- **状态库丢失**：重新执行 `baseline` 即可恢复（按路径重新配对，两端一致的 ref 重新写入基准；也可以从 `state-backups/` 里取最近的备份覆盖 `state.db`）。代价是上次同步以来的删除无法识别：被删的分支和 tag 会从另一端“复活”；已有的冲突分支会成为程序不认识的普通分支，需要手动清理。
- **升级**：状态库带有版本号，版本不匹配时程序会拒绝运行并提示。

## 已知限制

- 只同步代码（分支、tag、LFS 对象）；其他内容、设置、权限不同步。
- 子模块若使用绝对地址指向某一端，在另一端可能不可用。
- 实例级禁用 LFS 时的行为未实测。
- 目前只实现了跨网电脑在线同步；U 盘介质同步和普通文件同步尚未开发（架构上已预留）。

## 开发

用 `make` 最省事（Linux，或 Windows 上的 Git Bash / MSYS2）：第一次运行会创建 `.venv` 并安装依赖。

```
make              # 打包单文件可执行程序到 dist/（在哪个平台上打就得到哪个平台的）
make test         # 单元和集成测试
make lint         # ruff 检查和格式检查；make fmt 自动修正
make clean        # 删除 build/、dist/ 和各种缓存；make distclean 连 .venv 一起删
make help         # 列出所有目标
```

`clean` 和 `distclean` 不会动 `config.toml`、`state.db`、`cache/`、`reports/`、`logs/` 这些运行数据。

不用 make 时，对应的命令是：

```
python -m venv .venv
.venv/bin/pip install -e ".[dev]"      # Windows: .venv\Scripts\pip
.venv/bin/python -m pytest
.venv/bin/ruff check .
.venv/bin/python -m pytest -m slow     # 端到端测试：需要 config-test.toml（两个测试 GitLab）
.venv/bin/python packaging/build.py    # 打包单文件可执行程序到 dist/（在哪个平台上打就得到哪个平台的）
```
