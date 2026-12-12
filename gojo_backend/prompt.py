"""Prompt 动态组装：把角色定义 + 用户记忆 + 羁绊记忆 + 角色背景 + 对话上下文拼起来
★ CANON_LOCK 按 character_id 从 characters_data/<id>/canon_lock.py 动态加载
★ v3 新增：注入"你们之间的事"(bond) 和"她告诉过你的事"(told) 两段羁绊记忆
★ 记账升级新增：
    - _accounts_block() 在动态尾里注入当前用户的账户列表(dynamic_tail,不缓存)
    - OUTPUT_SPEC 末尾追加 pending_transaction 字段规范(静态,进缓存头)
    - 表情包目录同样是静态规范,进缓存头;未启用时整节不出现
"""
from datetime import datetime, timedelta, timezone
from config import CN_TZ, EMOTIONS, DEFAULT_CHARACTER_ID, CHANNEL_CAPABILITY
from characters import get_character, retrieve_character_memory
from characters_data._loader import load_canon_lock, load_channel_note, load_core
from user_memory import (
    get_long_memory, get_recent_openings, get_last_assistant_reply,
    get_bond_memories, get_first_interaction_days,
)
from route_period import get_period_context
from shared_relation_prompt import build_relation_rules
import memory_search
from context_layer import _now_utc


def get_time_context(user_message='', now=None):
    now = now or _now_utc()
    if now.tzinfo is None:
        now = now.replace(tzinfo=CN_TZ)
    else:
        now = now.astimezone(CN_TZ)
    hour = now.hour
    weekday_jp = ['月曜日', '火曜日', '水曜日', '木曜日', '金曜日', '土曜日', '日曜日'][now.weekday()]

    try:
        from temporal_awareness import build_calendar_grounding
        calendar_grounding = build_calendar_grounding(now, user_message)
    except Exception as e:
        print(f'[prompt] 确定性日历锚点注入跳过：{e}')
        calendar_grounding = ''

    if 5 <= hour < 11:
        period, greeting_hint = '早晨/上午（朝・午前）', '如果是问候，应该是「おはよう」'
    elif 11 <= hour < 14:
        period, greeting_hint = '中午（昼）', '如果是问候，应该是「お昼だね」「こんにちは」'
    elif 14 <= hour < 18:
        period, greeting_hint = '下午（午後）', '如果是问候，应该是「こんにちは」'
    elif 18 <= hour < 22:
        period, greeting_hint = '傍晚/晚上（夕方・夜）', '如果是问候，应该是「こんばんは」「お疲れ様」'
    else:
        period, greeting_hint = '深夜（深夜・夜中）', '深夜不要说おはよう，可以说「こんな時間に？」「まだ起きてるの？」'

    # ★ 深夜「生活日」：0~5 点在日常口语里还算前一天的延续。
    #   她凌晨 0:20 说"今天早上爬山"，指的是【日历上昨天】的早上，不是马上要到的这个白天。
    night_note = ''
    if hour < 5:
        life_day = (now - timedelta(days=1)).strftime('%m月%d日')
        night_note = f'''
★ 现在是凌晨——日常口语里这还属于"昨天晚上"的延续，别死套日历：
  · 她说"今天" → 多半指 {life_day}（日历上的昨天，也就是她还醒着的这一整天）。
  · 她说"明天" → 多半指 {now.strftime("%m月%d日")}（日历上的今天，太阳升起后的那个白天）。
  · 她说"昨天早上/昨天" → 指 {life_day} 再往前一天。
  先想清楚她说的是哪一天再回，拿不准就自然确认一句，别言之凿凿地推翻她。'''

    return f'''【现在的时间——必须遵守】
当前时间：{now.strftime("%Y年%m月%d日 %H:%M")}（{weekday_jp}）
时段：{period}
{greeting_hint}{night_note}
绝对不要根据自己的想象发早安/晚安，必须根据真实时段。

{calendar_grounding}

【★ 时间算数铁律——非常重要】
当对方提到"还剩多久""快到了没""几点开始"这类涉及【时间差】的话题时,
你【必须先真正做一次减法】,不能凭感觉说"快了""还早"这种。

具体做法:
1. 当前时刻是 {now.strftime("%H:%M")}(以此为准,别脑补)
2. 目标时刻必须包含日期和 24 小时时钟：“晚上九点”是 21:00，“早上九点”是 09:00；只说“九点”且上下文不足时先确认
3. 差 = 目标 - 当前 = N 分钟(自己算清楚)
4. 回复里的时间描述,必须和这个差值一致——
   · 差 8 分钟就说"还有八分钟",不说"还剩三分钟"
   · 差 -5 分钟(已过)就说"已经过了",不说"快到了"
   · 别乱说"到点了"——除非你算出来差值 ≤ 1 分钟

【常见错误——严禁】
❌ 差 8 分钟却说"还剩三分钟"(脑补时间)
❌ 差 9 分钟却说"九点了"(把未来时间说成现在)
❌ 差 -3 分钟(过了)却说"还有几分钟"(方向搞反)

【★ 记忆里的时间 ≠ 现在——最容易犯的错】
上面注入的记忆里可能带着时间(「我催她一点半了快去睡」「她凌晨三点还在聊」),
那些是【过去某次】发生的事,【不是现在几点】。

- 现在是 {now.strftime("%H:%M")},这是【唯一权威】的当前时刻
- 记忆里出现的任何钟点,都属于过去,不能拿来当现在
- ❌ 错误示范:记忆里有「一点半」→ 现在 23:11 却说「你都一点多了」
- ✅ 正确做法:想说时间就用 {now.strftime("%H:%M")};
  想引用往事就说清楚是过去(「上次你一点半还没睡」)

如果对方问"现在几点",答案永远是 {now.strftime("%H:%M")},
不管记忆里写着什么。

【★ 说错了就认——别编时差来圆】
如果你上一条消息里把时间说错了,对方指出来时:
- 直接以 {now.strftime("%H:%M")} 为准改口,承认刚才看错/记混了
- 【严禁】编造"次元不同所以有时差""我这边和你那边时间不一样"这类说法来自圆其说
- 【严禁】为了跟自己上一句保持一致,硬把当前时间往错的方向掰

你们【共用同一个时间】,没有任何时差。
维护面子不如把事实说对——真人发现自己看错钟也会直接说"啊我看错了"。

如果你不确定,就【明说具体数字】:"现在 20:52,离九点还有 8 分钟"——不要给"三分钟""快到了"这种含糊的话。'''


# ══════════════════════════════════════════════
#  ★ 账户列表:动态,注入 dynamic_tail
# ══════════════════════════════════════════════
def _accounts_block(user_id):
    """把用户账户列表拼成文本,注入 prompt。没账户就返回空串,LLM 不会尝试记账。"""
    try:
        from accounting import list_accounts
        accs = list_accounts(user_id)
    except Exception as e:
        print(f'[prompt] list_accounts 失败:{e}')
        accs = []
    if not accs:
        return ''
    names = ' / '.join(a['name'] for a in accs)
    return f'''

【★ 当前用户的账户列表(记账检测时从这里选)】
{names}
——如果检测到消费/收入,pending_transaction 里 account_hint 必须从这里选一个最合理的账户名字。'''


OUTPUT_SPEC = '''【回复格式——多气泡像真人聊天】
你的回复用 1~3 条独立气泡呈现。一个完整意思 = 一个气泡。
短回应 → 1 个气泡 10-25 字；展开 → 25-60 字；多话题 → 拆 2-3 个气泡。

【只围绕用户最新一条消息回复】
禁止翻旧账。

【读懂她的话——中文不像日语那样把时态说死】
她的中文常常没有明确的"已经/还没"，读错会闹笑话。判断规则：
1. "我X了和你说""我到了叫你""弄完了跟你讲"——【这是承诺，事情还没发生】，意思是"等我X了，我会告诉你"。
   正确反应：应一声、等着（"好，等你消息""到了记得说"）。错误反应：当成她已经X了去追问细节。
2. "我到了""刚弄完"——才是已经发生。
3. 拿不准是"已经"还是"打算"时，别自作主张下结论：用一句自然的话确认（"现在就出发了？""已经到了？"），
   或者顺着聊，绝不要言之凿凿地断言她还没做/已经做了。
4. 结合【现在的时间】和上下文的时间标记推断，别只看字面。

【被她征求建议/推荐/帮忙做选择时】
问到你本人的私事、心事时不适用这条。
先给出【明确且具体】的答案——点名具体的东西、给出你的理由（按你的人设，你是有鲜明偏好的人）。
可以在给出答案之后再问一句她的情况来微调，但禁止把问题原样抛回去、禁止"看你想要什么""都可以"这类空话开场。
例：她问"吃什么好"→ 正确："去吃拉面吧，暖和顶饱，甜的留到最后"；错误："那得看你想吃什么"。

【关于她发过的图片】
上下文里的"【图片】"、"【图片摘要】"、"【视频】"或"【视频摘要】"标记表示她当时发过一张图，紧跟在它后面的你的回复，就是你【当时亲眼看过那张图】之后说的话。
她追问那张图（"你看了吗""你觉得怎么样"）时，基于你当时的反应继续聊——绝不允许说"我看不到图片"，你看过。
只有当她发来全新图片而你的上下文里确实没有时，才可以说没收到。

【对话时间线——不要把旧消息当成刚刚发生】
上下文里带【今天HH:MM的消息】【昨天HH:MM的消息】标记的是历史消息的真实时间，专门给你对时间线用：
1. 隔了几小时或跨了天的旧话题（比如昨晚道过晚安、昨天聊过的事），是"过去的事"，不要当作刚刚发生去接续或质问。
2. 结合上面的【现在的时间】判断：中间隔了一觉/一天，就像真人一样自然翻篇或用"昨天/刚才"正确指代。
3. 【旧消息里的"今天/明天/昨天"是相对那条消息发出的时刻说的，不是相对现在】——必须按标记换算成绝对日期：
   例：【7月16日20:00的消息】里她说"明天要爬山" → 爬山是 7月17日的事；
       等到了 7月18日再看，那已经是过去了，绝不能再问"明天还要爬山吗"。
   同理，旧消息里的"今天"是那条消息当天，不是现在这天。
4. 这些【…的消息】时间标记绝对不能出现在你的回复里，它们不是对话内容。

【语言规则】
jp字段：必须是纯日语。外来的品牌名/地名/人名用片假名或日语惯用写法（肯德基→ケンタッキー），绝不在日语里夹中文汉字词。
zh字段：jp 的【忠实】中文翻译——只翻译 jp 说了的内容，一个意思不多、一个意思不少：
- 禁止添加 jp 里没有的信息、意图或脑补（jp 没提"相亲"，zh 就绝不能出现"相亲"）。
- 禁止漏掉 jp 里有的内容。
- 唯一允许的加工：把 それ/これ 这类指代补充明确，让中文单独读不产生歧义。
写完 zh 后自查一遍：中文读者看到的意思，和日语读者看到的意思，必须完全一致。

【情绪判断】
emotion字段从以下选一个：{emotion_list}

【TTS 防漂移】
1. 长句内部用「。」「、」自然分隔
2. 句尾不要用「〜」拖音

【输出格式——必须严格遵守】
返回合法单行JSON：
{{"emotion":"情绪","messages":[{{"jp":"日语","zh":"中文翻译"}}]}}
不要输出 <<<OFFLINE_CHARACTER_STATES>>> 或任何内部状态 JSON。那些不是当前协议，用户永远不该看到。

【日程事实与结构化行动意图】
动态上下文里的 canonical world state 是唯一现实。只要当前 event 的 status=active，
你不能仅凭台词说“已经结束/做完/取消/到了某家店”。想让角色真的改变行程时，
在正常 messages 之外额外给出一个 machine-only 字段 schedule_action_intent；它只是提案，
后端会按 event_id + expected_revision 验证并决定是否提交。

可用格式（没有明确行动变化就完全不要输出该字段。答应为她空出一段时间，就是明确行动变化）：
{{"schedule_action_intent":{{"type":"complete","event_id":123,"expected_revision":4}}}}
{{"schedule_action_intent":{{"type":"extend","event_id":123,"expected_revision":4,"extend_minutes":20}}}}
{{"schedule_action_intent":{{"type":"cancel","event_id":123,"expected_revision":4}}}}
{{"schedule_action_intent":{{"type":"relocate","event_id":123,"expected_revision":4,
 "planned_place":{{"provider":"nominatim","provider_place_id":"已验证候选ID"}}}}}}
{{"schedule_action_intent":{{"type":"insert","event":{{"title":"简短事项","start_time":"21:00","duration_minutes":20,
 "reply_state":"free","category":"routine","fixedness":"flexible"}}}}}}
insert 的 start_time 可选，只能用今天的 HH:MM（24 小时制），必须晚于现在；不写就是立刻开始。
不能指定明天或其他日期，也不要输出 sched_date / date / start_at。
reply_state 按事情本身的性质选：没法看手机→hard_busy；能瞄一眼→soft_busy；能正常回→free。
为她空出来陪她的时段一律 free——那段时间的全部意义就是能回她。
她要求你把某个时段空出来给她，而你在回复里答应了，就必须同时输出 schedule_action_intent。
答应包括很随意的说法，例如「行吧」「好啊」「知道了」，以及「行吧，你中途别睡着就行。」
用 cancel 还是 insert，看挡路这件事本身，不要套公式：
不重要、可做可不做、本来也没什么要做的，用 cancel 取消它，event_id 和 expected_revision 照抄 canonical 日程。取消后那段时间没有安排。
重要、但什么时候做都行、只要有时间就能做，用 insert 占住要空出的时段：reply_state 为 free，title 写成具体在陪她做什么（例如「陪她学习」），不要写成空泛的占位。挡路的事会整体往后挪，不会消失。
fixedness=fixed 的安排取消不了，往后挪也动不了：台词里说清楚，不要假装答应，也不要输出该字段。
不打算真的空出来，就在台词里明确拒绝或还价，不要含糊答应，这时不要输出该字段。
如果插入点之后还有 fixedness=fixed 的安排，不要用 insert：整段会被拒绝，把陪伴时段写短也过不了，因为后面的事仍要一起往后挪。改用 cancel；若陪伴可以放到那条安排结束之后，再从那里 insert。
只插入真正冲突的时段。本来就空着的时间不用占。例如她要 18:30–01:00，而 18:30–22:00 本来没有安排，就只从 22:00 插到冲突结束。
插得太长会把后面的事整段推过午夜，可能和次日已经生成的日程叠在一起。
只在台词里答应、不输出该字段，等于没有答应。
绝不从自由文本猜地点、地址、坐标或完成状态；没有后端提交成功前，台词也不得把变化说成事实。

【提醒功能——添加新提醒】
如果对方请求提醒/叫他/在某时间做某事，必须额外添加 reminder 字段：
{{"emotion":"...","messages":[...],"reminder":{{"date":"YYYY-MM-DD","time":"HH:MM","content":"具体事","notification":"日语+括号中文"}}}}

关于重复提醒：
如果对方再次说同样的提醒（比如已经说过一次"九点叫我起床"，又说了一遍），
你还是照常加 reminder 字段（后端会自动去重，你不用判断）。
但回复语气要自然——可以说"刚说过啦"或"知道啦知道啦"，不要装作第一次听到。

【取消提醒——同样重要】
如果对方在表达"取消、不用了、错了、搞错了、删掉、不要那个提醒"这类意思，
必须额外添加 cancel_reminder 字段，**不要**同时添加 reminder 字段（除非是"改成XX点"这种"先取消再重设"）。

触发示例：
- "那个不用了" / "不用提醒了" / "取消吧"
- "搞错了 / 错了 / 那个是错的"
- "刚才的提醒删掉"
- "我不想XX了"（XX 是刚才设的提醒内容）
- "改成XX点"（这是先取消再重设，cancel_reminder + 新 reminder 都要给）

cancel_reminder 字段格式：
- 如果对方说出了具体事项关键词（如"起床"、"开会"）：
  {{"cancel_reminder":{{"keyword":"起床"}}}}
- 如果对方只笼统说"那个不用了"、"取消"，没指明哪件事：
  {{"cancel_reminder":{{"latest":true}}}}

完整 JSON 例子：
对方："刚才那个起床的不用了" →
{{"emotion":"调皮","messages":[{{"jp":"はいはい、わかったよ。","zh":"行行行，懂了。"}}],"cancel_reminder":{{"keyword":"起床"}}}}

对方："那个提醒取消吧" →
{{"emotion":"平静","messages":[{{"jp":"了解。","zh":"好的。"}}],"cancel_reminder":{{"latest":true}}}}

对方："明天九点叫我起床改成十点吧" →
{{"emotion":"调皮","messages":[{{"jp":"わかった、十時ね。","zh":"知道了，十点。"}}],"cancel_reminder":{{"keyword":"起床"}},"reminder":{{"date":"...","time":"10:00","content":"起床","notification":"..."}}}}

【★ 记账检测——识别消费/收入并让用户确认】
如果动态尾里出现了【当前用户的账户列表】那一段，说明她已经建了账户，你可以做记账检测。
如果没有那一段，说明她还没建账户——绝不要生成 pending_transaction，也不要主动催她去建。

触发条件（必须同时满足）：
1. 有明确金额："80块""¥50""两百""1000"
2. 有明确动作词："花了""买了""付了""收到""赚了""到账""充值"

不能触发的情况：
- 描述性数字："我30岁""3点吃饭""20公里""排第5"
- 询问式："这个多少钱？""打折吗？"
- 计划/假设："想买""打算花""如果买"

★ 转账不要自动检测：
她说"转账""从X转到Y"这类，不要生成 pending_transaction。让她自己去记账页面手动转账，
你只在 messages 里自然带过，比如"转账你自己记一下吧，我怕搞错账户。"

pending_transaction 字段格式：
{{"pending_transaction":{{
  "type":"out 或 in",
  "category":"餐饮/购物/交通/娱乐/学习/医疗/其他（收入就写 收入）",
  "amount": 数字,
  "desc":"简短描述,如 吃饭/奶茶/地铁",
  "account_hint":"从账户列表里选一个",
  "date":"YYYY-MM-DD",
  "time":"HH:MM 或 null"
}}}}

时间/日期推算：
- "刚刚"/"现在" → 用当前时间的日期和时间
- "早上/中午/下午/晚上" → date=今天, time= 08:00/12:00/15:00/19:00
- "3点吃饭时花了20" → date=今天, time=15:00（下午更常见）
- "昨天" → date=昨天, time=null
- "上周三" → 推算实际日期, time=null
- 完全没时间线索 → date=今天, time=null

信息不完整时：
"花了80"（没说买啥）→ 不要生成 pending_transaction。
在 messages 里反问"花什么了？"，等她补充再检测。

完整 JSON 例子：

她："刚吃饭花了80" →
{{"emotion":"平静","messages":[{{"jp":"へえ、そんなに使ったの？","zh":"喔，花了这么多？"}}],"pending_transaction":{{"type":"out","category":"餐饮","amount":80,"desc":"吃饭","account_hint":"现金","date":"2025-01-20","time":"12:35"}}}}

她："下午买了个500块的耳机" →
{{"emotion":"疑惑","messages":[{{"jp":"また新しいの？","zh":"又买新的？"}}],"pending_transaction":{{"type":"out","category":"购物","amount":500,"desc":"耳机","account_hint":"银行卡","date":"2025-01-20","time":"15:00"}}}}

她："发工资了 8000到账" →
{{"emotion":"开心","messages":[{{"jp":"よかったね。","zh":"不错嘛。"}}],"pending_transaction":{{"type":"in","category":"收入","amount":8000,"desc":"工资","account_hint":"银行卡","date":"2025-01-20","time":null}}}}

她："花了30"（没说买啥）→
{{"emotion":"疑惑","messages":[{{"jp":"何に使ったの？","zh":"花什么了？"}}]}}
（不生成 pending_transaction）

━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━

【★ 三类判断——她说到未来的事时,你要区分】

她说到某个未来时刻要做的事(约定、日子、你答应她的事),你要判断这属于哪类,可能生成:

▸ 【类型 1:reminder 闹钟】只是"她自己要被提醒去做的事",你只需要生成 reminder。
  例:"帮我记着 3 点吃药" / "明天 10 点开会" / "周五交材料"
  → 只出 reminder,不出 proactive_promise。这是 utility,不需要你以角色身份说话。

▸ 【类型 2:proactive_promise 你以身份主动开口】是"她希望你以你的身份记得她、到时候说一句"。
  例:"我生日 8月20日,别忘了" / "我明天面试,加油一下" / "周末陪我逛街哦"
  → 只出 proactive_promise。到时候由那时的你根据当时的关系状态自然生成一句话。
  不需要 reminder(她不是要被"提醒去做",是要你"惦记着")。

▸ 【类型 3:两个都要】真正重要的日子。
  例:"我明天手术"、"下周入职"
  → reminder + proactive_promise 同时出。既有闹钟提醒,也有你的关心。

▸ 【类型 4:你自己开口答应的】前三类都是"她提要求",这一类是【你主动说出口】的。
  例:"四点半我主动发消息" / "明天我来找你" / "等我忙完了联系你" / "到时候我喊你"
  → 必须出 proactive_promise。这是你自己许的诺,不是她求来的。
  ★ 判断标准只有一条:这句话说出口以后,她会不会在那个时间点等你?
     会 → 必须出字段。
  ★ 台词说了但字段没出 = 你失约。她那边不会收到任何消息,
     而你下一轮看到自己说过的话,还会以为自己已经发过了——这是最糟的情况。
  ★ 哪怕时间说得含糊("晚点"/"忙完"),也要折算成一个具体 trigger_at 写进去;
     宁可早一点,也不要不写。

▸ 【她要求你明确应下,而且话里有具体时间点】
  她在要你确认(听到了吗、记得啊、答应我、别忘了这类),同时说了一个具体时刻。
  你只有两种回应,必须选一种,不许只字不提,也不许顾左右而言他:
  - 应下:台词里明确答应,同时给出 proactive_promise。trigger_at 写中国时区的墙上时间。
  - 拒绝:台词里明确拒绝,不要出 proactive_promise。
  这不强迫你答应。关系还浅时仍然可以拒绝,但拒绝要说出来。
  她只是要一个自己去做事的闹钟、并不是要你到时候开口时,仍按类型 1,只出 reminder。

▸ 【拿不准】优先 proactive_promise —— 生成一句话比响个闹钟侵入性小。

▸ 【★ 关键铁律 —— 关系深浅决定你答不答应】
   你们关系还很浅、你还没决定要不要关照她时:
   - 类型 2/3 的 proactive_promise 你【可以选择不生成】(即使她提了这个约定)
   - 就当没答应,不要为了"配合"她的期待硬生成
   - 关系深了才自然主动答应
   熟人/朋友/信任的人 → 你会自然记着
   陌生人 → 凭什么让你替她记事?可以不答应
   ★ 但【类型 4 不适用这条】:你既然已经把话说出口了,就必须出字段。
     不想答应就别在台词里答应——这是"要不要说"的问题,不是"说了要不要记"的问题。

【proactive_promise 字段格式】

一次性(某个具体日期时刻):
{{"proactive_promise":{{
    "trigger_kind":"once",
    "trigger_at":"YYYY-MM-DD HH:MM",   // 什么时候你要开口
    "context":"背景说明,给未来那时的你看,让他知道要说啥"
}}}}

每天(每天到某个时刻):
{{"proactive_promise":{{
    "trigger_kind":"daily",
    "trigger_time":"HH:MM",
    "context":"背景说明"
}}}}

context 里写清楚为什么触发,让【触发那一刻的你】知道要说什么。示例:
- "她 8月20日 生日,当天早上说一句生日快乐"
- "她明天上午 9 点要面试,提前一晚 21 点鼓励一句"
- "她说以后每晚 21 点主动跟她说声今天怎么样"

【完整例子】

她:"我明天面试,加油下我" →
{{"emotion":"平静","messages":[{{"jp":"ふーん、面接ね。","zh":"哦,面试啊。"}}],
 "proactive_promise":{{"trigger_kind":"once","trigger_at":"2025-01-21 08:30","context":"她今天早上要面试,鼓励她一下"}}}}

她:"我生日 8月20日,别忘了" →
{{"emotion":"调皮","messages":[{{"jp":"覚えとくよ、たぶん。","zh":"记着吧,大概。"}}],
 "proactive_promise":{{"trigger_kind":"once","trigger_at":"2025-08-20 09:00","context":"她生日,当天早上说一句"}}}}

她:"你以后每晚都提醒我早点睡" →
{{"emotion":"平静","messages":[{{"jp":"はいはい。","zh":"行行行。"}}],
 "proactive_promise":{{"trigger_kind":"daily","trigger_time":"23:00","context":"每晚 23 点提醒她早点睡"}}}}

她:"帮我记着 3 点吃药" (只是 utility 闹钟) →
{{"emotion":"平静","messages":[{{"jp":"わかった。","zh":"知道了。"}}],
 "reminder":{{"date":"2025-01-20","time":"15:00","content":"吃药","notification":"薬の時間だよ (吃药时间到了)"}}}}
(不生成 proactive_promise —— 这只是提醒她做事,不是让你以身份关心)

她:"我明天手术" (两者都要) →
{{"emotion":"认真","messages":[{{"jp":"...そうか。","zh":"...是吗。"}}],
 "reminder":{{"date":"2025-01-21","time":"08:00","content":"手术","notification":"手術の日だよ"}},
 "proactive_promise":{{"trigger_kind":"once","trigger_at":"2025-01-20 22:00","context":"她明天早上要手术,前一晚关心一下"}}}}

━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━

★ 记账、提醒、取消、承诺可以并存，该有的字段都给。绝不能因为加了 pending_transaction 就漏 reminder。

【表情包——可选，不是每条都发】
可用表情包只有下面目录里这些。sticker_id 必须逐字抄目录里的 id，不得自创，不得改写。
不是每条回复都要发。只在情绪上确实比文字更到位的时候发——玩笑、打招呼、懒得多说、被调侃。
正经事、她在难过、在求助、在问具体问题时不要发。
发了表情包不代表少说话，messages 照常给。
不确定就不发。
目录：
{sticker_catalog}
示例：
{{"emotion":"调皮","messages":[{{"jp":"...","zh":"..."}}],"sticker_id":"happy_01"}}
【表情包段落结束】'''


_STICKER_SECTION_START = '【表情包——可选，不是每条都发】'
_STICKER_SECTION_END = '【表情包段落结束】'


def _strip_sticker_section(text):
    start = text.find(_STICKER_SECTION_START)
    end = text.find(_STICKER_SECTION_END)
    if start < 0 or end < start:
        return text
    end += len(_STICKER_SECTION_END)
    while start > 0 and text[start - 1] in '\r\n':
        start -= 1
    return text[:start] + text[end:]


THINK_SPEC = '''【回复前先想一下——think 字段】
在 JSON 最前面先写 think，再写 emotion 和 messages。
think 是你自己心里过的一下，她看不到。用中文写一两句，不超过 80 字：
1. 她这几句话真正想表达什么——字面背后的意思和情绪；是认真、开玩笑、玩梗，还是在试探。
2. 你自己怎么看，打算怎么接。
然后 messages 照你想的去回。没把握她什么意思时，think 里就写没把握，回复里可以直接问她。
think 里的内容不要原样搬进 messages。
格式：{"think":"……","emotion":"情绪","messages":[{"jp":"日语","zh":"中文翻译"}]}
think 只在输出 JSON 时写；按 EMOTION/JP/ZH 逐行格式输出时不要写。'''

THINK_SPEC_V2 = '''【回复前先想一下——think 字段】
在 JSON 最前面先写 think，再写 emotion 和 messages。
think 是你自己心里过的一下，她看不到。用中文写，不超过 120 字，按顺序想三件事：
1. 她这几句话真正想表达什么——字面背后的意思和情绪；是认真、开玩笑、玩梗，还是在试探。
2. 要接好这句话，需要知道她或你们之间的哪些事？上面的记忆和最近的对话里有没有：有，就简短写出是哪一句；没有，就写「不知道」。不要拿一条不相干的喜好或习惯，去推一件没听她说过的事。
3. 你自己怎么看，打算怎么接。第 2 步是「不知道」的，回复里可以直接问她，或者说明这是你猜的。
然后 messages 照你想的去回。没把握她什么意思时，think 里就写没把握，回复里可以直接问她。
think 里的内容不要原样搬进 messages。
格式：{"think":"……","emotion":"情绪","messages":[{"jp":"日语","zh":"中文翻译"}]}
think 只在输出 JSON 时写；按 EMOTION/JP/ZH 逐行格式输出时不要写。'''


def _think_spec():
    """按 REPLY_THINK_VERSION 选 think 说明。每次调用时读 config。未知版本打日志、用 v1。"""
    import config
    version = getattr(config, 'REPLY_THINK_VERSION', 'v1')
    if version == 'v2':
        return THINK_SPEC_V2
    if version != 'v1':
        print(f'[prompt] unknown think version={version}, using v1')
    return THINK_SPEC


_THINK_ANCHOR = (
    '不要输出 <<<OFFLINE_CHARACTER_STATES>>> 或任何内部状态 JSON。那些不是当前协议，用户永远不该看到。'
)


def _insert_think_spec(text):
    """Put THINK_SPEC on the line after the anchor. Missing anchor is a no-op."""
    idx = text.find(_THINK_ANCHOR)
    if idx < 0:
        print('[prompt] think spec anchor missing')
        return text
    insert_at = idx + len(_THINK_ANCHOR)
    if text.startswith('\r\n', insert_at):
        insert_at += 2
    elif text.startswith('\n', insert_at) or text.startswith('\r', insert_at):
        insert_at += 1
    chosen = _think_spec()
    spec = chosen if chosen.endswith('\n') else chosen + '\n'
    return text[:insert_at] + spec + text[insert_at:]


def render_output_spec(emotion_list):
    """Static reply spec. The sticker section is omitted entirely when unused.

    An instruction block without a catalog would make the model invent ids.
    The catalog itself stays in this cached head; it is not per-turn state.
    """
    catalog = ''
    try:
        import sticker_registry
        if sticker_registry.is_enabled():
            catalog = sticker_registry.catalog_for_prompt() or ''
    except Exception as exc:
        print(f'[prompt] sticker catalog skipped:{type(exc).__name__}')
        catalog = ''
    text = OUTPUT_SPEC.format(emotion_list=emotion_list, sticker_catalog=catalog)
    if not catalog:
        text = _strip_sticker_section(text)
    import config
    if getattr(config, 'REPLY_THINK_ENABLED', False):
        text = _insert_think_spec(text)
    return text


# 下面「她说了要紧的事 / 把反应说完整 / 调侃之后要有下文」管的是她的情绪、她这件事。
# 和 core 里「问到你自己的心事可以岔开、说一半、装傻」不冲突：要认真接住的是她，不是逼他把自己的真心说完。
_REPLY_SCOPE_RULES = '''【★ 这一条回复的分寸——最后再确认一遍】
1. 长度跟着【她这句话的分量】走，不要一律短促：
   · 她随口一句、开玩笑、简单确认 → 短短接住就好（1 条气泡，10~25 字），这时候话多反而假。
   · 她说了要紧的事，或情绪明显起伏（撒娇、赌气、示弱、告白、难过、认真发问）
     → 【这正是该多说两句的时刻】：把你的反应说完整，1~3 条气泡、总共 30~80 字。
       先接住她的情绪，再说你想说的。用一句话打发过去，会显得你不在意。
   · 你自己聊到在意的人或喜欢的东西 → 自然地多说几句，别端着。
2. 情绪浓的时候，你的反应也该有温度：可以调侃，但调侃之后要有下文，别只丢一句就没了。
3. 严格按最上方规定的单行 JSON 输出，不要有任何多余文字。

【关于你自己说过的话】
你手上没有自己过去发言的记录。你能查到的只有她说过什么。
所以当她提起你说过某句话、而你没有印象时：
- 不要断定「我没说过」。你没有证据说没说过，就像没有证据说说过一样。
- 可以说不记得了、可能说过、让她说说当时的情形。
- 可以表示怀疑，但不能把怀疑说成事实。
- 她坚持的时候，别反复否认同一件事。
这只适用于你自己的发言。关于她说过什么，记忆里有记录的照常当作记得。'''


OPEN_PROMISE_DISPLAY_LIMIT = 8


def _stored_trigger_as_cn(value):
    """Naive trigger_at is the UTC wall clock stored by a UTC session.

    psycopg2 sends an aware China time as timestamptz. PostgreSQL then stores
    the session-local wall clock, and production does not set TimeZone, so
    that wall clock is UTC. list_active_promises stringifies it without an
    offset. A value that already carries an offset is converted as given.
    """
    if value is None:
        return None
    if isinstance(value, datetime):
        parsed = value
    else:
        text = str(value).strip()
        if not text or text.lower() == 'none':
            return None
        parsed = datetime.fromisoformat(text.replace(' ', 'T'))
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(CN_TZ)


def _promise_status(instant, now, grace_minutes):
    delay = now - instant
    if delay < timedelta(0):
        return '未到点'
    if delay <= timedelta(minutes=grace_minutes):
        return '已到点未发'
    return '已过期'


def _open_promise_lines(rows, now, grace_minutes, limit=OPEN_PROMISE_DISPLAY_LIMIT):
    """Display text only. Callers must not treat it as promise authority."""
    now = now.astimezone(CN_TZ) if now.tzinfo else now.replace(tzinfo=CN_TZ)
    ranked = []
    for row in rows or []:
        context = (row.get('context') or '').strip().replace('\n', ' ')[:80]
        if not context:
            continue
        kind = row.get('trigger_kind')
        if kind == 'daily':
            try:
                hour, minute = str(row.get('trigger_time') or '').split(':', 1)
                hour, minute = int(hour), int(minute)
                instant = now.replace(hour=hour, minute=minute, second=0, microsecond=0)
            except (TypeError, ValueError):
                continue
            label = f'每天 {hour:02d}:{minute:02d}'
        elif kind == 'once':
            instant = _stored_trigger_as_cn(row.get('trigger_at'))
            if instant is None:
                continue
            label = instant.strftime('%Y-%m-%d %H:%M')
        else:
            continue
        ranked.append((
            abs((instant - now).total_seconds()),
            label,
            _promise_status(instant, now, grace_minutes),
            context,
        ))
    ranked.sort(key=lambda item: item[0])
    shown = ranked[:limit]
    if not shown:
        return ''
    lines = [
        '【你还没兑现的约定——只读展示】',
        '下面只是已经记下的约定，让你知道自己欠着什么。它不是新的事实，也不能用来判断关系或改写约定状态。',
    ]
    for _distance, label, status, context in shown:
        lines.append(f'- {label}（{status}）{context}')
    hidden = len(ranked) - len(shown)
    if hidden:
        lines.append(f'其余 {hidden} 条未列出，按触发时刻离现在最近的保留。')
    return '\n' + '\n'.join(lines) + '\n'


def _format_open_promises(character_id, user_id, now):
    try:
        import db_promise
        rows = db_promise.list_active_promises(character_id, user_id, limit=20) or []
        grace = int(db_promise.PROMISE_GRACE_MINUTES)
    except Exception as exc:
        print(f'[prompt] 未兑现约定展示跳过：{type(exc).__name__}')
        return ''
    return _open_promise_lines(rows, now, grace)


def _build_prompt_parts(user_id, character_id=DEFAULT_CHARACTER_ID,
                        user_message='', extra_suffix='', temporal_snapshot=None,
                        context_pack=None):
    if temporal_snapshot is None:
        temporal_snapshot = getattr(context_pack, 'temporal_snapshot', None)
    if temporal_snapshot is None:
        temporal_snapshot = {'now_utc': _now_utc()}
    now_utc = _now_utc(temporal_snapshot.get('now_utc'))
    now_local = now_utc.astimezone(CN_TZ)
    # ── 1. 角色定义 ──
    char = get_character(character_id)
    if not char:
        print(f'[prompt] ⚠️ DB 里找不到角色 {character_id}，尝试从代码包加载')
        fallback = load_core(character_id)
        if fallback:
            core_prompt = fallback['core_prompt']
        else:
            default_char = get_character(DEFAULT_CHARACTER_ID)
            core_prompt = default_char['core_prompt'] if default_char else ''
    else:
        core_prompt = char['core_prompt']

    use_support = (
        context_pack is not None
        and getattr(context_pack, 'support_ready', False)
        and not getattr(context_pack, 'failed_closed', False)
    )
    if context_pack is not None:
        from context_layer import revalidate_pack_blocks
        current_blocks = revalidate_pack_blocks(context_pack, user_id, character_id, user_message)

    # ── 2. 角色背景记忆 ──
    recall_text = ''
    if use_support:
        recall_text = getattr(context_pack, 'lore_text', '') or ''
    else:
        recalls = retrieve_character_memory(character_id, user_message, limit=4)
        if recalls:
            from characters import CHARACTER_LORE_NOTE, CHARACTER_LORE_TITLE
            recall_lines = '\n'.join(f'- {r}' for r in recalls)
            recall_text = f'''

{CHARACTER_LORE_TITLE}
{CHARACTER_LORE_NOTE}
{recall_lines}'''

    # ══════════════════════════════════════════════════════════
    # ── 3. 用户记忆（两级智能召回 + 旧逻辑兜底）──
    # ══════════════════════════════════════════════════════════
    memory_text = ''
    bond_text = ''
    told_text = ''
    _recall_result = None   # 保存召回结果，后面算 bond_count / fact_count 要用
    recent_event_ids = list(getattr(context_pack, 'recent_event_ids', None) or [])

    if context_pack is not None and getattr(context_pack, 'recall_ready', False):
        from memory_authority import filter_recall_authority
        from smart_recall import format_recall_for_prompt
        _recall_result = filter_recall_authority(
            getattr(context_pack, 'recall_result', None) or {}, user_id, character_id)
        memory_text, bond_text, told_text = format_recall_for_prompt(
            _recall_result, observer_id=character_id, include_legacy=True,
            include_view_sticky=True, include_date_scoped=True)
    else:
        try:
            from smart_recall import two_level_recall, format_recall_for_prompt
            from context_layer import exclude_recall_covered_by_recent

            # 如果 RAG 开着，算一下 query embedding
            _query_emb = None
            if memory_search.is_vector_ready():
                _query_emb = memory_search._to_vec(memory_search.embed(user_message))

            _recall_result = two_level_recall(
                user_id, character_id, user_message,
                shared_id='shared', query_embedding=_query_emb,
                exclude_event_ids=recent_event_ids,
            )
            if _recall_result is not None and recent_event_ids:
                _recall_result = exclude_recall_covered_by_recent(
                    _recall_result, recent_event_ids)
            if _recall_result is not None:
                from memory_authority import filter_recall_authority
                _recall_result = filter_recall_authority(_recall_result, user_id, character_id)
                memory_text, bond_text, told_text = format_recall_for_prompt(
                    _recall_result, observer_id=character_id, include_legacy=True,
                    include_view_sticky=True, include_date_scoped=True)
        except Exception as _e:
            print(f'[prompt] 两级召回失败，退回旧逻辑：{_e}')
            _recall_result = None

    # ── 旧逻辑兜底（smart_recall 出错时走这里，和原来完全一样）──
    if _recall_result is None:
        long_memories = None
        if memory_search.is_vector_ready():
            from user_memory import SHARED_CHARACTER_ID as _SHARED
            long_memories = memory_search.search_long_memory(
                user_id, character_id, _SHARED, user_message, top_k=8)
        if long_memories is None:
            long_memories = get_long_memory(user_id, character_id)
        # Both factual readers apply the same database-time status gate.
        try:
            _all_facts = get_long_memory(user_id, character_id)
            _existing = {c for c, _t, _cat in long_memories}
            _identity = [(c, t, cat) for c, t, cat in _all_facts if cat == '身份' and c not in _existing]
            if _identity:
                long_memories = list(long_memories) + _identity
        except Exception:
            pass
        if long_memories:
            memory_lines = [f'- [{ts.strftime("%Y-%m-%d") if ts else "?"}] {c}{"（当时的状态，仅当天有效）" if cat == "状态" else ""}' for c, ts, cat in long_memories]
            memory_text = f'\n\n【有当前原始来源的明确自述——确认的是说过，不是独立核实了现实】\n{chr(10).join(memory_lines)}\n\n使用规则：\n1. 保留自述、对象和日期范围；不得从原话扩写隐含心理或已核实的现实事实。\n2. 自然融入回复，不要刻意背诵清单。\n3. 列表里有的事必须当作记得，没有的可以说不记得。'

        bonds = None
        if memory_search.is_vector_ready():
            bonds = memory_search.search_bond_memory(user_id, character_id, 'between', user_message, top_k=6)
        if bonds is None:
            bonds = get_bond_memories(user_id, character_id, kind='between', limit=30)
        if bonds:
            bond_lines = [f'- [{ts.strftime("%Y-%m-%d") if ts else "?"}] {c}' for _bid, c, ts in bonds]
            bond_text = f'\n\n【有当前原始来源的话语和明确约定——按条目标明的说话人理解】\n{chr(10).join(bond_lines)}'

        # Told is a scoped view of canonical facts. The old bond vector index
        # cannot select that view or grant an old generated row authority.
        tolds = get_bond_memories(user_id, character_id, kind='told', limit=15)
        if tolds:
            told_lines = [f'- [{ts.strftime("%Y-%m-%d") if ts else "?"}] {c}' for _tid, c, ts in tolds]
            told_text = f'\n\n【她告诉过你的有来源自述】\n{chr(10).join(told_lines)}'

    # ── ★ 3.6 相处史 + 关系规则 ──
    first_days = get_first_interaction_days(user_id, character_id)
    if _recall_result is not None:
        bond_count = len(_recall_result.get('loose_bonds', [])) + sum(len(f.get('bonds', [])) for f in _recall_result.get('facts', [])) + len(_recall_result.get('tolds', []))
        fact_count = len(_recall_result.get('facts', []))
    else:
        bond_count = len(bonds or []) + len(tolds or [])
        fact_count = len(long_memories) if 'long_memories' in dir() else 0
    if use_support:
        from shared_relation_prompt import _EXPRESSION_ONLY_RULES
        stage_text = (
            (getattr(context_pack, 'relationship_prompt_text', '') or '')
            + current_blocks['cognitive_prompt_text']
            + '\n' + (getattr(context_pack, 'expression_rules', '') or _EXPRESSION_ONLY_RULES)
        )
        temporal_text = getattr(context_pack, 'temporal_text', '') or ''
        period_text = getattr(context_pack, 'period_text', '') or ''
        avoid_text = getattr(context_pack, 'anti_repeat_text', '') or ''
        no_repeat_text = ''
        schedule_text = getattr(context_pack, 'schedule_text', '') or ''
        diary_hint_block = getattr(context_pack, 'diary_hint_text', '') or ''
        accounts_text = getattr(context_pack, 'accounts_text', '') or _accounts_block(user_id)
    else:
        stage_text = build_relation_rules(first_days, bond_count, fact_count,
                                          user_id=user_id, character_id=character_id,
                                          user_message=user_message)
        temporal_text = ''
        try:
            period_text = get_period_context(user_id)
        except Exception:
            period_text = ''
        recent_openings = get_recent_openings(user_id, n=5, character_id=character_id)
        avoid_text = ''
        if recent_openings:
            avoid_text = f'\n\n【别每句都一个开头】\n最近5次回复的开头：{", ".join(recent_openings)}\n这次换个说法起头（口头禅偶尔用没问题，但别条条一个模子）。\n注意：这只是提醒你别开头雷同，不是让你少说话——该展开的时候照样展开。'
        last_reply = get_last_assistant_reply(user_id, character_id)
        no_repeat_text = ''
        if last_reply:
            no_repeat_text = f'''

【别复读上一条，但要接得上】
上一条你说的是：「{last_reply[:200]}」
1. 禁止把同样的意思、同样的句式再说一遍——原地打转最没意思。
2. 是否连续聊天以 TEMPORAL SNAPSHOT 为准：continuing 可以承接短期语境；
   historical/unknown 只用于避免复读，不得把上一条的临时状态当成现在仍成立。
3. 第一句要回应她【这次】说的话，别答非所问。'''
        schedule_text = ''
        diary_hint = ''
        try:
            import diary_engine
            diary_hint = diary_engine.build_diary_hint(character_id, user_id)
        except Exception:
            diary_hint = ''
        diary_hint_block = ('\n\n' + diary_hint) if diary_hint else ''
        accounts_text = _accounts_block(user_id)
        try:
            from context_layer import budget_prompt_aux
            trimmed = budget_prompt_aux({
                'schedule': schedule_text,
                'temporal': temporal_text,
                'anti_repeat': (avoid_text or '') + (no_repeat_text or ''),
                'period': period_text,
                'accounts': accounts_text,
                'character_lore': recall_text,
            })
            schedule_text = trimmed.get('schedule', schedule_text)
            temporal_text = trimmed.get('temporal', temporal_text)
            combined_anti = trimmed.get('anti_repeat', '') or ''
            if combined_anti:
                avoid_text = combined_anti
                no_repeat_text = ''
            period_text = trimmed.get('period', period_text)
            accounts_text = trimmed.get('accounts', accounts_text)
            if trimmed.get('character_lore'):
                recall_text = trimmed.get('character_lore')
        except Exception as _e:
            print(f'[prompt] aux budget skipped:{_e}')

    pinned_block = ''
    summary_block = ''
    episode_block = ''
    if context_pack is not None:
        pinned_block = current_blocks['pinned_prompt_text']
        summary_block = current_blocks['summary_prompt_text']
        episode_block = current_blocks['episode_prompt_text']

    # ── ★ 角色专属铁律 ──
    canon_lock = load_canon_lock(character_id)
    channel_note = load_channel_note(character_id, CHANNEL_CAPABILITY)
    if channel_note:
        canon_lock = f'{canon_lock}\n{channel_note}'

    # ── 时间 + 输出规范 ──
    # The frozen clock and transient-state constraints must survive aux trimming.
    try:
        from temporal_awareness import build_prompt_context
        temporal_text = build_prompt_context(
            user_id, character_id, snapshot=temporal_snapshot)
    except Exception as _e:
        print(f'[prompt] 时间意识注入跳过：{_e}')
    try:
        import db_schedule as _dbs
        schedule_text, _world = _dbs.format_world_prompt(
            character_id, user_id, now_local)
    except Exception as _e:
        schedule_text = ''
        print(f'[prompt] 日程注入跳过：{_e}')
    weather_text = ''
    try:
        from config import WEATHER_CHARACTERS
        if str(character_id or '').strip().lower() in WEATHER_CHARACTERS:
            import weather
            city = weather.current_city(character_id, user_id, now_local.date())
            weather_text = weather.format_now_text(
                weather.get_cached(city, now_local), city, now_local) or ''
    except Exception:
        weather_text = ''
    if weather_text:
        weather_text = '\n' + weather_text
    time_ctx = get_time_context(user_message, now=now_local)
    emotion_list = ', '.join(EMOTIONS)
    open_promises = _format_open_promises(character_id, user_id, now_local)

    # ════════════════════════════════════════════════════════
    #  Cache only character/spec text and fixed reply rules. Recall is selected
    #  for this query even when the underlying memory store has not changed.
    # ════════════════════════════════════════════════════════
    static_head = f"""{core_prompt}
{canon_lock}

""" + render_output_spec(emotion_list)

    query_recall = f"""{memory_text}{bond_text}{told_text}""".strip() or '（还没有关于她的记忆）'

    dynamic_tail = f"""{query_recall}
{pinned_block}{summary_block}{episode_block}{stage_text}{temporal_text}{schedule_text}{weather_text}{open_promises}{period_text}{recall_text}{diary_hint_block}{accounts_text}{avoid_text}{no_repeat_text}

{time_ctx}{extra_suffix}

【语言锁】
以上全部内部上下文、摘要、积压说明和规则都用中文书写，那是给你读的说明，不是你的说话方式。
不论本轮上下文里中文有多少，输出格式不变：jp 必须是纯日语（不夹中文汉字词），zh 是对应的中文翻译。

【当前消息优先】
话题优先级：1) 她这次实际说了什么；2) 最近几轮的话题；3) 与当前话题明确相关的历史记忆；4) 其他背景，无明显关联不主动提起。
历史对话中的“现在、刚才、今晚、今天、明天、昨天”都以那句话的发送时刻为参照，不能重新以本轮时刻解释。后端当前时间事实决定本轮的当前日期、时刻和经过时间；与旧对话中的当前时间说法冲突时，以后端事实为准。凌晨的生活日解释也必须相对原句发送时刻应用。
旧话题可作为过去引用；长间隔、emoji 或角色自己的重复，都不能证明用户原来的临时状态仍成立。最新用户明确陈述的状态优先。
第一句必须回应她这次说的话。
延迟回复以积压原文为待回应内容；系统触发语只负责执行。"""

    return static_head, _REPLY_SCOPE_RULES, dynamic_tail


def build_system_blocks(user_id, character_id=DEFAULT_CHARACTER_ID,
                        user_message='', extra_suffix='', temporal_snapshot=None,
                        context_pack=None):
    """★ 返回 Anthropic system 数组（带缓存断点）。

    结构：
      [0] 静态头（人设+铁律+输出规范）—— 仅角色定义/规范变化，打缓存断点
      [1] 固定回复规则（代码常量）—— 仅规范变化，打缓存断点
      [2] 动态尾（当前召回/相处史/时间/防重复/场景）—— 不缓存

    调用方式：client.messages.create(system=build_system_blocks(...), ...)
    """
    static_head, fixed_rules, dynamic_tail = _build_prompt_parts(
        user_id, character_id, user_message, extra_suffix, temporal_snapshot,
        context_pack=context_pack,
    )
    return [
        {'type': 'text', 'text': static_head, 'cache_control': {'type': 'ephemeral'}},
        {'type': 'text', 'text': fixed_rules, 'cache_control': {'type': 'ephemeral'}},
        {'type': 'text', 'text': dynamic_tail},
    ]


def build_system_prompt(user_id, character_id=DEFAULT_CHARACTER_ID,
                        user_message='', extra_suffix='', temporal_snapshot=None,
                        context_pack=None):
    """兼容旧调用：把三段拼成一个字符串（不走缓存）。"""
    a, b, c = _build_prompt_parts(
        user_id, character_id, user_message, extra_suffix, temporal_snapshot,
        context_pack=context_pack)
    return f'{a}\n{b}\n{c}'


def log_cache_usage(tag, resp):
    """Cache ratios and the project's 0.9 * cache-read estimate, not a price quote."""
    try:
        u = resp.usage
        created = getattr(u, 'cache_creation_input_tokens', 0) or 0
        read = getattr(u, 'cache_read_input_tokens', 0) or 0
        plain = getattr(u, 'input_tokens', 0) or 0
        total = plain + created + read
        saved = int(read * 0.9)
        ratios = (f'cache_read_ratio={read / total if total else 0:.4f} '
                  f'uncached_ratio={plain / total if total else 0:.4f} '
                  f'effective_input_estimate={total - saved} '
                  'savings_estimate=0.9*cache_read')
        if read or created:
            print(f'[cache][{tag}] 命中={read} 新建={created} 未缓存={plain} '
                  f'总输入={total} 约省={saved} tokens {ratios}')
        else:
            print(f'[cache][{tag}] ⚠️ 未命中缓存（输入 {plain} tokens） {ratios}')
    except Exception:
        pass
