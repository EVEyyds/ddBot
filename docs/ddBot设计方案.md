# ddBot 设计方案(v2 — 需求已确认 + 代码架构设计)

> v0.2 新增:礼物/盲盒/上舰/SC 统计系统,见「附录 A:礼物统计系统设计」。

> 目标:B 站直播间 AI 弹幕回复机器人。用户自带各大平台大模型 API Key,
> 监听弹幕、按规则触发 AI 回复;配极简 Web 页面改配置、看日志;
> 插件式架构,为后期扩展预留。

---

## 一、已确认的需求

| # | 需求 | 结论 |
|---|---|---|
| 1 | 触发方式 | **两种**:① 弹幕包含关键词(可配置的机器人名字,如"ddBot")→ 回复该条弹幕,**整句弹幕完整喂给 AI**;② **随机即时回复**——新弹幕到达时按概率随机选中,**当场立即回复这条最新弹幕**(绝不延时回复历史弹幕) |
| 2 | 运行形态 | **极简 Web 页面**:修改机器人设置/API Key 等配置 + 实时展示日志 |
| 3 | 房间数 | 单房间(v1) |
| 4 | AI 人设 | 用户在 Web 页面自己填写 system_prompt |
| 5 | 反屏蔽 | 不做 |
| — | 登录 | 扫码登录 |
| — | AI 接入 | 用户自带 API:OpenAI 兼容格式(DeepSeek/通义/智谱/Kimi/Ollama/中转站…) + Anthropic 原生 |

---

## 二、进程模型

**单进程,一个 asyncio 事件循环**:FastAPI(Web)和机器人(Bot)跑在同一个 loop 里。
这是极简形态下最稳的结构——Web 改配置直接改内存对象、读日志直接读内存环形缓冲,
不需要进程间通信。(Ayabot 搞双进程 + PID 文件 + 心跳是因为要多房间和崩溃隔离,
单房间用不着。)

```
python main.py
  ├─ 加载 config.yaml
  ├─ 启动 Bot(弹幕连接 + 插件 + 发送队列)
  ├─ 启动 Web(uvicorn, 默认 127.0.0.1:19800)
  └─ 两者共享: config(内存配置对象)、LogBuffer、BotStatus
```

---

## 三、代码架构

### 3.1 目录结构

```
ddBot/
├── main.py                 # 入口:装配一切
├── config.py               # 配置定义/加载/保存/热更新通知
├── state.py                # 共享运行时状态(BotStatus + LogRingBuffer)
│
├── core/
│   ├── danmaku.py          # DanmakuClient:弹幕连接、断线重连、事件归一化
│   ├── outbound.py         # OutboundQueue:发送队列(限流/冷却/截短/重试)
│   └── plugin.py           # Plugin 协议 + PluginManager
│
├── plugins/
│   ├── ai_reply.py         # AI 回复插件:关键词触发 + 随机触发
│   └── __init__.py         # 插件注册表(名字 → 类)
│
├── llm/
│   ├── base.py             # LLMProvider 抽象 + create_provider() 工厂
│   ├── openai_compat.py    # OpenAI 兼容格式
│   └── anthropic.py        # Anthropic 原生格式
│
├── auth/
│   ├── credential.py       # 凭据存取 + 有效性校验
│   └── login.py            # 扫码逻辑(被 Web 与 CLI 共用)
│
├── web/
│   ├── server.py           # FastAPI:API 路由 + 静态页
│   └── static/
│       └── index.html      # 单页面前端(原生 JS,无构建步骤)
│
├── login.py                # CLI 入口:python login.py(终端出二维码)
├── config.yaml             # 用户配置
├── credential.json         # 扫码凭据(自动生成,.gitignore)
└── requirements.txt        # bilibili-api-python / PyYAML / fastapi / uvicorn / aiohttp / qrcode
```

### 3.2 数据流(一张图看懂)

```
B站服务器
   │ WebSocket (bilibili_api.LiveDanmaku)
   ▼
DanmakuClient ──归一化为 Event──▶ PluginManager.dispatch(event)
   │                                  │
   │                    ┌─────────────┴─────────────┐
   │                    ▼                           ▼
   │            ai_reply 插件                  (未来的其他插件)
   │             ├─ 关键词触发: text 含 bot_name → 整句喂 AI
   │             ├─ 随机触发: 新弹幕按概率即时选中(有最小间隔兜底)
   │             ▼
   │        LLMProvider.chat(历史+弹幕) ──▶ 回复文本
   │             ▼
   │        queue.put(OutboundMessage)
   ▼
OutboundQueue(单消费者 worker)
   │  冷却检查 → 长度截短 → 间隔≥3s(防 B 站风控) → 失败重试
   ▼
LiveRoom.send_danmaku() ──▶ B站直播间
```

### 3.3 核心数据结构

```python
# core/plugin.py
@dataclass
class Event:
    type: str              # "danmaku" | "gift" | "guard" | ... (后期扩展)
    uid: int
    uname: str
    text: str              # 弹幕文本;非弹幕事件为 ""
    raw: dict              # B站原始数据(调试用)
    ts: float

    async def reply(self, text: str) -> None:
        """插件发弹幕的唯一入口 → 内部投递到 OutboundQueue"""
```

```python
# core/outbound.py
@dataclass
class OutboundMessage:
    text: str
    reply_uid: int | None    # 触发者 uid:用户冷却 + reply_mid @回复
    priority: int = 0        # 预留:关键词回复可插队
```

### 3.4 各模块职责与关键接口

#### `core/danmaku.py` — DanmakuClient

```python
class DanmakuClient:
    def __init__(self, room_id: int, credential: Credential,
                 on_event: Callable[[Event], Awaitable[None]]): ...

    async def start(self) -> None   # 建 LiveDanmaku,只监听 DANMU_MSG(v1)
    async def stop(self) -> None
```

- 事件归一化:`DANMU_MSG` → `Event(type="danmaku", uid, uname, text)`
- **断线重连**:监听 `DisconnectCallback`,未主动 stop 却断开 → 指数退避重连
  (2s/4s/8s…上限 60s),连接成功后重置;借鉴 Ayabot 的"弹幕静默检测"
  思路,但 v1 只做断线重连,不做静默守卫
- 房间号改动:重启进程即可(配置里标注"改此项需重启")

#### `core/outbound.py` — OutboundQueue

```python
class OutboundQueue:
    def __init__(self, live_room, cfg: OutboundConfig,
                 log: LogRingBuffer): ...

    def put(self, msg: OutboundMessage) -> bool   # 满了返回 False 并记日志
    async def run(self) -> None                    # 常驻 worker 任务
```

worker 循环逻辑(全部参数可配,默认值参考 Ayabot 实测):
1. 取消息 → **用户冷却**(同一 uid 60s 内不再回)
2. **AI 输出清洗**:剥掉模型文本中自带的 `@xxx`(防止 AI 乱 @ 别人)
3. **@关联**:`at_enabled` 开启且带 reply_uid → 发送时传
   `reply_mid=reply_uid`(B 站规范的回复关联,服务端高亮提醒;
   @ 谁由触发者决定,代码传参,与 AI 无关,不占弹幕字数)
4. **长度截短**:>20 字时按句号/逗号切,取放得下的最完整句子(不硬截断)
5. 发送 `LiveRoom.send_danmaku(danmaku, reply_mid=…)`;失败重试 1 次,再失败记日志丢弃
6. 失败信息含"登录失效"特征码 → 置 `BotStatus.needs_login=True`,Web 页面提示重扫
7. 消息间强制间隔 `send_interval`(默认 3s,B 站服务端冷却约 1 条/秒,过密会被静默拦截)
8. 队列容量 20,满了丢最旧(弹幕场景旧消息过期就没价值了)

#### `core/plugin.py` — 插件系统

```python
class Plugin(Protocol):
    name: str
    async def on_event(self, event: Event) -> None: ...
    async def on_start(self) -> None: ...
    async def on_stop(self) -> None: ...

class PluginManager:
    def register(self, plugin: Plugin) -> None
    async def dispatch(self, event: Event) -> None   # 逐个调用,单插件异常
                                                     # 被捕获记日志,不影响其他
```

后期扩展方式:plugins/ 下加文件 + `__init__.py` 注册表加一行 + config.yaml 加开关。核心零改动。

#### `plugins/ai_reply.py` — AI 回复插件(核心业务)

```python
class AiReplyPlugin:
    name = "ai_reply"
    def __init__(self, cfg: LLMConfig, provider: LLMProvider,
                 queue: OutboundQueue): ...

    async def on_event(self, event: Event) -> None
    async def on_stop(self) -> None
```

**弹幕读取与喂给 AI(含发送者身份)**:
- `DANMU_MSG` 事件原生携带发送者 `uid` 和 `uname`,Event 归一化时一并取出
- 喂给模型的消息包裹格式带上身份(上下文记忆也用同一格式):
  `用户"XXX"说: 弹幕原文` —— 整句弹幕完整保留,
  模型可结合用户名语境回答(如叫出观众昵称);UID 不进提示词
  (对生成无用),只在代码内部用于 @回复(reply_mid)和冷却

**回复时 @发送者(@谁完全由代码决定,AI 无权决定)**:
- 用 B 站发弹幕 API 的**规范回复参数 `reply_mid`**:
  `LiveRoom.send_danmaku(danmaku, reply_mid=触发者uid)` —— 由服务端建立
  正式的 @回复关联(弹幕带回复高亮、精准提醒目标用户)。**不是在文本里
  拼 `@昵称`**:文本 @ 依赖昵称精确匹配(带空格/特殊字符的昵称会失效),
  而 reply_mid 按 UID 精准关联,还不占弹幕字数
- `reply_uid` 由插件从弹幕事件里取出,随 OutboundMessage 进队列,
  发送层自动传给 `reply_mid` —— 触发弹幕是谁发的就 @ 谁,代码决定,与 AI 无关
- 参考:底层库 `bilibili-api-python` 的 `LiveRoom.send_danmaku` 原生支持
  `reply_mid` 参数(Ayabot 未使用该参数,属普通文本发送;ddBot 用它,更规范)
- 开关可配(`reply.at_enabled`,默认开);关闭则传 None,退化为普通弹幕
- **AI 的输出里不允许出现 @**:system prompt 明确要求"不要在回复中 @ 任何人";
  发送前代码再做一次清洗,剥掉模型输出中自带的 `@xxx` 片段 ——
  双保险,保证 @ 对象永远是触发弹幕的观众,不由模型决定

**触发逻辑 ① 关键词回复**(弹幕含机器人名字 **或 @机器人账号昵称**):
- `bot_name` 出现在弹幕文本 → **整句弹幕原文完整喂给 AI**(不截取、不改写,
  模型自己理解名字前后的语义;如"ddBot 今天吃什么"或"有谁用过 ddBot 吗"
  都整句作为用户消息)
- 同样附带**群聊上下文窗口**(与随机触发共用,见下)——AI 同时知道
  "大家最近在聊什么"和"这个人点名问了什么"
- 检查用户冷却(默认 60s,Web 可调)→ 通过则异步调 LLM

**触发逻辑 ② 随机即时回复**:
- 每条新弹幕到达时,以 `random_probability`(默认 5%,Web 可调)的概率
  **当场选中这条弹幕并立即触发 AI 回复**——回复的一定是最新的弹幕,
  不存在"翻历史弹幕来回复"的情况
- **多人群聊上下文**:插件维护一个跨用户的"最近弹幕滚动窗口"
  (默认最近 6 条,`group_context_messages` 可调),收录**所有观众**的弹幕,
  每条带用户名标注,如:
  ```
  [群里最近的聊天]
  小明: 这游戏好难啊
  阿花: 主播技术不行咯
  路人甲: 来了个新人
  ```
  随机触发时,把这段群聊上下文 + 当前触发的弹幕**一起**喂给 AI,
  提示词要求"结合直播间里大家的聊天自然地接话"——AI 看到的是
  几个人正在聊的话题,而不是某个人的孤立一句
- **该窗口只做上下文,永远是回复的素材而非回复的目标**:
  触发时机只看"当前这条新弹幕",窗口本身不产生任何定时回复
- 兜底间隔(两条,任一命中即跳过随机):
  - 距上一次**随机**回复不足 `random_min_interval`(默认 60s)→ 不触发
  - 距上一次**关键词**回复不足 `keyword_random_cooldown`(默认 60s)→ 不触发
    (有人刚点过名,机器人就该安静一会儿;关键词触发本身不受任何限制)

**上下文记忆(统一群聊上下文,两种触发共用)**:
- 不做"按人隔离"的对话历史——两种触发都走**同一份跨用户群聊上下文窗口**
  (最近 N 条所有人的弹幕,每条带"用户名"标注,`group_context_messages`
  可调,默认 6 条)
- 关键词触发 = 群聊上下文 + 用户点名的这句;随机触发 = 群聊上下文 + 被选中的
  最新弹幕。AI 始终看得到"直播间里大家最近在聊什么"
- 上下文里也包含机器人自己的回复(AI 能看到自己刚说过什么,避免复读)

**安全(三层防注入,搬 Ayabot 已验证方案)**:
1. 正则预过滤注入模式 → 命中直接回固定话术
2. 弹幕包成 `用户"XXX"说: YYY` 喂模型
3. system_prompt(用户填的人设)末尾自动追加安全底线条款

#### `llm/` — Provider 抽象

```python
# llm/base.py
class LLMProvider(ABC):
    @abstractmethod
    async def chat(self, user_text: str, uname: str,
                   history: list[dict] | None) -> str | None: ...

def create_provider(cfg: LLMConfig) -> LLMProvider   # 按 cfg.provider 工厂分发
```

- `openai_compat.py`:`POST {base_url}/chat/completions`,`Bearer` 认证,
  覆盖 DeepSeek/通义/智谱/Kimi/硅基流动/Ollama/中转站
- `anthropic.py`:`POST {base_url}/messages`,`x-api-key` 头,system 为顶层参数
- 共同防御(照搬 Ayabot `llm_client.py`):端点自动补全、30s 超时、
  非 200 记日志、响应体非 dict/解析异常兜底返回 None(绝不向上抛)
- **热更新**:Web 改了 Key/模型后,插件重建 provider 实例,无需重启

#### `auth/` — 凭据与扫码

- `login.py`(核心逻辑,无 UI 依赖):
  `QrCodeLogin(WEB)` → `generate_qrcode()` → 轮询 `check_qrcode()`
  → 成功后 `Credential(sessdata, bili_jct, buvid3, dedeuserid)` 存 `credential.json`
- CLI(`login.py` 顶层):qrcode 库终端打印 ASCII 二维码
- Web(`/api/login/qrcode`):前端展示二维码图片(`get_qrcode_picture()` 转 base64),
  前端轮询状态
- `credential.py`:`load()/save()/validate()`,validate 调一个轻量 B 站接口实测;
  Bot 启动时校验,失败 → `BotStatus.needs_login=True`,控制台提示 + Web 红条,
  进程不退出,`credential.json` 被重新写入时自动热替换(文件 mtime 轮询)

#### `web/` — 极简管理页

后端(FastAPI,默认 `127.0.0.1:19800`,config 可改端口/监听地址):

| 路由 | 方法 | 作用 |
|---|---|---|
| `/` | GET | 单页面前端(原生 JS + 极简 CSS,无构建) |
| `/api/status` | GET | 连接状态、房间号、今日回复条数、登录状态 |
| `/api/config` | GET/POST | 读/写配置(POST 保存 yaml 并热更新内存对象) |
| `/api/logs` | GET | 拉取日志(`?after=<seq>` 增量拉取) |
| `/api/login/qrcode` | GET | 生成扫码任务,返回二维码 base64 |
| `/api/login/poll` | GET | 轮询扫码状态 |
| `/api/bot/restart` | POST | 重启弹幕连接(改了房间号等需重启项时用) |

- **鉴权**:默认只监听 `127.0.0.1`(本机访问,不设密码);如果改成
  `0.0.0.0`(公网/局域网用),强制要求设置访问密码,接口用简单 token 会话
- **日志**:Python logging → 自定义 Handler 同时写文件(`ddbot.log`,轮转)
  和内存 `LogRingBuffer`(存 1000 条,带自增 seq);前端每 2s 增量拉取渲染

前端单页三个区块:
```
┌────────────────────────────────────────┐
│ 状态栏: ●已连接 房间12345 今日回复87条     │
├──────────────────┬─────────────────────┤
│ 设置表单          │  实时日志(自动滚动)    │
│ · 房间号          │  [INFO] 弹幕: xxx    │
│ · 机器人名字      │  [INFO] AI回复: xxx  │
│ · B站登录 [扫码按钮]│  [WARN] ...        │
│ · API Key/平台/模型│                    │
│ · 人设(多行文本)   │                    │
│ · 触发/限流参数    │                    │
│ [保存配置] [重启Bot]│                    │
└──────────────────┴─────────────────────┘
```

#### `config.py` — 配置(唯一事实来源)

```yaml
bot:
  room_id: 123456          # 直播间号(改后需重启)
  bot_name: "ddBot"        # 触发关键词
  platform: "web"          # 登录渠道预留,固定 web

llm:
  active: "apimart"          # 当前启用的 API 配置名(对应 apis 里的键)
  apis:                      # 多 API 配置,可自由增删,Web 页面可切换
    apimart:                 # ← 配置名(自定义)
      provider: anthropic    # openai_compat | anthropic
      api_key: ""
      base_url: "https://api.apimart.ai/v1"
      model: "glm-5.3-flash"
  temperature: 0.7
  max_tokens: 150
  system_prompt: ""          # 人设,用户在 Web 填

reply:
  keyword_enabled: true       # 关键词触发
  random_enabled: true        # 随机即时触发
  random_probability: 0.05    # 每条新弹幕被随机选中的概率
  random_min_interval_seconds: 60   # 两次随机回复的最小间隔(兜底防连发)
  group_context_messages: 6   # 群聊上下文条数(关键词/随机两种触发共用)
  user_cooldown_seconds: 60
  at_enabled: true            # 回复时 @发送者(代码经 reply_mid 实现)
  max_reply_len: 20

outbound:
  send_interval_seconds: 3.0
  queue_size: 20

web:
  host: "127.0.0.1"
  port: 19800
  password: ""             # 监听非本机地址时必须设置
```

- dataclass 定义 → 加载时逐项校验类型/范围(借鉴 Ayabot `_validate_config_values`)
- 保存:内存对象改 → 原子写回 yaml(tmp + rename)
- 热更新分级:llm/reply/outbound 改完即时生效;`bot.room_id` 标注需重启,
  Web 页面在保存后提示并给"重启 Bot"按钮

#### `state.py` — 共享状态

```python
class BotStatus:            # Web 状态栏数据源
    connected: bool
    needs_login: bool
    room_id: int
    replies_today: int
    started_at: float

class LogRingBuffer:        # 日志缓冲(deque + 自增 seq)
    def append(self, record) -> None
    def after(self, seq: int) -> list[...]
```

---

## 四、关键设计取舍(为什么这么做)

| 决策 | 理由 |
|---|---|
| 单进程单 loop | 单房间场景下双进程带来的 PID/心跳/IPC 复杂度不值;Web 和 Bot 同 loop 后配置热更新、日志展示都是内存操作 |
| 插件只投队列、不发弹幕 | 全站限流唯一入口,多插件并存也不会互相触发风控 |
| 群聊上下文缓冲放插件内 | 随机回复的私有能力:跨用户滚动窗口只做喂模型的素材,不产生回复、不污染核心 |
| 用户冷却放在队列层而非插件层 | 不管未来多少插件触发,冷却兜底永远生效 |
| 无独立数据库体系 | AI 上下文在内存;**弹幕历史存单文件 SQLite**(`data/danmaku.db`,零部署、可按日期查询、Web 页面可直接展示),过期数据自动清理 |
| 前端原生 JS 单文件 | 功能就是一个表单+日志列表,引入 Vue/构建链过度设计 |

---

## 五、开发里程碑

| 阶段 | 内容 | 验收 |
|---|---|---|
| M1 | 配置模块 + 扫码登录(CLI) | 扫码成功,credential.json 生成,validate 通过 |
| M2 | 弹幕连接 + 事件归一化 + 控制台打印 | 能实时看到自己直播间弹幕 |
| M3 | OutboundQueue + ai_reply(关键词触发)+ openai_compat | 弹幕带"ddBot"→ AI 回复出现在直播间 |
| M4 | 随机回复 + 上下文记忆 + 防注入 + 冷却限流完整版 | 连续对话有记忆,刷屏不烧钱 |
| M5 | Web 页面(状态/配置/日志/网页扫码) | 浏览器改 Key 即时生效,看日志 |
| M6 | anthropic Provider + 断线重连打磨 + README | Claude Key 可用,断网自动恢复 |

---

## 附录 A:礼物统计系统设计(v0.2)

### A.1 需求结论(已确认)

| 决策项 | 结论 |
|---|---|
| 金额单位 | 元(total_coin 金瓜子 ÷1000;10 电池 = 1 元) |
| 免费礼物 | coin_type=silver(辣条等)全部忽略 |
| 统计范围 | 普通礼物 + 盲盒 + 上舰(GUARD_BUY)+ SC 醒目留言 |
| 榜单 | 本期不做 |
| PK | 下一期(播报对手数据) |
| 盲盒盈亏 | 入库 + 播报赚/亏多少元(不做玻璃心模式) |
| 连击播报 | 合并:2 秒防抖窗口,键 = 观众uid+礼物名,窗口内重置计时器 |
| 新礼物覆盖 | 金额取自事件自带 total_coin(不依赖价格缓存);价格缓存启动拉取+落盘+每日刷新 |

### A.2 事件与去重(参考 Ayabot 踩坑经验)

- 计账主力 `SEND_GIFT`(JSON,明细完整);`COMBO_SEND` 是连击汇总(无明细)直接跳过;
  新协议 `SEND_GIFT_V2`/`UNIVERSAL_EVENT_GIFT` 灰度中出现时需与旧协议**双向去重**
- 去重键:(uid, tid/rnd 或兜底 name:num:timestamp:index),内存 TTL 窗口 + DB 唯一索引双保险
- 匿名事件(uid≤0,凭据未生效时 B 站抹掉 uid)丢弃并告警
- 盲盒判定:`blind_gift` 字段 / is_blind_box / 名称含"盲盒";
  成本 = blind_gift.original_gift_price × num;开出价值 = blind_gift.gift_tip_price × num;
  **陷阱:total_coin 是付的钱,不是开出价值**
- 上舰:`GUARD_BUY` price×num(金瓜子);SC:`SUPER_CHAT_MESSAGE` price(直接是元)

### A.3 存储(SQLite 同文件扩展)

```sql
CREATE TABLE IF NOT EXISTS gift_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts INTEGER NOT NULL, date TEXT NOT NULL,
    kind TEXT NOT NULL,            -- gift | guard | sc
    uid INTEGER NOT NULL, uname TEXT NOT NULL,
    gift_name TEXT NOT NULL, num INTEGER NOT NULL,
    coin INTEGER NOT NULL,         -- 金瓜子总额
    yuan REAL NOT NULL,            -- coin/1000
    is_blindbox INTEGER DEFAULT 0,
    bb_cost REAL DEFAULT 0, bb_value REAL DEFAULT 0, bb_profit REAL DEFAULT 0,
    dedupe_key TEXT UNIQUE         -- 唯一索引兜底去重
);
```

### A.4 播报聚合器

- 键 = (uid, gift_name);防抖窗口 2 秒,窗口内同键事件累计并重置计时器
- **短播报原则**:模板按"单条 ≤20 字"设计;超出 20 字不做语义切分,
  **按字数硬切两条**(前 20 字一条、剩余一条,剩余仍超 20 则截断),
  两条经 OutboundQueue 串行发送(自动带 3 秒间隔(风控退避时更长))
- **播报模板(用户定稿)**:
  - 普通付费礼物(单个):`感谢{uname}的{gift_name} 共{battery}电池`
  - 多个/连击(合并后数量 >1):`感谢{uname}的{gift_name}x{N} 共{battery}电池`
  - 盲盒:`感谢{uname}的{gift_name}x{N} 共{battery}电池 赚/亏{金额}元`
    (赚/亏按正负自动选择;电池 = 金瓜子÷100,10 电池 = 1 元)
- 播报 reply_uid=None(不 @、不受用户冷却限制),仍走全局发送队列限流

### A.5 价格缓存

- `live.get_gift_config()` 全量拉取(name → price/coin_type),启动构建、落盘
  `data/gift_prices.json`、每日刷新;失败 5 分钟重试不锁死
- 用途:coin_type=silver 过滤免费礼物;金额不依赖缓存(事件自带 total_coin)

### A.6 Web 展示

- `/api/gift/summary` 今日/本月:总收入(元)、礼物件数、盲盒总盈亏
- `/api/gift/top` 贡献榜 Top 20(今日/本月)
- `/api/gift/records` 最近礼物明细(倒序分页)
- 前端「礼物统计」标签页:总览卡片 + 贡献榜 + 明细表
