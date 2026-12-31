# contact-manager

面向 LLM 工具调用的多用户通讯录，提供远程 MCP Server（Streamable HTTP）和 CLI 两种接口。
**每个请求携带 Bearer 令牌，所有查询自动限定在该令牌对应的行所有者范围内。**

> **状态：已实现。** 模型、schema、MCP 工具、CLI 与测试套件都已落地。本文件描述的是
> 实际行为，不是计划。设计推导与实测记录见 `.claude/plan/`（该目录不进版本库）。

一份代码、两种部署身份模式：**standalone**（本服务自己登录与签发不透明令牌）或
**console**（共享 OAuth 2.1 发行者签发短期 JWT，本服务本地验签）。两种模式下
`user_id` 都是同一个**不透明文本键**，没有投影表。

账户、档案、密码凭据与本地令牌表都不再由本项目声明：它们属于 **`rhosocial.user`**，
本服务用该库的命名查询（带 schema）建表、用该库的校验器验凭据。

## 技术栈

- **Python 3.12+**
- **rhosocial-activerecord** — ActiveRecord 模式 ORM
- **rhosocial-activerecord-postgres** — PostgreSQL 异步后端（psycopg3）
- **MCP SDK v2**（`MCPServer`）— Streamable HTTP 传输
- **rhosocial-agentplane[mcp]** — 身份安全核（JWKS 验签）与 MCP 装配
  （`auth_settings` / `build_mcp_app` / `ScopeEnforcement` / PRM）
- **rhosocial-user[web]** — `users` / `user_infos` / `password_auths` / `local_tokens`，
  以及可挂载的登录面（`LocalLoginSurface`）、会话校验器与本地令牌校验器
- **rhosocial-webui** — 共享设计系统（`tokens.css` / `base.css`），由登录面挂载
- **pypinyin** — 拼音转换，在 Python 侧算好落库（不引入 Postgres 扩展）
- **Pydantic** — 模型校验

## 与 schedule-manager 的关系

**两个独立服务、各自独立的 schema。** 通讯录的领域代码与日程管理重合度约两成；
`db.py` / `identity.py` / `errors.py` 这类项目自有代码各自维护，而**身份与 MCP 装配
不再逐字复制**——两侧都用 `rhosocial-agentplane` 的同一套安全核与 `build_mcp_app`，
PRM、按工具 403 与请求体上限只有一份实现。

身份表也共用同一份定义（`rhosocial.user`），但**每个应用用自己的 schema**：本服务默认
`schema=cm`，日程管理用自己的 schema。表名因此不再需要跨服务的 `cm_` 前缀来隔离；
本项目保留历史表名 `cm_contacts` / `cm_contact_points`（重命名不是目的，隔离才是），
而身份表在 schema 内用本名 `users` / `user_infos` / `password_auths` / `local_tokens`。

直接后果：

- **standalone 的账户与令牌属于一个部署**，不再是「每个服务一套」；同一 schema 下的
  两个服务共享账户，跨 schema 则互不相见。
- **任何一侧都不得 JOIN 或子查询进另一侧的表。** 用户过滤是本服务表的属性，
  对别人拥有的行一无所知。
- 索引名是 schema 级的（约束名不是），所以本服务自有索引仍带 `cm_` 前缀；DDL 的
  建表语句本身带 schema 限定。

## 核心设计：身份如何隔离

```
HTTP 请求
  BearerAuthBackend
    ├─ console:    agentplane JwtTokenVerifier（JWKS 本地验签，asymmetric only，aud 逐字比对）
    └─ standalone: rhosocial.user AsyncLocalTokenVerifier（token_hash 查库 + 账户状态复核）
      → 写 auth_context_var（SDK 挂载的 AuthContextMiddleware）
  → 工具执行
      → Contact.query() → current_user_id() → WHERE user_id = <已验证的文本键>
```

三条强制点，覆盖全部读写路径：

| 路径 | 机制 |
|---|---|
| 读 | `UserScopedQuery.__init__` 在**构造期**把身份挂进 `where_clause` |
| 写 | `UserOwnedMixin.prepare_save_data` 覆写 `user_id`（INSERT 与 UPDATE 都覆写） |
| 身份来源 | `identity.current_user_id()`，全项目唯一出口，**两种模式都返回 `str`** |

**接缝选在 `__init__` 而不是各个终结方法**，理由与踩过的坑见 `AGENTS.md` 硬规则 3
与 `.claude/rules/database-conventions.md`。

**跨用户访问表现为 `NOT_FOUND` 而非 `FORBIDDEN`**，避免通过 id 探测他人数据是否存在。

完整规则见 `AGENTS.md`——其中第 9~13 条是本项目相对日程管理**新增**的，分别覆盖
「写联系方式前必须先解析联系人」「联系方式只能经联系人读取」「不得越出本服务的表」
「不得给姓名加唯一约束」「`user_id` 不带外键」。

## 身份模式

`RHOSOCIAL_CONTACT_IDENTITY_SYSTEM` 只能选一个；另一种模式的坐标出现即启动失败，不会被忽略。

| | `local`（standalone） | `agentplane`（console） |
|---|---|---|
| 凭据 | `local_tokens` 里的不透明令牌 | Keycloak JWT，本地验签 |
| 验签器 | `rhosocial.user` 的 `AsyncLocalTokenVerifier` | `AsyncJwksCache` + `JwtTokenVerifier` |
| 浏览器登录 | 挂载 `LocalLoginSurface`（用户名 + 密码，host-only 会话 cookie） | 无（在共享发行者登录） |
| 行所有者 `user_id` | 本地 `users.id`，**以文本写入** | 令牌的 `sub` |
| 本地身份表 | 必需（由本部署建在同一 schema） | **不构建** |
| CLI（业务命令与管理命令） | 可用 | 直接拒绝（没有本地账户行可解析） |
| PRM（`/.well-known/oauth-protected-resource`） | 404（没有授权服务器可指） | 200，列出 issuer、`jwks_uri` 与全部 scope |

规范化环境变量（跨应用只有前缀不同）：

```
RHOSOCIAL_CONTACT_IDENTITY_SYSTEM=local|agentplane
RHOSOCIAL_CONTACT_IDENTITY_OAUTH_ISSUER=…                       # agentplane 必填
RHOSOCIAL_CONTACT_IDENTITY_OAUTH_AUDIENCE=contact               # 默认 contact
RHOSOCIAL_CONTACT_IDENTITY_OAUTH_JWKS_URI=…                     # 默认 issuer + /protocol/openid-connect/certs
RHOSOCIAL_CONTACT_IDENTITY_RESOURCE=https://host/mcp            # 默认 RHOSOCIAL_CONTACT_PUBLIC_URL + /mcp
RHOSOCIAL_CONTACT_PUBLIC_URL=https://host
```

standalone 追加一组（只在 `local` 模式读取）：

```
RHOSOCIAL_CONTACT_DB_SCHEMA=cm                                  # 默认 cm
RHOSOCIAL_CONTACT_WEB_SESSION_SECRET=…                          # 必填；签名会话 cookie
RHOSOCIAL_CONTACT_WEB_SESSION_COOKIE=contact_session            # 默认
RHOSOCIAL_CONTACT_WEB_SESSION_TTL=43200                         # 默认 12 小时（秒）
RHOSOCIAL_CONTACT_WEB_SESSION_SECURE=true                       # 默认由 PUBLIC_URL 的 scheme 推导
RHOSOCIAL_CONTACT_WEB_SESSION_SAMESITE=lax                      # 默认 lax
RHOSOCIAL_CONTACT_WEB_CSRF_COOKIE=contact_csrf                  # 默认
RHOSOCIAL_CONTACT_WEB_CSRF_FIELD=csrf_token                     # 默认
RHOSOCIAL_CONTACT_WEB_LOCALE_COOKIE=contact_locale              # 默认
```

**行所有者是文本，两种模式共用一个列类型**：console 存令牌 `sub`，standalone 存本地
`users.id` 的十进制文本。**没有投影表**把 `sub` 映射到本地用户行——需要显示名时读目录
快照，不维护第二份目录。因此 `cm_contacts.user_id` / `cm_contact_points.user_id`
**不带** `REFERENCES users(id)`：加了外键，console 部署就得为每个 Keycloak subject
建一行本地账户，正是投影表的变体。

## 数据模型

身份表（`rhosocial.user`，由本部署以 schema 建表）：

| 表 | 关键列 | 说明 |
|---|---|---|
| `users` | `id` 自增主键、`session_epoch` | 账户锚点。`session_epoch` 是会话撤销机制：改密码、停用都会前移 |
| `user_infos` | `user_id` 主键 → `users` `CASCADE`、`username` 唯一、`email` 唯一、`status` | 档案行；`status=active|disabled` 是每个校验器复核的列 |
| `password_auths` | `user_id` → `users` `CASCADE`、`secret_hash`、`is_active` | scrypt 自描述格式；轮换追加新行并停用旧行，历史可审计 |
| `local_tokens` | `user_id` → `users` `CASCADE`、`token_hash` 唯一、`scopes`、`expires_at`、`revoked_at` | 不透明令牌；`scopes` 是空格分隔的 RFC 6749 形态 |

本服务自有表：

| 表 | 关键列 | 说明 |
|---|---|---|
| `cm_contacts` | `user_id` **TEXT**（无外键）、`name_normalized`、`name_pinyin`、`tags` JSONB | 软删除；`birthday` 是 `DATE`（实测往返为 `datetime.date`） |
| `cm_contact_points` | `user_id` **TEXT**（无外键）、`kind`、`value`、`is_primary` | → `cm_contacts` `CASCADE`；**硬删除** |

`ON DELETE` 语义按关系性质区分：身份表里的子行（档案、密码、令牌）用 `CASCADE`——
账户没了它们就是垃圾；`cm_contact_points.contact_id` 同样 `CASCADE`。两张自有表的
`user_id` 是行所有者，**没有外键**——见上文「身份模式」。

**没有 `cm_contact_groups` 表。** RFC 6350 的 `CATEGORIES`（§6.7.1）是卡片上的一个
逗号分隔多值**属性**，等价于 `cm_contacts.tags`；RFC 里另一个「组」概念
`KIND:group` + `MEMBER` 是「组本身是个实体、有自己的 TEL 和 EMAIL」（邮件列表），
不是「把张三归进同事这个文件夹」。延后条件写在 `AGENTS.md`。

**姓名不加唯一约束。** 通讯录里有两个张伟是真实且常见的情况，硬约束会把合法数据
挡在库外。改为创建时先查同名，在返回值里带 `possible_duplicates` 供调用方判断。

> **本项目不做数据库迁移** —— DDL 即 schema，携带旧结构的库不会被就地升级。
> 所有语句都是 `IF NOT EXISTS`。列类型变更通过 `CreateSchema.down` 再 `up`
> （或测试夹具的 `drop_all` + `create_all`）重建 schema 生效，不做 `ALTER`。

## 令牌设计（standalone）

```
签发:  secrets.token_urlsafe(32)        仅签发时出现一次，4 条 library 命令之一
存库:  sha256(token).hexdigest()        VARCHAR(64) UNIQUE
校验:  AsyncLocalTokenVerifier.verify() 每次重读 token 行 + 账户行
```

存哈希不存明文；用 SHA-256 而非 bcrypt/argon2（256 位高熵随机串，无抗暴力破解
需求）；不透明而非 JWT。论证见 `AGENTS.md` 硬规则 5 与 8。撤销、过期、停用三类
拒绝都在库校验器里，本服务不写第二份判断。

浏览器会话与 MCP 令牌是**两种不同的凭据**：cookie 只在同源的页面里有效，令牌只在
`Authorization` 头里有效；两者共享的只有它们解析到的账户，以及由此写进每行
`user_id` 的文本键。登录面是本服务挂在**自己 origin** 上的同一个库 router（host-only
cookie、CSRF 双提交、六种语言与 RTL），会话校验器即该面的 `verifier`。

console 模式不签发本地令牌：凭据是中心发行者签发的短期 JWT，本服务只做本地验签
（JWKS 缓存 + `kid` miss 单次刷新，**请求路径不回源 issuer**），算法只接受非对称
（`HS*` 一律拒绝）。console 进程**不会构建任何本地身份对象**：不导入登录面、
不构造账户源、不建令牌校验器。

## 配置

```bash
cp .env.example .env
psql -h <host> -p <port> -U <user> -d postgres -c 'CREATE DATABASE contact_manager_db'
contact-manager-setup-db
contact-manager user create --username alice --password '<secret>'
contact-manager token issue --user <id> --scope contact.contacts:read,contact.contacts:write
```

`setup-db` 建的是 **schema 与表**，不是数据库——数据库本身要先存在。它通过后端 CLI 执行
`contact_manager.models.impl.postgres.migration.CreateSchema`：先 `CREATE SCHEMA IF NOT EXISTS`，再按
依赖顺序建身份表（库命名查询，带 schema）与自有表。

| 变量 | 说明 |
|---|---|
| `RHOSOCIAL_CONTACT_DB_HOST` / `_PORT` / `_NAME` / `_USER` / `_PASSWORD` | 数据库连接 |
| `RHOSOCIAL_CONTACT_DB_SCHEMA` | 本部署的 schema，默认 `cm`；建表与运行期 SQL 都用它限定 |
| `RHOSOCIAL_CONTACT_IDENTITY_SYSTEM` | `local`（默认）或 `agentplane` |
| `RHOSOCIAL_CONTACT_IDENTITY_OAUTH_ISSUER` / `_AUDIENCE` / `_JWKS_URI` | console 模式的发行者、受众（默认 `contact`）、密钥地址（默认 issuer + Keycloak 路径） |
| `RHOSOCIAL_CONTACT_IDENTITY_RESOURCE` | console 模式的 RFC 8707 资源标识，默认 `RHOSOCIAL_CONTACT_PUBLIC_URL` + `/mcp` |
| `RHOSOCIAL_CONTACT_WEB_SESSION_SECRET` | standalone 必填；会话 cookie 的 HMAC 密钥 |
| `RHOSOCIAL_CONTACT_WEB_SESSION_COOKIE` / `_TTL` / `_SECURE` / `_SAMESITE` | standalone 会话 cookie 的名字、寿命（默认 12 小时）、`Secure`、`SameSite` |
| `RHOSOCIAL_CONTACT_WEB_CSRF_COOKIE` / `_FIELD` | standalone 双提交 CSRF 的 cookie 名与表单字段 |
| `RHOSOCIAL_CONTACT_WEB_LOCALE_COOKIE` | 登录页记住的语言选择 |
| `RHOSOCIAL_CONTACT_TOKEN` | standalone 本地调用者的 Bearer 令牌（明文仅此一份，库里只存哈希） |
| `RHOSOCIAL_CONTACT_TOKEN_FILE` | 令牌文件路径，**优先于** `RHOSOCIAL_CONTACT_TOKEN`；可 `chmod 600` |
| `RHOSOCIAL_CONTACT_BIND_HOST` / `_BIND_PORT` | 远程服务监听地址，默认 `127.0.0.1:8000` |
| `RHOSOCIAL_CONTACT_PUBLIC_URL` | 对外可达 URL，即 OAuth 资源标识与登录面 origin；非本地必须 HTTPS |
| `RHOSOCIAL_CONTACT_ALLOWED_HOSTS` / `_ALLOWED_ORIGINS` | DNS rebinding 防护白名单 |
| `RHOSOCIAL_CONTACT_WORKERS` / `_POOL_MAX` | 吞吐；**连接数 = 副本数 × workers × pool_max** |

无品牌前缀的旧名（如 `CONTACT_TOKEN`）在本次发布仍作为别名接受，下个版本移除。

`RHOSOCIAL_CONTACT_TOKEN_FILE` 更安全：导出到环境变量的值在 `/proc/<pid>/environ` 里可见，
文件可以只让本人读。

## 应用清单、健康探针与发现文档

MCP 服务同时发布管理面（`agentplane-console`）需要的三组无认证端点；PRM 由
agentplane 装配提供，不在本仓库里手写：

| 路径 | 回答什么 | 是否访问数据库 |
|---|---|---|
| `/.well-known/agent-app.json` | `AppManifest`：`app_id=contact`、版本、入口、权限、语言、身份绑定 | 否 |
| `/.well-known/oauth-protected-resource` | RFC 9728 文档（console：issuer、`jwks_uri`、全部 scope；standalone：404） | 否 |
| `/livez` | 进程活着、事件循环能响应 | **否**（零 I/O） |
| `/readyz`、`/healthz` | 这个实例现在能不能接请求 | 是（一次 `SELECT 1`） |

standalone 另外回答本进程自己的页面（`/`、`/auth/login`、`/auth/logout`、
`/auth/session`、`/locale`、`/static/webui/*`），其余路径仍交给同一套 agentplane 装配。

`app_id` 是稳定的应用标识，也是权限命名空间的前缀：本服务的 scope 因此是
`contact.contacts:read` / `contact.contacts:write`。`/healthz` 是 `/readyz` 的别名，
保留给已有探针配置。清单由 `contact_manager/manifest.py` 中的 Pydantic 模型生成并校验，
不含任何机密（服务令牌只在管理面一侧）。清单的 `identity.binding` 随部署模式变化：
standalone 是 `opaque_token`，console 是 `token_claims`（带 `audience`）。

scope 改名不保留旧别名（本项目没有兼容策略，也不做迁移）：已签发令牌里存的是旧
scope 名，需要重新签发。

## 工具与命令

MCP 工具（scope 只有 `contact.contacts:read` / `contact.contacts:write` 两个，
`whoami` 不需要任何 scope）：

| 工具 | scope | 说明 |
|---|---|---|
| `whoami` | 无 | 当前用户与令牌 scope |
| `get_contact` | `contact.contacts:read` | 按 ID 查询 |
| `get_contact_card` | `contact.contacts:read` | 联系人 + 全部联系方式，按 kind 分组一次返回 |
| `list_contacts` | `contact.contacts:read` | 分页、筛选、排序 |
| `search_contacts` | `contact.contacts:read` | 姓名 / 拼音 / 公司 / 联系方式 |
| `create_contact` | `contact.contacts:write` | 可内联首个联系方式 |
| `update_contact` | `contact.contacts:write` | 只改传入字段 |
| `delete_contact` | `contact.contacts:write` | 软删除 |
| `add_contact_point` | `contact.contacts:write` | |
| `update_contact_point` | `contact.contacts:write` | |
| `delete_contact_point` | `contact.contacts:write` | 硬删除 |
| `import_vcard` | `contact.contacts:write` | 导入 vCard 4.0（可多张，整批一个事务） |
| `export_vcard` | `contact.contacts:read` | 导出为 vCard 4.0 文本 |

CLI 业务命令：`whoami` / `create` / `get` / `card` / `update` / `delete` / `list` /
`search` / `point add|list|update|delete` / `vcard import|export`。

管理命令 `user create|list|show|activate|deactivate|set-password`、
`token issue|revoke|list` 只走 CLI，**绝不上网络**——它们用来签发与吊销凭据，要求令牌
是循环依赖，凭本地访问授权。这些命令都委托 `rhosocial.user` 的 helper
（`create_user_async` / `set_password_async` / `AsyncLocalTokenIssuer` / `AsyncProfileRecord`），
不再有本服务自己的账户或令牌表实现。

CLI 整体是**standalone 模式的界面**：console 模式下它直接拒绝运行（退出码 1，错误码
`STANDALONE_ONLY`），因为那里没有本地账户行可解析，也没有本地账户可建。

`get_contact_card` 与 `create_contact` 的内联联系方式是刻意设计：让 LLM 建立一个
联系人只调一次工具，而不是「建联系人 → 加手机 → 加邮箱」三次。

## vCard 4.0 互操作（RFC 6350）

`vcard import` / `vcard export`（MCP 对应 `import_vcard` / `export_vcard`）在现有
`Contact` / `ContactPoint` 模型与 vCard 文本之间转换：

| vCard | 落点 |
|---|---|
| `FN` | `Contact.name`（必需） |
| `N`（姓/名/中间名/前缀/后缀） | 解析为结构化值；没有 `FN` 时用它合成姓名 |
| `TEL` / `EMAIL` / `IMPP` / `URL` | `ContactPoint`，一行一个值；`TYPE` 参数存 `label`，`PREF` 决定 `is_primary` |
| `ADR`（邮箱/扩展/街道/城市/省/邮编/国家） | `kind=address` 的 `ContactPoint`；结构化值原样保存在 `value` 中 |
| `CATEGORIES` | `Contact.tags` |
| `ORG` / `TITLE` / `BDAY` / `NOTE` | `company`+`department` / `title` / `birthday` / `note` |
| `UID` / `REV` | 导入时回报，导出时生成（UID 由联系人 id 派生，稳定） |

编解码规则：文本转义（`\` `;` `,` 换行）、参数引号与 RFC 6868 caret、按 75 字节折行
（不切断 UTF-8 多字节字符）、CRLF 输出、接受 LF 输入。只接受 `VERSION:4.0`。

> 模型没有存放 N 各分量、UID、REV 的列：导入会解析它们，导出只写 `FN`（调用方显式
> 传入结构化姓名时也写 `N`）。加列是 schema 决策，不在这一层做。

## 测试

| 文件 | 需要数据库 | 覆盖 |
|---|---|---|
| `test_identity.py` | 否 | 用户名登录 → 会话 → 本地令牌 → MCP `whoami`；停用/撤销/过期拒绝；两种模式的 PRM；console 不构建本地身份；schema 限定渲染；文本所有者键 |
| `test_offline.py` | 否 | 身份上下文、生成 SQL、DDL、校验、拼音派生、scope 表 |
| `test_scopes.py` | 否 | ASGI 级 401 / 按工具 403、PRM、manifest、探针、请求体上限 |
| `test_manifest.py` | 否 | AppManifest 契约：权限命名空间、URL 字段、校验 |
| `test_configuration_shape.py` / `test_no_hardcoded_deployment_values.py` | 否 | 环境名、单一读取点、部署值不得编译进源码 |
| `test_live.py` | 是 | 账户/凭据（走库 helper）、CRUD、联系方式、搜索、隔离矩阵 |
| `test_cli.py` | 部分 | 真实子进程：信封、退出码、管理命令与跨用户拒绝（账户部分需数据库） |
| `test_vcard.py` | 否 | vCard 编解码：转义、折行、结构化 N/ADR、映射与往返 |

```bash
pytest tests/ -q
```

身份相关用例全部离线：standalone 的账户库是内存 SQLite，组合后的 ASGI 应用在本进程
内驱动，不连 PostgreSQL、不联网。数据库不可达时 `test_live.py` 与 `test_cli.py` 的账户
部分**跳过**而非失败。

`test_live.py` 与 `test_cli.py` 会 drop 并重建本部署的全部表，**把它们指向一个临时库**，
不要指向生产库。

隔离矩阵里第二张被拥有的表带来一类单表项目不会有的缺陷，用例清单见
`.claude/rules/testing.md` 的「Cases this project adds」。

## 目录结构

```
src/contact_manager/
├── config.py       # DB（含 schema）/ 服务端 / 身份模式 / standalone 登录配置
├── scopes.py       # APP_ID 与 scope 词汇表（manifest、鉴权、令牌签发共用）
├── tables.py       # 自有表与索引名，cm_ 前缀的唯一来源
├── db.py           # 连接池装配：request_scope（每请求）/ connection（一次性）/ transaction
├── errors.py       # Unauthenticated / ConfigurationError
├── identity.py     # current_user_id()，身份唯一出口（文本键）
├── credentials.py  # console 的 JWKS 校验器 + ScopedVerifier（连接作用域 + SDK 投影）
├── standalone.py   # 登录面 / 会话 / 本地令牌：StandaloneIdentity 与组合 ASGI
├── auth.py         # 每个工具所需 scope（MCP_TOOL_SCOPES）
├── models/         # base.py / contact.py / contact_point.py，并集中库身份模型
│   └── impl/postgres/  # schema.py（SchemaStatements：库命名查询 + 自有命名查询）/ migration.py
├── templates/      # base.html，登录页继承的宿主外壳（六语言、RTL）
├── vcard/          # RFC 6350 互操作：text.py / property.py / card.py / values.py / mapping.py / service.py
├── manifest.py     # /.well-known/agent-app.json 的 Pydantic 契约
├── mcp_server.py   # Streamable HTTP（agentplane 装配 + 工具）
├── cli.py          # CLI 入口（仅 standalone 模式）
└── setup_db.py     # 建 schema 与表
```

## 许可证

Apache-2.0
