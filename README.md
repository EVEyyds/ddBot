# ddBot — B 站直播间 AI 弹幕机器人

免费开源的 B 站直播间弹幕机器人:监听直播间弹幕,调用你自己接入的大模型 API
生成回复并发送。极简、单房间、带 Web 管理后台。

## 功能

- **关键词回复**:弹幕包含机器人名字(可配置)即触发,整句弹幕喂给 AI
- **随机即时回复**:新弹幕按可调概率被当场选中回复(带最小间隔兜底),绝不翻历史
- **多平台大模型**:任意 OpenAI 兼容平台(DeepSeek/通义/智谱/Kimi/Ollama/中转站…)
  或 Anthropic 原生格式,可配置多个 API 一键切换,支持每 API 独立代理设置
- **群聊上下文**:回复时带上最近几条不同观众的弹幕,AI 接的是"大家正在聊的话"
- **规范 @回复**:通过 `reply_mid` 关联触发者(服务端高亮提醒),@谁由代码决定,
  AI 输出强制清洗防止乱 @ 人
- **防注入**:输入预过滤 + 消息包裹 + system prompt 安全底线三层防御
- **限流风控**:用户冷却、全局发送间隔(默认 3s,风控自动退避)、LLM 并发上限、回复智能截短
- **多 B 站账号**:可添加多个账号(扫码登录),一键切换,失效自动提示
- **Web 管理后台**:改配置即保存即生效、实时日志、弹幕记录查询、网页扫码
- **弹幕历史**:SQLite 单文件存储,保留 30 天自动清理

## 快速开始(Windows exe)

1. 下载/构建 `ddBot.exe`,放到任意目录,双击运行
2. 首次运行自动生成默认 `config.yaml`
3. 浏览器打开 `http://127.0.0.1:19800`:
   - 「B 站账号」→ 扫码添加账号
   - 「大模型 API」→ 填入 API Key(base_url/model 按 API 提供方文档填)
   - 「机器人设置」→ 填直播间号,保存(bot 自动重启)
4. 在直播间发包含机器人名字的弹幕,看效果

### 依赖环境

- 运行 exe:无(单文件自带 Python)
- 源码运行:Python 3.11+;Windows 需要 `tzdata`(已在 requirements.txt)

## 源码开发

```bash
python -m venv .venv
.venv\Scripts\pip install -r requirements.txt

# 扫码登录(终端出二维码;或在 Web 页面扫码)
.venv\Scripts\python.exe login.py --qr-image qr.png

# 启动(机器人 + Web 后台)
.venv\Scripts\python.exe main.py
# 或一键:start.bat
```

## 打包 exe

```bash
.venv\Scripts\python.exe scripts\build_exe.py
# 产物:dist/ddBot.exe
```

已调好的 `config.yaml`、`accounts/`(登录态)拷到 exe 同目录即可原样复用。

## 配置说明(config.yaml)

所有配置都可在 Web 后台修改,以下为手动编辑参考:

| 配置 | 说明 |
|---|---|
| `bot.room_id` | 直播间号(改后自动重启 bot) |
| `bot.bot_name` | 触发关键词,弹幕包含即回复 |
| `bot.account_uid` | 当前使用的 B 站账号(空=自动) |
| `llm.active` | 当前启用的 API 配置名 |
| `llm.apis.<名字>` | 每个条目:`provider`(openai_compat/anthropic)、`api_key`、`base_url`、`model`、`proxy`(空=自动探测,`direct`=强制直连) |
| `llm.system_prompt` | AI 人设,支持 `{bot_name}` 占位符 |
| `llm.prompt_suffix` | 提示词附加段(格式约束+安全底线),留空=内置默认 |
| `reply.random_probability` | 每条新弹幕被随机选中回复的概率 0~1 |
| `reply.random_min_interval_seconds` | 两次随机回复最小间隔 |
| `reply.keyword_random_cooldown_seconds` | 关键词回复后随机回复的静默期 |
| `reply.user_cooldown_seconds` | 同一观众冷却(防单人刷屏) |
| `reply.group_context_messages` | 群聊上下文条数 |
| `reply.max_reply_len` | 回复最大字数(超长按标点截短) |
| `outbound.dry_run` | **演练模式**:只记录不发送(安全默认) |
| `web.host / port / password` | 后台监听;非本机监听必须设密码 |

## 数据与文件

```
config.yaml          配置(Web 保存即写回,原子写)
credential.json      旧版单账号凭据(自动迁移到 accounts/)
accounts/<uid>/      各 B 站账号凭据
data/danmaku.db      弹幕历史 SQLite(保留 30 天)
ddbot.log            运行日志
faulthandler.log     硬崩溃现场(C 扩展段错误时的线程栈)
```

## 触发规则

- **关键词**:弹幕含机器人名字 **或 @机器人账号昵称** → 整句弹幕作为用户消息
  喂给 AI → 回复并 @触发者
- **随机**:每条新弹幕按概率当场选中 → 立即回复该条;受最小间隔与
  "关键词回复后静默期"双重限制;关键词触发不受任何静默期限制
- 机器人自己的弹幕不会触发自己(防自问自答死循环)

## 安全设计

- 提示词三层防注入:正则预过滤、`用户"昵称"说: 内容` 包裹、system prompt 安全底线
- 模型输出强制剥离 `@xxx`,@ 对象只由代码经 `reply_mid` 决定
- Web 后台默认仅本机访问免密;改监听地址必须设置访问密码
- 默认演练模式,确认无误后再关掉真实发送

## 已知问题与说明

- bilibili-api-python 原仓库已于 2026-07 因 B 站法务函停止维护,依赖版本锁定
  `17.4.2`;本项目的扫码登录未使用该库的登录模块(其 cookie 解析已失效),
  自行对接 `passport-login/web/qrcode/poll` 实现
- 网络后端强制 aiohttp(curl_cffi 的 WebSocket 在部分环境会段错误,
  faulthandler 取证见 `core/danmaku.py` 注释)
- 直播间弹幕硬性上限 20 字,提示词内置 18 字约束,超长回复按标点智能截短

## License

MIT
