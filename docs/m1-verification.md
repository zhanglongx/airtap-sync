# M1 验证记录

> 日期：2026-12-01。环境：两个 GitLab 13.1.3-ee（`172.16.1.221:8081/8082`，docker，空实例起步），git 2.43.0、git-lfs 3.4.1、Linux。
> 同步账号 `airtap-sync` 是普通用户，由 `scripts/seed_test_gitlab.py` 创建并造数据（拓扑见脚本头部注释）。
> 结论摘要：核心设计可行，但有 **3 处设计需要调整**（认证方式、LFS 实现方式、推送/新建工程的细节），见末尾"对设计的影响"。

## 1. 验证项总览

| 计划中的 M1 项 | 结果 |
|---|---|
| 群组/工程创建权限 | 已验证，规则见 2.2 |
| `min_access_level` 行为 | 已验证，含继承权限，见 2.1 |
| PAT 走 git HTTP | 已验证：只能用 `Authorization: Basic`，见 2.3 |
| `http.extraHeader` 对 LFS 生效 | **不可用**：git-lfs 上传会带两个 `Authorization` 头，被拒（400），见 3.1 |
| LFS 完整性检查 | 已验证：LFS 对象缺失时 `pre-receive` 拒绝，见 3.4 |
| `git lfs fetch/push` 参数 | 已验证，**无法满足"只搬增量"，改用自实现**，见 3 |
| 大仓库 HTTP 推送限制 | 1 GiB 单对象推送成功，无大小限制，见 4 |
| Windows 长路径 | **未验证**，留到最后在 Windows 上测 |

## 2. GitLab API 与权限

### 2.1 工程/群组列表

- `GET /projects?min_access_level=30`（同步账号）：返回直接成员、继承自群组（含子群组 `g-maint/sub/p2`、`g-maint/sub/deep/p3`）、通过群组共享（`g-hidden/p1`）、项目直接成员（`g-hidden/shared`、`alice/personal`）的工程；不含 Reporter 角色（`g-report/p1`）、公开但非成员（`g-public/p1`）、不可见（`g-hidden/nope`）。归档工程**会**返回。
- 这些工程的 `permissions` 字段：继承来的子群组工程两项都是 `null`；通过群组共享的也是 `null`。印证 2.6 节：不能用 `permissions` 判断权限。
- 管理员令牌：`min_access_level=30` 不返回他人个人命名空间的工程（`alice/personal` 缺失）。**管理员令牌列工程时不能带 `min_access_level`**（管理员本来就能看到全部）。
- `simple=true` 的字段里没有 `archived`、`empty_repo`、`lfs_enabled`、`visibility`、`permissions`；有 `namespace.kind`（`group`/`user`，可区分个人命名空间）、`namespace.full_path`、`default_branch`。归档状态要额外获取：`archived=false` 过滤已验证有效（归档工程被排除），或使用非 simple 列表。
- 分页：`per_page=100`，响应头 `x-next-page`、`x-total`、`x-total-pages` 可用；keyset 分页（`pagination=keyset&order_by=id`）也可用。
- `GET /groups?min_access_level=30/40`：包含继承的子群组（`g-maint/sub/deep`）。`GET /groups/:path` 对不可见群组返回 404，群组详情里有 `subgroup_creation_level`（默认 `maintainer`）和 `project_creation_level`（默认 `developer`），每个群组可以单独改。
- `GET /user`：非管理员**没有** `is_admin` 字段（按假处理）；有 `can_create_group`、`can_create_project`。
- 13.1.3 没有"管理员给用户建 PAT"的接口（`POST /users/:id/personal_access_tokens` 返回 404），测试环境用 `POST /users/:id/impersonation_tokens`（scope `api`）；另外通过网页表单建了真正的 PAT，API 和 git HTTP 的行为和模拟令牌一致。

### 2.2 创建权限（同步账号）

| 操作 | 角色 | 结果 |
|---|---|---|
| 建子群组 | Maintainer（含继承，如 `g-maint/sub/deep`） | 201 |
| 建子群组 | Developer / Reporter / 非成员 | 403 |
| 建工程 | Maintainer / Developer（含继承） | 201 |
| 建工程 | Reporter / 非成员 / 别人的个人命名空间 | 400 `namespace is not valid` |
| 建顶层群组 | 普通用户（`can_create_group=true`） | 201，创建者是该群组 Owner |
| 顶层路径已被不可见的群组占用 | — | 400 `path has already been taken`，与"可见且已存在"无法区分，创建前要先 GET |

- 同步账号在父群组里建的工程，`permissions` 里是继承的父群组角色。
- 新建工程：默认 `lfs_enabled=true`、空仓库、`default_branch=null`。`PUT /projects/:id lfs_enabled=false|true` 对 Maintainer 有效。

### 2.3 git HTTP 认证

| `http.extraHeader` 取值 | 结果 |
|---|---|
| `PRIVATE-TOKEN: <token>` | 失败（401） |
| `Authorization: Bearer <token>` | 失败（401） |
| `Authorization: Basic base64(<任意用户名>:<token>)` | 成功（`oauth2`、账号名、`x` 都行） |

- 令牌通过 `GIT_CONFIG_COUNT/KEY/VALUE` 环境变量传入，`git ls-remote`、`fetch`、`push` 均验证成功；令牌错误时 0.2 秒内失败（`Authentication failed`）。
- 工程 URL 里 `http_url_to_repo` 与访问地址一致（测试实例的 `external_url` 配置正确），程序仍按计划用配置里的 `url` 拼地址。

## 3. LFS

### 3.1 `http.extraHeader` + git-lfs 不可用

git-lfs 的 `batch` 请求带 `extraHeader` 成功，但 GitLab 在 batch 响应的 `actions.upload.header` 里原样回显了 `Authorization`，git-lfs 随后的 `PUT` 同时带上 `extraHeader` 和回显的头，共两个 `Authorization`，GitLab 返回 400。

改用环境变量传凭据的 `credential.helper`（`!f() { echo username=oauth2; echo "password=$AIRTAP_TOKEN"; }; f`）后上传正常。**但**令牌错误或过期时，git-lfs 反复调用 `git credential fill/reject`，**无限重试**（40 秒内约 486 次请求，不会自行退出）。因此不能把 git-lfs 命令作为 LFS 传输手段。

### 3.2 git-lfs 命令不满足"只搬增量"

- `git lfs fetch <remote> <ref>`：只取 `<ref>` 末端树里的对象，中间提交里被后续提交替换掉的版本取不到。
- `git lfs fetch --all`：取全部历史，不符合 2.9 节的要求。没有按 oid 取对象的参数（`push` 有 `--object-id`，`fetch` 没有）。
- `git lfs fetch <remote> <tree-oid>` 可以工作：先自己解析新增指针，用 `git mktree` 造一个只含这些指针的临时树，再对它 fetch，得到恰好 3 个对象（含中间版本）。可行但依赖 git-lfs 的内部行为。
- `git lfs push <remote> <ref>`：它靠 `refs/remotes/<remote>/*` 判断对端已有什么，缓存里用 `refs/airtap/...` 命名空间时会列出全部历史对象。`git lfs push --object-id` 可以按 oid 推，但**要求对象在本地存在**，即使对端已经有了。
- 缓存仓库如果执行过 `git lfs install --local`，`git push` 会自动触发 pre-push 钩子上传 LFS 对象，干扰控制；需要 `GIT_LFS_SKIP_PUSH=1`。

### 3.3 自实现 LFS 传输（已验证原型）

用 httpx 实现 LFS batch 协议的 basic 传输，已在两个实例间跑通：

1. 在缓存仓库里 `git rev-list --objects <new> --not --glob='refs/airtap/<对端>/*'`，加 `git cat-file --batch-check` 取 <1 KiB 的 blob，解析 LFS 指针，得到新增对象 oid/size（含中间版本、已被删除的文件）。
2. 对目标端 `POST .../info/lfs/objects/batch` `operation=upload`：返回里**没有 `actions`** 的对象目标端已有，直接跳过（连下载都省了）。
3. 其余对象：从源端 batch `download` 取 href（流式下载到临时文件，校验 sha256），再 `PUT` 到目标端 upload href。
4. 再推 ref；第二次执行上传步骤时返回空列表（幂等）。

细节：
- batch 响应的 `actions.*.header` 要原样使用（里面已含 `Authorization`），不要再加自己的 `Authorization`。
- 单个对象的错误在 HTTP 200 的响应体里：`objects[].error = {code: 404, ...}`。
- 工程的 LFS 被关闭时，batch 返回 403 `Access forbidden`，和"权限不足"的 403 相同，所以传输前要先读工程的 `lfs_enabled`；Reporter 角色上传 403，下载 200。
- 令牌错误：401，立即失败。

### 3.4 LFS 完整性检查

推送引用了目标端不存在的 LFS 对象的提交，被拒：`GitLab: LFS objects are missing...`（`pre-receive hook declined`）。已验证先传对象再推 ref 可通过；对象已存在时重复上传无副作用。

## 4. 推送、分支与 tag

- **服务端不拒绝非快进**：非保护分支上，`git push --force-with-lease=<ref>:<旧值>` 的非快进更新被服务端接受。普通 `git push` 拒绝非快进是**客户端**检查（`non-fast-forward` / 本地没有对端提交时 `fetch first`）。因此保护靠"规划器 + 执行前本地 `merge-base --is-ancestor` + 显式 lease"。
- `--force-with-lease=<ref>:<期望旧值>`：旧值不符 → `stale info` 被拒（可映射为"跳过，下次再试"）；`--force-with-lease=<ref>:`（旧值为空）表示"必须不存在"，已存在则被拒。删除同理，已验证。
- 保护分支（新建工程的默认分支）：Maintainer 可以快进推送；强推被拒（`not allowed to force push`）；删除被拒（`default branch cannot be deleted`）。13.1.3 的保护分支 API 没有 `allow_force_push` 字段。
- **新工程第一次推送的分支成为默认分支并被保护**：只推 `dev` 时 `dev` 成为默认分支；之后 `PUT default_branch` 可以改，但 `dev` 仍然被保护。所以新建工程要**先推源端的默认分支**。
- **Developer 无法在空工程里做第一次推送**：`A default branch does not yet exist ... Ask a project Owner or Maintainer`（任何分支都不行）。同步账号在父群组里只有 Developer 时，能建出工程但推不进去，会留下空工程。
- 推送失败的消息：Reporter / 归档 / 公开非成员 → `403 You are not allowed to push code to this project.`（归档和无权限的消息相同，归档要靠 API 的 `archived` 字段判断）；不可见 → `not found`。
- 引用名的目录/文件冲突：已存在分支 `airtap` 时无法创建 `airtap/conflict/...`，反之亦然（`failed to update ref`，目录/文件冲突）。极少见，按错误报告。
- `airtap/conflict/<端>/<分支>`：创建、`+` 强制更新、带 lease 删除都可以。
- tag：`git ls-remote` 对附注 tag 返回两行：`refs/tags/x`（tag 对象）和 `refs/tags/x^{}`（指向的提交），比较用 tag 对象，忽略 `^{}` 行；把 `refs/airtap/a/tags/x` 推到对端后 tag 对象 SHA 一致。同名 tag 指向不同提交：普通推送被拒（`already exists`）；带 lease 删除有效。
- 中文分支名、tag 名：`ls-remote`、`fetch`、`push` 均正常，输出是原始 UTF-8。
- `ls-remote` 带 `'refs/heads/*' 'refs/tags/*'` 过滤即可；空工程返回空输出、退出码 0。

## 5. 代理

- 默认忽略系统代理：给 git 设 `NO_PROXY=*`（同时 `no_proxy=*`）有效；`http.proxy=`（空值）对 git 有效，对 git-lfs 无效（Go 会回退到环境变量）。httpx 用 `trust_env=False`。
- 单侧代理：`http.proxy=<url>` 配置对 git 有效，并且优先于环境变量里的代理，前提是同时清空 `NO_PROXY`。用本地转发代理验证过 `info/refs`、`git-upload-pack` 都经过代理。httpx 用 `proxy=<url>`。

## 6. 吞吐与大小限制（测试环境）

- 测试实例原始 HTTP 吞吐约 1.9 MB/s（上传和下载一致），所以 1 GiB 的 git 推送耗时 10 分 15 秒。生产环境吞吐未知，测试里不要用大文件。
- 1 GiB 随机数据（不可压缩）单个 blob 的 git 推送成功，没有触发任何大小限制（nginx、Workhorse、`receive_max_input_size`）。

## 7. 对设计的影响（已写入 dev-plan.md）

1. **认证**：git 走 `http.extraHeader: Authorization: Basic ...`，不用 `PRIVATE-TOKEN`/Bearer。
2. **LFS 自实现**（httpx，basic 传输），不再调用 `git lfs`；目标机不需要 git-lfs。LFS 对象传完即删，不再进缓存和 LRU（缓存只含裸仓库）。
3. **推送**：显式 `--force-with-lease`（创建时旧值为空）+ 规划器保证快进；更正"服务端拒绝非快进"的说法。
4. **新建工程**：先推默认分支；父群组角色需要 ≥ Maintainer（子群组创建、首次推送都需要）；建好工程后立刻持久化工程对映射，防止推送失败后重复创建。
5. **权限列表**：管理员令牌不带 `min_access_level`；归档状态要额外获取；`is_admin` 缺失按假。
6. **观察**：`ls-remote` 跳过 `^{}` 行；代理规则见第 5 节。
7. 新增一个小边界情况：`airtap` 分支与 `airtap/` 命名空间的目录/文件冲突，按错误报告。

## 8. 未验证

- Windows：长路径（`core.longpaths`）、Git for Windows 下 `GIT_CONFIG_COUNT` 注入、`lock.py` 的 `msvcrt` 分支、PyInstaller 打包。
- 生产环境同步账号的实际角色和保护分支规则。
- 生产环境吞吐、实例级 LFS 被禁用时的表现（测试实例无法关闭）。
