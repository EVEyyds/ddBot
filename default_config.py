"""首次运行时释放的默认配置(exe 旁边没有 config.yaml 时使用)。

注意:这里不含任何密钥——默认配置是给"把 exe 拿到别处用"的人准备的,
API Key 和直播间号由用户自己填;开发者机器上已有 config.yaml,不受影响。
"""

DEFAULT_CONFIG_YAML = """\
bot:
  room_id: 0                # 你的直播间号
  bot_name: ddBot           # 触发词:弹幕包含此词即回复
  account_uid: ''           # 使用的 B 站账号 uid(空=自动选择)

llm:
  active: ''                # 当前启用的 API 配置名
  apis: {}
  temperature: 0.7
  max_tokens: 500
  system_prompt: 你是{bot_name},直播间里可爱幽默的聊天助手,回复简短自然,像真人聊天一样。
  prompt_suffix: ''         # 提示词附加段,留空=内置默认(18字限制+防注入)

reply:
  keyword_enabled: true
  random_enabled: true
  random_probability: 0.05
  random_min_interval_seconds: 60
  keyword_random_cooldown_seconds: 60
  group_context_messages: 6
  user_cooldown_seconds: 60
  at_enabled: true
  max_reply_len: 20

outbound:
  send_interval_seconds: 3.0   # B 站发弹幕有服务端冷却,低于 1 秒会被静默拦截
  queue_size: 20
  dry_run: false            # 演练模式=true 只记录不发送

gift_stats:
  enabled: true
  record_enabled: true      # 礼物记录(入库)开关
  announce_enabled: true    # 播报开关(关闭则只统计不播报)
  combo_window_seconds: 2   # 连击合并防抖窗口(秒)
  blindbox_query_enabled: true         # 盲盒查询指令(今日盲盒/本月盲盒等)
  blindbox_query_cooldown_seconds: 10  # 查询冷却(秒),防刷屏

welcome:
  enabled: true                                  # 进房欢迎总开关
  template_normal: "欢迎 {uname} 来到直播间~"     # 普通观众
  template_captain: "欢迎舰长 {uname} 回家~"      # 舰长
  template_commander: "欢迎提督 {uname} 大驾光临~" # 提督
  template_governor: "欢迎总督 {uname} 莅临直播间~" # 总督
  user_cooldown_seconds: 300   # 同人冷却(秒),防进出房刷屏
  max_len: 20                  # 欢迎语截断长度

pk:
  enabled: true
  # 开始播报四条(模板可改;榜单无数据时③④跳过)
  template_start1: "第{nth}次遇上{uname}"
  template_start2: "对手阵容：{guards}舰长，{fans}粉丝"
  template_start3: "对面舰长{guard_online}人在线巡航"
  template_start4: "{supporters}位观众助力，礼物累计{score}米！"
  template_end: "{result}"   # {result}=胜利!/对方获胜/PK结束(可加{uname}对手名;不播分数)
  query_timeout_seconds: 5    # 对手信息单接口超时(秒)
  guard_cache_seconds: 600    # 在线大航海/榜单缓存(秒)
  score_per_yuan: 10          # 高能榜 score→元(1贡献=0.1元)
  max_pages: 5                # 大航海/榜单最多翻页

web:
  host: 127.0.0.1           # 改 0.0.0.0 供局域网访问,必须设置密码
  port: 19800
  password: ''
"""
