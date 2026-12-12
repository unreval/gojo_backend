"""环境变量、常量"""
import os
from datetime import timezone, timedelta
# ═══════════════════════════════════════
#  模型分配(可通过环境变量覆盖)
# ═══════════════════════════════════════
# MODEL_MAIN: 角色扮演主体(chat/voice/story/group/image)—— Anthropic 家族,保留 prompt cache
MODEL_MAIN = os.getenv('MODEL_MAIN', 'claude-opus-4-6')

# MODEL_JP_AUX: 日语辅助任务(流式语音/提醒/scheduler 反应/主动消息)—— Haiku 便宜快
MODEL_JP_AUX = os.getenv('MODEL_JP_AUX', 'claude-haiku-4-5-20251001')

MODEL_MID = os.getenv('MODEL_MID', 'claude-sonnet-4-6')

# Translation diagnostics do not veto a reply; true restores strict checks.
TRANSLATION_CHECKS_BLOCKING = os.getenv(
    'TRANSLATION_CHECKS_BLOCKING', 'false').strip().lower() in ('1', 'true')

# Last-attempt Chinese prose can be translated into Japanese. Default off, so
# the jp_not_japanese gate still drops the reply until an operator enables it.
TRANSLATE_FALLBACK_ENABLED = os.getenv(
    'TRANSLATE_FALLBACK_ENABLED', 'false').strip().lower() in ('1', 'true')

# Schedule claim diagnostics do not veto a reply; true restores strict checks.
# These guards compare the reply's wording against the canonical world. They
# carry no authority: commit_schedule_transition is the only path to schedule
# facts and revalidates in its own transaction, so a lexical miss must not cost
# the user a reply. Intent preflight stays blocking and is not covered here.
SCHEDULE_CLAIM_CHECKS_BLOCKING = os.getenv(
    'SCHEDULE_CLAIM_CHECKS_BLOCKING', 'false').strip().lower() in ('1', 'true')

# 候选产生独立于聊天；默认关闭，启用后也默认只记录影子结果。
CANDIDATE_PRODUCER_ENABLED = os.getenv(
    'CANDIDATE_PRODUCER_ENABLED', 'false').strip().lower() in ('1', 'true')
CANDIDATE_PRODUCER_SHADOW = os.getenv(
    'CANDIDATE_PRODUCER_SHADOW', 'true').strip().lower() not in ('0', 'false')
# 候选只回溯最近若干天；<=0 表示不设窗口（恢复旧行为，用于回滚）。
try:
    CANDIDATE_PRODUCER_LOOKBACK_DAYS = int(
        os.getenv('CANDIDATE_PRODUCER_LOOKBACK_DAYS', '7') or 7)
except (TypeError, ValueError):
    CANDIDATE_PRODUCER_LOOKBACK_DAYS = 7

# 思维链快链。默认关闭，关闭时不查库、不调模型。理解和看法不是权威。
THINKING_FAST_ENABLED = os.getenv(
    'THINKING_FAST_ENABLED', 'false').strip().lower() in ('1', 'true')
THINKING_PROMPT_VERSION = (os.getenv('THINKING_PROMPT_VERSION', 'neutral_v0') or 'neutral_v0').strip()
try:
    THINKING_FAST_DAILY_LIMIT = int(
        os.getenv('THINKING_FAST_DAILY_LIMIT', '20') or 20)
except (TypeError, ValueError):
    THINKING_FAST_DAILY_LIMIT = 20

# 表达层便利贴。默认关闭：不改提示词，也不把 perspective 写成便利贴。
# 聊天读取另有开关，默认同样关闭。
STICKY_VIEW_ENABLED = os.getenv(
    'STICKY_VIEW_ENABLED', 'false').strip().lower() in ('1', 'true')
# 按日期取那天的 long_memory。默认关闭：不解析日期，提示词也不加那天的记录。
DATE_RECALL_ENABLED = os.getenv(
    'DATE_RECALL_ENABLED', 'false').strip().lower() in ('1', 'true')
# 互相喜欢 / 确定关系。默认关闭：不识别新说法，也不读取这两项。
RELATIONSHIP_MILESTONE_ENABLED = os.getenv(
    'RELATIONSHIP_MILESTONE_ENABLED', 'false').strip().lower() in ('1', 'true')
STICKY_VIEW_IN_CHAT = os.getenv(
    'STICKY_VIEW_IN_CHAT', 'false').strip().lower() in ('1', 'true')
try:
    STICKY_VIEW_DAILY_LIMIT = int(os.getenv('STICKY_VIEW_DAILY_LIMIT', '8') or 8)
except (TypeError, ValueError):
    STICKY_VIEW_DAILY_LIMIT = 8
try:
    STICKY_VIEW_MAX_AGE_HOURS = int(
        os.getenv('STICKY_VIEW_MAX_AGE_HOURS', '48') or 48)
except (TypeError, ValueError):
    STICKY_VIEW_MAX_AGE_HOURS = 48

# 表情包冷却是快环确定性规则,不调模型。非正整数回落到默认。
def _sticker_window(name, default):
    try:
        value = int(os.getenv(name, str(default)) or default)
    except (TypeError, ValueError):
        return default
    return value if value > 0 else default


STICKER_COOLDOWN_TURNS = _sticker_window('STICKER_COOLDOWN_TURNS', 3)
STICKER_REPEAT_WINDOW = _sticker_window('STICKER_REPEAT_WINDOW', 10)

# MODEL_CN_AUX: 中文辅助任务(记忆提取/日记生成/纠错)—— DeepSeek 便宜、中文好
MODEL_CN_AUX = os.getenv('MODEL_CN_AUX', 'deepseek-v4-flash')

# DeepSeek 配置(MODEL_CN_AUX 走 DS 时使用)
DEEPSEEK_KEY = os.getenv('DEEPSEEK_KEY', '')
DEEPSEEK_BASE_URL = os.getenv('DEEPSEEK_BASE_URL', 'https://api.deepseek.com')

# 对指定的临时 HTTP 故障及连接建立失败做有界重试；5xx 不保证上游未生成/计费。
# PROVIDER_TRANSPORT_ATTEMPTS 是每个语义候选的外层总尝试次数（1 = 关闭外层重试）。
# 普通路径的 HTTP 次数上限为 attempts * (1 + SDK max_retries)；
# 默认刻意保持 2，与当前 SDK max_retries=1 合计最多 4 次，schema 回退另计。
PROVIDER_TRANSPORT_ATTEMPTS = max(1, min(4, int(
    os.getenv('PROVIDER_TRANSPORT_ATTEMPTS', '2'))))
PROVIDER_TRANSPORT_BACKOFF_SECONDS = max(0.0, min(5.0, float(
    os.getenv('PROVIDER_TRANSPORT_BACKOFF_SECONDS', '0.4'))))

# Generation JSON schema. Set GENERATION_JSON_SCHEMA=0 when a relay cannot
# honor output_config, then restart. The default stays on.
GENERATION_JSON_SCHEMA = os.getenv(
    'GENERATION_JSON_SCHEMA', '1').strip() not in ('0', 'false', 'False')

# 主聊天回复前先写 think（她想表达什么／我怎么看）。默认关。
# think 不显示、不落库、不进记忆，见 INV-GEN-002。
REPLY_THINK_ENABLED = os.getenv(
    'REPLY_THINK_ENABLED', 'false').strip().lower() in ('1', 'true')

# think 的版本。v1 = 她想表达什么／我怎么看；v2 = 多一步「我知不知道」。
# 只在 REPLY_THINK_ENABLED 为真时生效。未知值按 v1 处理。
REPLY_THINK_VERSION = (os.getenv('REPLY_THINK_VERSION', 'v1') or 'v1').strip().lower()

def _positive_seconds(name, default):
    try:
        value = float(os.getenv(name, str(default)))
    except (TypeError, ValueError):
        return float(default)
    return value if value > 0 else float(default)


# Short bound for the schema probe only. A relay that hangs on output_config
# must not hold the reply for the normal client timeout.
GENERATION_SCHEMA_PROBE_TIMEOUT = _positive_seconds(
    'GENERATION_SCHEMA_PROBE_TIMEOUT', 20)

ANTHROPIC_KEY = os.environ.get('ANTHROPIC_KEY', '')
FISH_KEY      = os.environ.get('FISH_KEY', '')
FISH_VOICE_ID = os.environ.get('FISH_VOICE_ID', 'bfcbd07c927742d6803f52084f6bb776')
FISH_MODEL    = os.environ.get('FISH_MODEL', 's2.1-pro').strip() or 's2.1-pro'
GROQ_KEY      = os.environ.get('GROQ_KEY', '')
DATABASE_URL  = os.environ.get('DATABASE_URL', '')
TTS_PROVIDER  = os.environ.get('TTS_PROVIDER', 'fish')

# 硬件通道。描述眼下设备能传递什么，只能由部署环境设定。
# 不得由关系状态、认知状态或模型输出改写。
CHANNEL_CAPABILITY = (os.getenv('CHANNEL_CAPABILITY', 'remote') or 'remote').strip().lower()

# 真实天气只给生活在现实城市里的角色。minato 不在现实世界的城市里。
WEATHER_CHARACTERS = frozenset(
    part.strip().lower()
    for part in (os.getenv('WEATHER_CHARACTERS', 'gojo,geto') or 'gojo,geto').split(',')
    if part.strip()
)

CN_TZ = timezone(timedelta(hours=8))

EMOTION_TAGS = {
    '平静': '(calm)',
    '自信': '(confident)',
    '嘲讽': '(sarcastic, mocking)',
    '开心': '(excited, happy)',
    '激动': '(excited)',
    '温柔': '(gentle, tender)',
    '认真': '(serious)',
    '疑惑': '(puzzled, questioning)',
    '调皮': '(playful, teasing)',
    '悲伤': '(sad)',
    '愤怒': '(angry)',
}
EMOTIONS = list(EMOTION_TAGS.keys())

# 默认角色（前端不传 character_id 时用这个）
DEFAULT_CHARACTER_ID = 'gojo'
