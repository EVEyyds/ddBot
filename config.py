"""ddBot 配置模块 — 唯一事实来源。

职责:
- 定义全部配置项(dataclass,带默认值)
- 从 config.yaml 加载(逐项校验类型/范围,非法值报 ConfigError)
- 保存(原子写:tmp + rename,避免写一半进程挂掉留下残缺配置)

热更新分级(见 docs/ddBot设计方案.md):
- llm / reply / outbound / web 的非重启项:改完即时生效(main.py 里各模块
  持有 AppConfig 引用,读取时取最新值)
- bot.room_id:标注"需重启",Web 端保存后提示并给"重启 Bot"按钮
"""

from __future__ import annotations

import os
import tempfile
from dataclasses import asdict, dataclass, field
from pathlib import Path

import yaml


class ConfigError(Exception):
    """配置非法。message 里带具体的项名和原因。"""


# ── 配置段定义 ────────────────────────────────────────────────

@dataclass
class BotConfig:
    room_id: int = 0                 # 直播间号(改后需重启)
    bot_name: str = "ddBot"          # 触发关键词(弹幕含此词即回复)
    account_uid: str = ""            # 当前使用的 B 站账号 uid(空=用第一个可用账号)


@dataclass
class LLMEndpointConfig:
    """单个大模型 API 配置(provider 决定请求格式)。"""

    provider: str = "openai_compat"  # openai_compat | anthropic
    api_key: str = ""
    base_url: str = ""
    model: str = ""
    proxy: str = ""                  # ""=自动探测(环境变量/系统注册表);"direct"=强制直连;其他=代理地址


@dataclass
class LLMConfig:
    active: str = ""                 # 当前启用的 API 配置名(apis 的键)
    apis: dict[str, LLMEndpointConfig] = field(default_factory=dict)
    temperature: float = 0.7
    max_tokens: int = 500            # 思考型模型(如 GLM)的 thinking 也占额度,太小会被思考吃光
    system_prompt: str = ""          # 人设,用户在 Web 填
    prompt_suffix: str = ""          # 提示词附加段(格式约束/安全底线);留空=用内置默认,支持 {bot_name}

    def active_endpoint(self) -> LLMEndpointConfig | None:
        """取当前启用的 API 配置;没配或名字打错返回 None(调用方降级)。"""
        return self.apis.get(self.active)


@dataclass
class ReplyConfig:
    keyword_enabled: bool = True
    random_enabled: bool = True
    random_probability: float = 0.05          # 每条新弹幕被随机选中的概率
    random_min_interval_seconds: int = 60     # 两次随机回复最小间隔(兜底防连发)
    keyword_random_cooldown_seconds: int = 60  # 关键词回复后的随机回复静默期
    group_context_messages: int = 6           # 群聊上下文条数(两种触发共用)
    user_cooldown_seconds: int = 60
    at_enabled: bool = True                   # 回复时 @发送者(reply_mid 实现)
    max_reply_len: int = 20


@dataclass
class OutboundConfig:
    #: 发送间隔:B 站 msg/send 有服务端冷却(约 1 条/秒),间隔过小第二条
    #: 会被静默拦截(客户端看着像发成功)。默认 3 秒留足余量。
    send_interval_seconds: float = 3.0
    queue_size: int = 20
    dry_run: bool = True             # 演练模式:只记录不真的发弹幕(安全默认值)


@dataclass
class GiftStatsConfig:
    enabled: bool = True             # 礼物统计总开关
    record_enabled: bool = True      # 礼物记录(入库)开关
    announce_enabled: bool = True    # 礼物播报开关(关闭则只记录不播报)
    combo_window_seconds: float = 2.0   # 连击合并防抖窗口(秒)
    blindbox_query_enabled: bool = True # 盲盒查询指令(今日盲盒/本月盲盒等)
    blindbox_query_cooldown_seconds: int = 10  # 查询冷却(秒),防刷屏


@dataclass
class WelcomeConfig:
    enabled: bool = True             # 进房欢迎总开关
    template_normal: str = "欢迎 {uname} 来到直播间~"      # 普通观众
    template_captain: str = "欢迎舰长 {uname} 回家~"       # 舰长(privilege_type=3)
    template_commander: str = "欢迎提督 {uname} 大驾光临~"  # 提督(2)
    template_governor: str = "欢迎总督 {uname} 莅临直播间~" # 总督(1)
    user_cooldown_seconds: int = 300    # 同人冷却(秒),防进出房刷屏
    max_len: int = 20                   # 欢迎语截断长度


@dataclass
class PKConfig:
    enabled: bool = True             # PK 播报总开关
    #: 开始播报四条(用户定稿 2026-12-03):
    #: {nth}第几次 {uname}对手 {fans}粉丝 {guards}舰数 {supporters}助力人数
    #: {guard_online}在线大航海 {online}在线人数 {score}榜单金额(米)
    template_start1: str = "第{nth}次遇上{uname}"
    template_start2: str = "对手阵容：{guards}舰长，{fans}粉丝"
    template_start3: str = "对面舰长{guard_online}人在线巡航"
    template_start4: str = "{supporters}位观众助力，礼物累计{score}米！"
    template_end: str = "{result}"   # {result}=胜利!/对方获胜/PK结束(可加{uname}对手名;不播分数:total_score是分差,会误导)
    query_timeout_seconds: float = 5.0   # 对手信息单接口超时(秒)
    guard_cache_seconds: float = 600.0   # 在线大航海/榜单缓存(秒),防翻页轰炸
    score_per_yuan: float = 10.0         # 高能榜 score→元 换算(1贡献=0.1元)
    max_pages: int = 5                   # 大航海/榜单最多翻页数


@dataclass
class WebConfig:
    host: str = "127.0.0.1"          # 改 0.0.0.0 必须设密码
    port: int = 19800
    password: str = ""


@dataclass
class AppConfig:
    bot: BotConfig = field(default_factory=BotConfig)
    llm: LLMConfig = field(default_factory=LLMConfig)
    reply: ReplyConfig = field(default_factory=ReplyConfig)
    outbound: OutboundConfig = field(default_factory=OutboundConfig)
    gift_stats: GiftStatsConfig = field(default_factory=GiftStatsConfig)
    welcome: WelcomeConfig = field(default_factory=WelcomeConfig)
    pk: PKConfig = field(default_factory=PKConfig)
    web: WebConfig = field(default_factory=WebConfig)


# ── 加载 ─────────────────────────────────────────────────────

def _coerce(value, expected_type, name: str):
    """类型转换 + 校验。bool 不接受数字,int/float 拒绝字符串乱码。"""
    if expected_type is bool:
        if isinstance(value, bool):
            return value
        if isinstance(value, str) and value.lower() in ("true", "false"):
            return value.lower() == "true"
        raise ConfigError(f"{name}: 需要 true/false,得到 {value!r}")
    if expected_type is int:
        if isinstance(value, bool):
            raise ConfigError(f"{name}: 需要整数,得到 {value!r}")
        try:
            return int(value)
        except (TypeError, ValueError):
            raise ConfigError(f"{name}: 需要整数,得到 {value!r}") from None
    if expected_type is float:
        if isinstance(value, bool):
            raise ConfigError(f"{name}: 需要数字,得到 {value!r}")
        try:
            return float(value)
        except (TypeError, ValueError):
            raise ConfigError(f"{name}: 需要数字,得到 {value!r}") from None
    if expected_type is str:
        if isinstance(value, str):
            return value
        raise ConfigError(f"{name}: 需要字符串,得到 {value!r}")
    raise ConfigError(f"{name}: 不支持的类型 {expected_type}")


def _load_section(cls, raw: dict, section: str):
    """按 dataclass 字段逐项覆盖默认值,未知键警告忽略(向前兼容)。"""
    kwargs = {}
    for key, value in (raw or {}).items():
        expected = _PY_TYPES.get((cls.__name__, key))
        if expected is None:
            continue  # 未知键忽略,不报错(方便加字段)
        kwargs[key] = _coerce(value, expected, f"{section}.{key}")
    return cls(**kwargs)


# dataclass 的字段类型在运行时拿不到原始注解对象(有 `from __future__ import
# annotations` 时是字符串),这里显式登记一份,校验时查表。
_PY_TYPES: dict[tuple[str, str], type] = {
    ("BotConfig", "room_id"): int,
    ("BotConfig", "bot_name"): str,
    ("BotConfig", "account_uid"): str,
    ("LLMEndpointConfig", "provider"): str,
    ("LLMEndpointConfig", "api_key"): str,
    ("LLMEndpointConfig", "base_url"): str,
    ("LLMEndpointConfig", "model"): str,
    ("LLMEndpointConfig", "proxy"): str,
    ("LLMConfig", "active"): str,
    ("LLMConfig", "temperature"): float,
    ("LLMConfig", "max_tokens"): int,
    ("LLMConfig", "system_prompt"): str,
    ("LLMConfig", "prompt_suffix"): str,
    ("ReplyConfig", "keyword_enabled"): bool,
    ("ReplyConfig", "random_enabled"): bool,
    ("ReplyConfig", "random_probability"): float,
    ("ReplyConfig", "random_min_interval_seconds"): int,
    ("ReplyConfig", "keyword_random_cooldown_seconds"): int,
    ("ReplyConfig", "group_context_messages"): int,
    ("ReplyConfig", "user_cooldown_seconds"): int,
    ("ReplyConfig", "at_enabled"): bool,
    ("ReplyConfig", "max_reply_len"): int,
    ("OutboundConfig", "send_interval_seconds"): float,
    ("OutboundConfig", "queue_size"): int,
    ("OutboundConfig", "dry_run"): bool,
    ("GiftStatsConfig", "enabled"): bool,
    ("GiftStatsConfig", "record_enabled"): bool,
    ("GiftStatsConfig", "announce_enabled"): bool,
    ("GiftStatsConfig", "combo_window_seconds"): float,
    ("GiftStatsConfig", "blindbox_query_enabled"): bool,
    ("GiftStatsConfig", "blindbox_query_cooldown_seconds"): int,
    ("WelcomeConfig", "enabled"): bool,
    ("WelcomeConfig", "template_normal"): str,
    ("WelcomeConfig", "template_captain"): str,
    ("WelcomeConfig", "template_commander"): str,
    ("WelcomeConfig", "template_governor"): str,
    ("WelcomeConfig", "user_cooldown_seconds"): int,
    ("WelcomeConfig", "max_len"): int,
    ("PKConfig", "enabled"): bool,
    ("PKConfig", "template_start1"): str,
    ("PKConfig", "template_start2"): str,
    ("PKConfig", "template_start3"): str,
    ("PKConfig", "template_start4"): str,
    ("PKConfig", "template_end"): str,
    ("PKConfig", "query_timeout_seconds"): float,
    ("PKConfig", "guard_cache_seconds"): float,
    ("PKConfig", "score_per_yuan"): float,
    ("PKConfig", "max_pages"): int,
    ("WebConfig", "host"): str,
    ("WebConfig", "port"): int,
    ("WebConfig", "password"): str,
}


def _validate(cfg: AppConfig) -> None:
    """范围与合法性校验,越界直接报错(不给静默夹取,让用户知道填错了)。"""
    if cfg.bot.room_id < 0:
        raise ConfigError(f"bot.room_id 不能为负数: {cfg.bot.room_id}")
    if not cfg.bot.bot_name.strip():
        raise ConfigError("bot.bot_name 不能为空")
    # 多 API 配置校验
    for name, ep in cfg.llm.apis.items():
        if not name.strip():
            raise ConfigError("llm.apis 存在空配置名")
        if ep.provider not in ("openai_compat", "anthropic"):
            raise ConfigError(
                f"llm.apis.{name}.provider 只能是 openai_compat 或 anthropic: "
                f"{ep.provider!r}")
        if not ep.base_url.strip():
            raise ConfigError(f"llm.apis.{name}.base_url 不能为空")
    if cfg.llm.active and cfg.llm.active not in cfg.llm.apis:
        raise ConfigError(
            f"llm.active 指向的配置不存在: {cfg.llm.active!r},"
            f"已有: {sorted(cfg.llm.apis.keys())}")
    if not 0.0 <= cfg.llm.temperature <= 2.0:
        raise ConfigError(f"llm.temperature 应在 0~2 之间: {cfg.llm.temperature}")
    if cfg.llm.max_tokens <= 0:
        raise ConfigError(f"llm.max_tokens 必须为正: {cfg.llm.max_tokens}")
    if not 0.0 <= cfg.reply.random_probability <= 1.0:
        raise ConfigError(
            f"reply.random_probability 应在 0~1 之间: {cfg.reply.random_probability}")
    if cfg.reply.random_min_interval_seconds < 0:
        raise ConfigError("reply.random_min_interval_seconds 不能为负")
    if not 1 <= cfg.reply.group_context_messages <= 30:
        raise ConfigError(
            f"reply.group_context_messages 应在 1~30 之间: {cfg.reply.group_context_messages}")
    if cfg.reply.user_cooldown_seconds < 0:
        raise ConfigError("reply.user_cooldown_seconds 不能为负")
    if not 1 <= cfg.reply.max_reply_len <= 100:
        raise ConfigError(
            f"reply.max_reply_len 应在 1~100 之间: {cfg.reply.max_reply_len}")
    if cfg.outbound.send_interval_seconds < 1.0:
        raise ConfigError(
            f"outbound.send_interval_seconds 最低 1.0(B 站发弹幕接口有服务端"
            f"冷却,低于会被静默拦截): {cfg.outbound.send_interval_seconds}")
    if not 1 <= cfg.outbound.queue_size <= 100:
        raise ConfigError(
            f"outbound.queue_size 应在 1~100 之间: {cfg.outbound.queue_size}")
    if cfg.gift_stats.blindbox_query_cooldown_seconds < 0:
        raise ConfigError(
            "gift_stats.blindbox_query_cooldown_seconds 不能为负")
    if cfg.welcome.user_cooldown_seconds < 0:
        raise ConfigError("welcome.user_cooldown_seconds 不能为负")
    if not 5 <= cfg.welcome.max_len <= 100:
        raise ConfigError(
            f"welcome.max_len 应在 5~100 之间: {cfg.welcome.max_len}")
    if not 1 <= cfg.pk.max_pages <= 20:
        raise ConfigError(f"pk.max_pages 应在 1~20 之间: {cfg.pk.max_pages}")
    if cfg.pk.score_per_yuan <= 0:
        raise ConfigError("pk.score_per_yuan 必须为正数")
    if cfg.pk.query_timeout_seconds <= 0:
        raise ConfigError("pk.query_timeout_seconds 必须为正数")
    host = cfg.web.host.strip()
    if host not in ("127.0.0.1", "localhost") and not cfg.web.password:
        raise ConfigError(
            "web.host 监听非本机地址(如 0.0.0.0)时必须设置 web.password")


def _load_llm_section(value: dict, section: str) -> LLMConfig:
    """llm 段特殊处理:apis 是嵌套的端点配置表(名字 → LLMEndpointConfig)。"""
    kwargs: dict = {}
    for key, v in value.items():
        if key == "apis":
            if not isinstance(v, dict):
                raise ConfigError("llm.apis 必须是映射(配置名 → 端点配置)")
            apis: dict[str, LLMEndpointConfig] = {}
            for name, ep_raw in v.items():
                if not isinstance(ep_raw, dict):
                    raise ConfigError(
                        f"llm.apis.{name} 必须是映射,得到 {type(ep_raw).__name__}")
                apis[str(name)] = _load_section(
                    LLMEndpointConfig, ep_raw, f"llm.apis.{name}")
            kwargs["apis"] = apis
            continue
        expected = _PY_TYPES.get(("LLMConfig", key))
        if expected is None:
            continue  # 未知键忽略(向前兼容)
        kwargs[key] = _coerce(v, expected, f"{section}.{key}")
    return LLMConfig(**kwargs)


def load_config(path: str | Path = "config.yaml") -> AppConfig:
    """加载配置。文件不存在 → 全默认值;存在但非法 → ConfigError。"""
    p = Path(path)
    if not p.exists():
        return AppConfig()
    try:
        raw = yaml.safe_load(p.read_text(encoding="utf-8"))
    except yaml.YAMLError as exc:
        raise ConfigError(f"config.yaml 不是合法的 YAML: {exc}") from None
    return _cfg_from_raw(raw)


def config_from_dict(data: dict) -> AppConfig:
    """从字典(Web 表单提交)构造配置,走与文件加载完全相同的校验。"""
    return _cfg_from_raw(data)


def _cfg_from_raw(raw) -> AppConfig:
    cfg = AppConfig()
    if raw is None:
        return cfg
    if not isinstance(raw, dict):
        raise ConfigError(f"配置顶层必须是映射,得到 {type(raw).__name__}")
    for section, cls in (
        ("bot", BotConfig), ("reply", ReplyConfig),
        ("outbound", OutboundConfig), ("gift_stats", GiftStatsConfig),
        ("welcome", WelcomeConfig), ("pk", PKConfig),
        ("web", WebConfig),
    ):
        value = raw.get(section)
        if value is None:
            continue
        if not isinstance(value, dict):
            raise ConfigError(f"{section} 段必须是映射,得到 {type(value).__name__}")
        setattr(cfg, section, _load_section(cls, value, section))
    llm_value = raw.get("llm")
    if llm_value is not None:
        if not isinstance(llm_value, dict):
            raise ConfigError(f"llm 段必须是映射,得到 {type(llm_value).__name__}")
        cfg.llm = _load_llm_section(llm_value, "llm")
    _validate(cfg)
    return cfg


# ── 保存 ─────────────────────────────────────────────────────

def save_config(cfg: AppConfig, path: str | Path = "config.yaml") -> None:
    """原子写回 yaml(tmp + os.replace)。"""
    p = Path(path)
    data = asdict(cfg)
    # 排除内部字段后按固定顺序输出,方便人读
    text = yaml.safe_dump(data, allow_unicode=True, sort_keys=False)
    p.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=str(p.parent), suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(text)
        os.replace(tmp, p)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise
