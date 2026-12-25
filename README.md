# contact-manager

面向 LLM 工具调用的多用户通讯录，提供远程 MCP Server（Streamable HTTP）和 CLI 两种接口。
**每个请求携带 Bearer 令牌，所有查询自动限定在该令牌对应的行所有者范围内。**

> **状态：已实现。** 模型、schema、MCP 工具、CLI 与测试套件都已落地。本文件描述的是
> 实际行为，不是计划。设计推导与实测记录见 `.claude/plan/`（该目录不进版本库）。

一份代码、两种部署身份模式：**standalone**（本服务自己签发不透明令牌）或
**console**（共享 OAuth 2.1 发行者签发短期 JWT，本服务本地验签）。两种模式下
`user_id` 都是同一个**不透明文本键**，没有投影表。

## 技术栈

- **Python 3.12+**
- **rhosocial-activerecord** — ActiveRecord 模式 ORM
- **rhosocial-activerecord-postgres** — PostgreSQL 异步后端（psycopg3）
- **MCP SDK v2**（`MCPServer`）— Streamable HTTP 传输
- **rhosocial-agentplane[mcp]** — 身份安全核（JWKS 验签）与 MCP 装配
  （`auth_settings` / `build_mcp_app` / `ScopeEnforcement` / PRM）
- **pypinyin** — 拼音转换，在 Python 侧算好落库（不引入 Postgres 扩展）
- **Pydantic** — 模型校验

## 与 schedule-manager 的关系

**两个独立服务、各自独立的数据库表。** 通讯录的领域代码与日程管理重合度约两成；
`db.py` / `identity.py` / `errors.py` 这类项目自有代码各自维护，而**身份与 MCP 装配
不再逐字复制**——两侧都用 `rhosocial-agentplane` 的同一套安全核与 `build_mcp_app`，
PRM、按工具 403 与请求体上限只有一份实现。

两者可能指向**同一个数据库、同一个 schema**，因此所有表名带 `cm_` 前缀：

| | 表 |
|---|---|
| contact-manager | `cm_users` / `cm_api_tokens` / `cm_api_token_scopes` / `cm_contacts` / `cm_contact_points` |
| schedule-manager | `sm_users` / `sm_api_tokens` / `sm_api_token_scopes` / `sm_schedules` |

直接后果：

- standalone 模式**开户要开两次，令牌有两枚**。一个服务里的账户对另一个不可见。
- **令牌不通用。** standalone 下 `User.resolve_token` 只读 `cm_api_tokens`，另一个
  服务签发的令牌在这里必然 401；console 下由令牌的 `aud` 区分服务。
- **任何一侧都不得 JOIN 或子查询进另一侧的表。** 用户过滤是本服务表的属性，
  对别人拥有的行一无所知。
- 索引名是 schema 级的（约束名不是），所以索引同样带前缀。

## 核心设计：身份如何隔离

```
HTTP 请求
  BearerAuthBackend
    ├─ console:    agentplane JwtTokenVerifier（JWKS 本地验签，asymmetric only，aud 逐字比对）
    └─ standalone: SdkTokenVerifier → User.resolve_token()（哈希查库 + 校验）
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
「写联系方式前必须先解析联系人」「联系方式只能经联系人读取」「不得越出 `cm_`
命名空间」「不得给姓名加唯一约束」「`user_id` 不带外键」。

## 身份模式

`RHOSOCIAL_CONTACT_IDENTITY_SYSTEM` 只能选一个；另一种模式的坐标出现即启动失败，不会被忽略。

| | `local`（standalone） | `agentplane`（console） |
|---|---|---|
| 凭据 | `cm_api_tokens` 里的不透明令牌 | Keycloak JWT，本地验签 |
| 验签器 | `ApiTokenCredentialSource` | `AsyncJwksCache` + `JwtTokenVerifier` |
| 行所有者 `user_id` | 本地生成的 UUID | 令牌的 `sub` |
| 请求路径上的 `cm_users` / `cm_api_tokens` | 必需 | **不使用** |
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

**行所有者是文本，两种模式共用一个列类型**：console 存令牌 `sub`，standalone 存本地
生成的 UUID。**没有投影表**把 `sub` 映射到本地用户行——需要显示名时读目录快照，不维护
第二份目录。因此 `cm_contacts.user_id` / `cm_contact_points.user_id` **不带**
`REFERENCES cm_users(id)`：加了外键，console 部署就得为每个 Keycloak subject 建一行
本地账户，正是投影表的变体。

## 数据模型

| 表 | 关键列 | 说明 |
|---|---|---|
| `cm_users` | `id` 是 **TEXT** 主键（应用生成 UUID）、`username` 唯一、`is_active` | standalone 模式的本地目录。销户是停用不是删除 |
| `cm_api_tokens` | `token_hash` 唯一、`revoked_at`、`expires_at` | `user_id` **TEXT** → `cm_users` `ON DELETE RESTRICT`；仅 standalone 使用 |
| `cm_api_token_scopes` | 复合主键 `(api_token_id, scope)` | `ON DELETE CASCADE`（子集合无独立含义） |
| `cm_contacts` | `user_id` **TEXT**（无外键）、`name_normalized`、`name_pinyin`、`tags` JSONB | 软删除；`birthday` 是 `DATE`（实测往返为 `datetime.date`） |
| `cm_contact_points` | `user_id` **TEXT**（无外键）、`kind`、`value`、`is_primary` | → `cm_contacts` `CASCADE`；**硬删除** |

`ON DELETE` 语义按关系性质区分：指向 `cm_users` 的 `cm_api_tokens.user_id` 用
`RESTRICT`（承载独立数据），子集合用 `CASCADE`（父没了就是垃圾）。`cm_contacts` /
`cm_contact_points` 的 `user_id` 是行所有者，**没有外键**——见上文「身份模式」。

**没有 `cm_contact_groups` 表。** RFC 6350 的 `CATEGORIES`（§6.7.1）是卡片上的一个
逗号分隔多值**属性**，等价于 `cm_contacts.tags`；RFC 里另一个「组」概念
`KIND:group` + `MEMBER` 是「组本身是个实体、有自己的 TEL 和 EMAIL」（邮件列表），
不是「把张三归进同事这个文件夹」。延后条件写在 `AGENTS.md`。

**姓名不加唯一约束。** 通讯录里有两个张伟是真实且常见的情况，硬约束会把合法数据
挡在库外。改为创建时先查同名，在返回值里带 `possible_duplicates` 供调用方判断。

> **本项目不做数据库迁移** —— DDL 即 schema，携带旧结构的库不会被就地升级。
> 所有语句都是 `IF NOT EXISTS`。列类型变更（如 `user_id` 由整数改为文本）通过
> `CreateSchema.down` 再 `up`（或测试夹具的 `drop_all` + `create_all`）重建 schema
> 生效，不做 `ALTER`。

## 令牌设计（standalone）

```
生成:  cm_<32 bytes urlsafe>          仅签发时出现一次
存库:  sha256(token).hexdigest()       CHAR(64) UNIQUE
```

存哈希不存明文；用 SHA-256 而非 bcrypt/argon2（256 位高熵随机串，无抗暴力破解
需求）；不透明而非 JWT。论证见 `AGENTS.md` 硬规则 5 与 8。

console 模式不签发本地令牌：凭据是中心发行者签发的短期 JWT，本服务只做本地验签
（JWKS 缓存 + `kid` miss 单次刷新，**请求路径不回源 issuer**），算法只接受非对称
（`HS*` 一律拒绝）。

## 配置

```bash
cp .env.example .env
psql -h <host> -p <port> -U <user> -d postgres -c 'CREATE DATABASE contact_manager_db'
contact-manager-setup-db
```

`setup-db` 建的是**表**，不是数据库——数据库本身要先存在。

| 变量 | 说明 |
|---|---|
| `RHOSOCIAL_CONTACT_DB_HOST` / `_PORT` / `_NAME` / `_USER` / `_PASSWORD` | 数据库连接 |
| `RHOSOCIAL_CONTACT_IDENTITY_SYSTEM` | `local`（默认）或 `agentplane` |
| `RHOSOCIAL_CONTACT_IDENTITY_OAUTH_ISSUER` / `_AUDIENCE` / `_JWKS_URI` | console 模式的发行者、受众（默认 `contact`）、密钥地址（默认 issuer + Keycloak 路径） |
| `RHOSOCIAL_CONTACT_IDENTITY_RESOURCE` | console 模式的 RFC 8707 资源标识，默认 `RHOSOCIAL_CONTACT_PUBLIC_URL` + `/mcp` |
| `RHOSOCIAL_CONTACT_TOKEN` | standalone 本地调用者的 Bearer 令牌（明文仅此一份，库里只存哈希） |
| `RHOSOCIAL_CONTACT_TOKEN_FILE` | 令牌文件路径，**优先于** `RHOSOCIAL_CONTACT_TOKEN`；可 `chmod 600` |
| `RHOSOCIAL_CONTACT_BIND_HOST` / `_BIND_PORT` | 远程服务监听地址，默认 `127.0.0.1:8000` |
| `RHOSOCIAL_CONTACT_PUBLIC_URL` | 对外可达 URL，即 OAuth 资源标识；非本地必须 HTTPS |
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
管理命令 `user open|close`、`token issue|revoke|list` 只走 CLI，**绝不上网络**——
它们用来签发与吊销凭据，要求令牌是循环依赖，凭本地访问授权。CLI 整体是
**standalone 模式的界面**：console 模式下它直接拒绝运行（退出码 1，错误码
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

| 文件 | 需要数据库 | 数量 | 覆盖 |
|---|---|---|---|
| `test_offline.py` | 否 | 54 | 身份上下文、生成 SQL、DDL、校验、拼音派生 |
| `test_identity.py` | 否 | 33 | 身份模式选择、凭据源选择、`sub` 键控行、文本列 DDL |
| `test_scopes.py` | 否 | 45 | ASGI 级 401 / 按工具 403、PRM、manifest、探针、请求体上限 |
| `test_manifest.py` | 否 | 7 | AppManifest 契约：权限命名空间、URL 字段、校验 |
| `test_live.py` | 是 | 50 | 账户、凭据、CRUD、联系方式、搜索、隔离矩阵 |
| `test_cli.py` | 是 | 29 | 真实子进程：信封、退出码、跨用户拒绝 |
| `test_vcard.py` | 否 | 69 | vCard 编解码：转义、折行、结构化 N/ADR、映射与往返 |

```bash
pytest tests/ -v
```

数据库不可达时后两个**跳过**而非失败，`test_offline.py`、`test_scopes.py` 与
`test_manifest.py` 任何环境都能跑。`test_cli.py` 约 4 分钟——每个用例一个真实子进程，
每次都要付冷启动导入的代价。

`test_live.py` 与 `test_cli.py` 会 drop 并重建全部 `cm_` 表，**把它们指向一个临时库，
不要指向生产库**。`test_cli.py` 另有一个 module 级 fixture 补建 schema，因为
`test_live.py` 在每个用例结束时把表删了，而 pytest 按文件名字母序执行。

隔离矩阵里第二张被拥有的表带来一类单表项目不会有的缺陷，用例清单见
`.claude/rules/testing.md` 的「Cases this project adds」。

## 目录结构

```
src/contact_manager/
├── config.py       # DB / 服务端 / 身份模式配置
├── tables.py       # 全部表名与索引名，cm_ 前缀的唯一来源
├── db.py           # 连接池装配
├── errors.py       # 领域异常 + ConfigurationError
├── identity.py     # current_user_id()，身份唯一出口（文本键）
├── credentials.py  # 唯一凭据源：cm_api_tokens（local）或 JWKS（agentplane）
├── auth.py         # 每个工具所需 scope（MCP_TOOL_SCOPES）
├── models/         # base.py / user.py / token.py / contact.py / contact_point.py
├── schema/         # queries.py（命名查询）/ migrations.py / _column.py
├── vcard/          # RFC 6350 互操作：text.py / property.py / card.py / values.py / mapping.py / service.py
├── manifest.py     # /.well-known/agent-app.json 的 Pydantic 契约
├── mcp_server.py   # Streamable HTTP（agentplane 装配 + 工具）
├── cli.py          # CLI 入口（仅 standalone 模式）
└── setup_db.py     # 建表
```

## 许可证

MIT
