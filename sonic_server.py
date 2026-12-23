"""文声本地服务：静态页面 + 大模型情绪分析代理（key 不出现在前端）。

Key 的两种来源（优先级从高到低）：
1. 页面「API Key 设置」里填的 Key（随请求头 X-LLM-Key / X-Suno-Key 发到本机服务，只存在浏览器里）
2. 环境变量 QNAI_API_KEY / SUNO_API_KEY（留空也能启动，只是 AI 与 Suno 功能不可用，本地词典模式照常工作）
"""
import concurrent.futures, hashlib, json, os, random, re, sys, threading, time, urllib.request, urllib.error, webbrowser, uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import quote, urlparse, parse_qs

HERE = os.path.dirname(os.path.abspath(__file__))
BASE = os.environ.get("QNAI_BASE", "https://api.qnaigc.com/bypass/openai/v1").rstrip("/")
MODEL = os.environ.get("QNAI_MODEL", "deepseek/deepseek-v4-flash")
PORT = int(os.environ.get("PORT", "8766"))

SUNO_BASE = os.environ.get("SUNO_BASE", "https://www.suno-api.io/api").rstrip("/")
SUNO_MODEL = os.environ.get("SUNO_MODEL", "suno-v6.1")

_REQ = threading.local()


def _set_req(headers):
    """把页面传来的 Key / 接口地址 / 模型名放进当前请求线程，优先级高于本机配置文件。"""
    def h(name):
        v = (headers.get(name) or "").strip()
        return v[:400]
    key = h("X-LLM-Key")
    base = h("X-LLM-Base").rstrip("/")
    if base and not re.match(r"^https?://", base, re.I):
        base = ""
    _REQ.llm_key = key
    _REQ.llm_base = base
    _REQ.llm_model = h("X-LLM-Model")[:80]
    _REQ.suno_key = h("X-Suno-Key")
    # 自带 Key 演示模式：只认页面传来的 Key，不回退到本机环境变量
    _REQ.own_key = (headers.get("X-Own-Key") or "").strip() == "1"


DB_FILE = os.path.join(HERE, "emotion_db.json")
NETEASE_UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
              "(KHTML, like Gecko) Chrome/131.0 Safari/537.36")
GROW_SEEDS = ["治愈", "温暖", "燃", "热血", "孤独", "伤感", "宁静", "思念", "浪漫", "悬疑",
              "怀旧", "空灵", "压抑", "愤怒", "青春", "暗黑", "律动", "助眠", "庄严", "荒诞"]
# 提示词版本：写进分析缓存 key，改过 SYSTEM / 成长种子后旧缓存自动失效，避免继续吐出带 brass 的旧描述词
PROMPT_VER = "p8"
GRAMMAR = set("the a an and or of with in on at to for from by is are be as it its this that then into over "
              "very while without through across under".split())

SYSTEM = (
    "你是文学情绪分析器兼配乐提示词撰写者。把用户给出的文章按叙事顺序切成 4-14 个连续片段，覆盖全文，不改写原文。\n"
    "对每个片段，先做三层解读，再给情绪分数和配乐词：\n"
    "1. surface 表层：人物在做什么、说了什么，字面情绪（一句中文）。\n"
    "2. subtext 潜层：潜台词——反讽、克制、言不由衷、表面平静下的暗流（一句中文，没有就写「无」）。\n"
    "3. function 功能：这段在整篇情绪弧线里的作用，只能填：铺垫 / 推进 / 转折 / 高潮 / 余韵。\n"
    "4. imagery 通感：这段的意象、节奏（短句急促/长句舒缓）、时间感（回忆/当下）、视角，用来决定配器与音色（一句中文）。\n"
    "然后给情绪分数（0-100 整数，代表主导情绪）：\n"
    "- valence：情感明暗。0=极度阴暗沉重，50=中性，100=极度明亮温暖\n"
    "- arousal：情绪强度。0=完全平静舒缓，100=极度激烈紧张\n"
    "再写多重情感：\n"
    "- primary：主导情绪，一个中文词，带 weight（0-1 权重，通常 0.6-0.9）和它自己的 v/a 坐标（0-100，与上面的 valence/arousal 一致）。\n"
    "- secondary：2-3 个与主导并存或相反的情绪词，各带 weight（0-1）和 v/a 坐标（0-100）。用来做音乐对位：例如主导亮、次级暗，就是「笑着哭」的张力。\n"
    "再写音乐：\n"
    "- palette：该段配器模板，六选一：piano（钢琴独奏/轻伴奏）、guitar（木吉他/民谣）、strings（弦乐/管弦）、synth（律动电子/合成器）、folk（民乐：古筝/笛/琵琶/二胡）、daily（轻快日常：尤克里里/木吉他扫弦、马林巴/卡林巴、口哨、拍手、跳跃贝斯，短促有弹性的生活律动）。判断依据是本段场景、意象、人物动作与题材气质，而不是只看情绪明暗；例如病房走廊→piano，老屋院子/乡间旅途→guitar，冷峻都市/球场/追逐→synth，武侠/古风/传统节庆→folk，葬礼/战争/宏大仪式才用 strings，日常轻松愉快/生活流/周末/咖啡/散步/做饭/摸鱼/萌宠/美食/校园日常/治愈系 vlog→daily。\n"
    "  · 题材硬约束：只要原文是武侠、古风、仙侠、江湖、古代宫廷、历史旧事、传统节庆、中式庭院年节这类中式传统题材，palette 必须选 folk，不要因为情绪孤寂或伤感就改选 piano、guitar、daily；why 里要说明用古筝/笛/琵琶/二胡等哪件民乐器。\n"
    "  · 只有现代都市、病房、办公室、校园等现代场景才用 piano / guitar / synth / daily，不要给古风题材套钢琴或轻快流行。\n"
    "  · 日常轻松愉快硬约束：只要原文是轻松、愉快、俏皮、可爱的日常生活、周末、咖啡、散步、做饭、摸鱼、萌宠、美食、亲子、校园日常这类生活流，palette 必须选 daily，不要习惯性选 piano 或 guitar；music 必须写出 acoustic guitar / ukulele 扫弦律动、bouncy bass、handclaps 或 shaker，bpm 写 100-118，bright major / major pentatonic，节奏有弹性、带重复的记忆点。\n"
    "- genre：该段风格，一个英文短词或短语（2-4 词），与 palette 一致且贴合原文气质；要写出有辨识度的曲风流派，不要只描述乐器，如 jazz lounge、lo-fi hip-hop、post-rock、synthwave、trip-hop、music box、chamber folk、folk ballad、bossa nova、guzheng ballad、chinese traditional、indie pop、acoustic funk、ukulele pop、happy vlog；同一篇里相邻段落尽量换着用，不要从头到尾反复 solo piano ballad / minimalist piano。palette=folk 时 genre 要体现中式/民乐味道（如 chinese traditional、guzheng ballad、wuxia score）；palette=daily 时 genre 要体现轻快生活感（如 indie pop、acoustic funk、ukulele pop、bossa nova、happy vlog）。\n"
    "- why：一句中文（15-30 字）说明为什么选这套配器与风格，要引用原文里的具体场景或意象。\n"
    "- music：该段英文配乐描述词，12-28 词，写清配器、bpm、调性/和声色彩、节奏密度、力度、情绪质感，可直接粘贴给音乐生成模型；不要人声、歌词、歌手名、歌名；要体现 primary 与 secondary 的对位（如 bright major melody over dark minor pad）；所用的主奏乐器必须与 palette 一致。\n"
    "  · 配器要从本段的场景、意象、人物动作里长出来（例：病房走廊→sparse upright piano；老屋院子→fingerpicked acoustic guitar；球场→driving electronic pulse；雨夜街道→muted electric piano；江湖客栈/古代庭院→guzheng、pipa、erhu 或 bamboo flute；周末咖啡/日常摸鱼/轻快生活→funky acoustic guitar groove, ukulele strums, marimba melody, handclaps, shaker, bouncy bass, ~108 bpm, bright major），优先 1-2 件主奏乐器，最多 3 件；palette=folk 时 music 必须写出具体民乐器名和 pentatonic 五声音阶；palette=daily 时 music 必须包含 acoustic guitar 或 ukulele 的扫弦律动、bouncy bass、handclaps 或 shaker，以及 100-118 bpm 和 bright major。\n"
    "  · 除非原文本身就是战争、英雄史诗、大型庆典这类宏大场面，否则禁止使用 epic、cinematic、trailer、orchestral swell、brass、timpani、soaring strings、choir、grand 这类大片堆砌词；全篇也不要每段都套「钢琴+弦乐+鼓+高潮涌起」同一套模板。\n"
    "最后写整体：\n"
    "- arc：整篇情绪弧线，含 type（先抑后扬/先扬后抑/平缓/波浪）、turns（转折点段号数组）、climax（高潮段号）、ending（结尾情感余韵，一句中文）。\n"
    "- prompt：整首英文总描述词 60-110 词，按时间顺序说明情绪走向、对位与配器如何随段落变化；骨架用与原文场景相符的 1-2 件主奏乐器，不要写成史诗大片预告，禁止人声、歌词、歌手名。prompt 里提到的主奏乐器必须与各段 palette 一致：如果各段都是 guitar，prompt 就不能以 piano 开头说「A solo piano piece begins」；配器随段落变化时也要按各段 palette 的实际顺序写。\n"
    "只输出 JSON，不要解释，不要 Markdown 代码块。格式：\n"
    '{"prompt":"...","arc":{"type":"...","turns":[2],"climax":3,"ending":"..."},'
    '"segments":[{"text":"原文摘录","valence":0,"arousal":0,"surface":"...","subtext":"...","function":"推进","imagery":"...",'
    '"primary":{"word":"...","weight":0.8,"v":70,"a":35},'
    '"secondary":[{"word":"...","weight":0.4,"v":30,"a":40}],'
    '"palette":"piano","genre":"solo piano ballad","why":"病房走廊深夜守候，用稀疏钢琴最贴","music":"..."}]}'
)


def load_key():
    k = getattr(_REQ, "llm_key", "")
    if k:
        return k
    if getattr(_REQ, "own_key", False):
        return ""
    return os.environ.get("QNAI_API_KEY", "").strip()


def load_base():
    return getattr(_REQ, "llm_base", "") or BASE


def load_model():
    return getattr(_REQ, "llm_model", "") or MODEL


def parse_json(text):
    t = text.strip()
    t = re.sub(r"^```(?:json)?\s*|\s*```$", "", t, flags=re.S)
    i, j = t.find("{"), t.rfind("}")
    if i < 0 or j <= i:
        raise ValueError("响应里没有 JSON")
    return json.loads(t[i:j + 1])


def call_llm(system, user, max_tokens=3600, temperature=0.2):
    key = load_key()
    if not key:
        raise RuntimeError("缺少 API key：请设置环境变量 QNAI_API_KEY，或在页面右上角「API Key 设置」里填入")
    model = load_model()
    body = {
        "model": model,
        "messages": [
            {"role": "system", "content": system},
            {"role": "user", "content": user},
        ],
        "max_tokens": max_tokens,
        "temperature": temperature,
        "stream": False,
    }
    # deepseek 思考模式单次要 100-300 秒且高峰期会超时；结构化拆解任务关掉思考后约 10-30 秒，质量足够
    # 需要思考能力时设环境变量 QNAI_THINK=1 打开
    if "deepseek" in model.lower() and os.environ.get("QNAI_THINK") != "1":
        body["thinking"] = {"type": "disabled"}
    req = urllib.request.Request(
        load_base() + "/chat/completions",
        data=json.dumps(body, ensure_ascii=False).encode("utf-8"),
        headers={"Authorization": "Bearer " + key, "Content-Type": "application/json"},
        method="POST",
    )
    # 深度思考模型单次要 100-150 秒，超时放宽到 300 秒（原来 120 秒会被卡断）
    with urllib.request.urlopen(req, timeout=300) as resp:
        data = json.loads(resp.read().decode("utf-8"))
    return data["choices"][0]["message"]["content"]


def call_model(text):
    return call_llm(system_prompt(), "文章如下：\n\n" + text)


def _norm_word(w, dv=0.5, da=0.5):
    if not isinstance(w, dict):
        return None
    word = re.sub(r"\s+", "", str(w.get("word", "")))[:8]
    if not word:
        return None
    try:
        weight = max(0.0, min(1.0, float(w.get("weight", 0.5))))
    except Exception:
        weight = 0.5
    try:
        v = max(0.0, min(1.0, float(w.get("v", 50)) / 100.0))
    except Exception:
        v = dv
    try:
        a = max(0.0, min(1.0, float(w.get("a", 50)) / 100.0))
    except Exception:
        a = da
    return {"word": word, "weight": round(weight, 3), "v": round(v * 2 - 1, 3), "a": round(a, 3)}


CACHE_FILE = os.path.join(HERE, "analyze_cache.json")
CACHE_LOCK = threading.Lock()
ANALYZE_CACHE = {}


def _cache_load():
    if os.path.exists(CACHE_FILE):
        try:
            with open(CACHE_FILE, "r", encoding="utf-8") as f:
                d = json.load(f)
            if isinstance(d, dict):
                ANALYZE_CACHE.update(d)
        except Exception:
            pass


def _cache_save():
    try:
        items = sorted(ANALYZE_CACHE.items(), key=lambda kv: kv[1].get("ts", 0), reverse=True)[:60]
        with open(CACHE_FILE, "w", encoding="utf-8") as f:
            json.dump(dict(items), f, ensure_ascii=False)
    except Exception:
        pass


_cache_load()


PALETTES = ("piano", "guitar", "strings", "synth", "folk", "daily")


def _norm_palette(x):
    s = str(x or "").strip().lower()
    alias = {"pianos": "piano", "guitars": "guitar", "string": "strings", "synths": "synth",
             "electronic": "synth", "electric": "synth", "orchestral": "strings", "弦乐": "strings",
             "钢琴": "piano", "吉他": "guitar", "电子": "synth", "律动电子": "synth",
             "民乐": "folk", "古风": "folk", "guzheng": "folk", "traditional": "folk", "chinese": "folk",
             "轻快": "daily", "日常": "daily", "轻快日常": "daily", "轻快流行": "daily",
             "pop": "daily", "ukulele": "daily", "funk": "daily", "groove": "daily", "acoustic": "daily"}
    s = alias.get(s, s)
    return s if s in PALETTES else ""


def analyze(text):
    ck = hashlib.sha1((PROMPT_VER + "\n" + load_model() + "\n" + text).encode("utf-8")).hexdigest()
    with CACHE_LOCK:
        hit = ANALYZE_CACHE.get(ck)
    if hit and hit.get("result"):
        res = hit["result"]
        with LAST_LOCK:
            LAST["text"] = text
            LAST["result"] = res
        return res, True
    last = None
    for _ in range(2):
        try:
            raw = call_llm(system_prompt(), "文章如下：\n\n" + text, max_tokens=6000)
            obj = parse_json(raw)
            segs = obj.get("segments") or []
            out = []
            for s in segs:
                t = str(s.get("text", "")).strip()
                if not t:
                    continue
                v = max(0.0, min(1.0, float(s.get("valence", 50)) / 100.0))
                a = max(0.0, min(1.0, float(s.get("arousal", 50)) / 100.0))
                music = re.sub(r"\s+", " ", str(s.get("music", ""))).strip()[:400]
                primary = _norm_word(s.get("primary"), dv=v, da=a)
                secondary = []
                for w in (s.get("secondary") or [])[:3]:
                    nw = _norm_word(w)
                    if nw:
                        secondary.append(nw)
                out.append({
                    "text": t, "v": round(v * 2 - 1, 3), "a": round(a, 3), "music": music,
                    "primary": primary, "secondary": secondary,
                    "surface": re.sub(r"\s+", " ", str(s.get("surface", ""))).strip()[:60],
                    "subtext": re.sub(r"\s+", " ", str(s.get("subtext", ""))).strip()[:60],
                    "function": re.sub(r"\s+", " ", str(s.get("function", ""))).strip()[:10],
                    "imagery": re.sub(r"\s+", " ", str(s.get("imagery", ""))).strip()[:60],
                    "palette": _norm_palette(s.get("palette")),
                    "genre": re.sub(r"\s+", " ", str(s.get("genre", ""))).strip()[:48],
                    "why": re.sub(r"\s+", " ", str(s.get("why", ""))).strip()[:80],
                })
            if len(out) >= 1:
                prompt = re.sub(r"\s+", " ", str(obj.get("prompt", ""))).strip()[:900]
                arc_raw = obj.get("arc") or {}
                arc = {
                    "type": re.sub(r"\s+", " ", str(arc_raw.get("type", ""))).strip()[:12],
                    "turns": [int(x) for x in (arc_raw.get("turns") or []) if isinstance(x, (int, float))][:6],
                    "climax": int(arc_raw.get("climax", 0) or 0),
                    "ending": re.sub(r"\s+", " ", str(arc_raw.get("ending", ""))).strip()[:60],
                }
                res = {"prompt": prompt, "arc": arc, "segments": out}
                with LAST_LOCK:
                    LAST["text"] = text
                    LAST["result"] = res
                with CACHE_LOCK:
                    ANALYZE_CACHE[ck] = {"ts": time.time(), "result": res}
                    _cache_save()
                return res, False
            last = ValueError("模型没有返回有效的片段")
        except TimeoutError as e:
            # 已经等满超时，不再重试，免得页面干等两轮
            last = e
            break
        except Exception as e:  # noqa
            last = e
    raise last


ASK_SYSTEM = (
    "你是文学情绪解读助手。基于原文和已做的情绪分析（含每段的主导/并存情绪、表层、潜层、叙事功能、意象、整体情绪弧线），"
    "回答用户对某段或整篇的追问。用中文，2-5 句，直白，重点解释多重情感、反讽、克制、情绪弧线这些内在含义。"
    "不要复述原文，不要给医疗或心理诊断，不要编造原文没有的信息。"
)

LAST = {"text": "", "result": None}
LAST_LOCK = threading.Lock()


def load_suno_key():
    k = getattr(_REQ, "suno_key", "")
    if k:
        return k
    if getattr(_REQ, "own_key", False):
        return ""
    return os.environ.get("SUNO_API_KEY", "").strip()


def suno_call(method, path, body=None, extra_headers=None, timeout=60):
    key = load_suno_key()
    if not key:
        raise RuntimeError("缺少 Suno API key：请设置环境变量 SUNO_API_KEY，或在页面右上角「API Key 设置」里填入")
    headers = {"Authorization": "Bearer " + key, "User-Agent": "curl/8.9.1", "Accept": "*/*"}
    if extra_headers:
        headers.update(extra_headers)
    data = None
    if body is not None:
        data = json.dumps(body, ensure_ascii=False).encode("utf-8")
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(SUNO_BASE + path, data=data, headers=headers, method=method)
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


# ============ 情绪数据库与自我成长 ============
# 阶段 A：盲评。只给热评，不给歌名、标签、种子词，避免被标签带偏
GROW_A_SYSTEM = (
    "你是听众情绪标注员。下面每一条样本只有按点赞排序的热门评论，没有任何歌曲信息。\n"
    "请只根据评论文本输出：\n"
    "- comment_valence：0-100 整数，听众实际感受到的情绪明暗（0=极暗沉重，50=中性，100=极亮温暖）。\n"
    "- comment_arousal：0-100 整数，听众实际感受到的情绪强度（0=极静舒缓，50=中等，100=极烈激动）。\n"
    "- mood：3-6 个中文情绪/听感词，必须从评论里真实出现或能直接概括评论的说法（如 治愈、燃、破防、松弛、思念）。\n"
    "- gist：不超过 25 字，概括评论里听众在说什么、感受如何。\n"
    "只输出 JSON，不要解释，不要 Markdown 代码块。格式："
    '{"items":[{"i":0,"comment_valence":0,"comment_arousal":0,'
    '"mood":[{"w":"治愈","v":80,"a":25}],"gist":"..."}]}'
)

# 阶段 B：看完类别再写提示词。此时才给种子词、歌单标签、歌名，并附上阶段 A 的盲评结果
GROW_B_SYSTEM = (
    "你是配乐提示词撰写者。每条样本包含：种子情绪词、网易云歌单标签、歌名与歌手，以及上一轮只看评论得到的听众盲评"
    "（明暗、强度、听众情绪词）。\n"
    "请对每条样本输出：\n"
    "- valence / arousal：0-100 整数，只看类别（种子词+歌单标签+歌名）判断这首歌本身的情绪明暗与强度"
    "（0=极暗/极静，100=极亮/极烈），不要被听众盲评影响。\n"
    "- prompt：英文配乐描述词，18-35 词，写清配器、速度(bpm)、调性/和声、节奏密度、力度、情绪质感，"
    "供音乐生成模型使用；不要人声、歌词、歌手名、歌名。情绪走向以听众盲评的真实感受为准，类别只用来决定曲风与配器。"
    "配器同样要克制：1-3 件具体乐器，避免无脑堆 brass / timpani / soaring strings / epic cinematic 这类宏大套话。\n"
    "- check：不超过 30 字，对照类别侧与听众侧；一致写“一致”，冲突时说明以哪边为准。\n"
    "只输出 JSON，不要解释，不要 Markdown 代码块。格式："
    '{"items":[{"i":0,"valence":0,"arousal":0,"prompt":"...","check":"..."}]}'
)

DB_LOCK = threading.Lock()
GROW_LOCK = threading.Lock()
GROW = {"running": False, "phase": "空闲", "done": 0, "total": 0, "log": [], "result": None}


def load_db():
    if os.path.exists(DB_FILE):
        try:
            with open(DB_FILE, "r", encoding="utf-8") as f:
                db = json.load(f)
            if isinstance(db, dict):
                db.setdefault("lexicon", {})
                db.setdefault("buckets", {})
                db.setdefault("stats", {"rounds": 0, "samples": 0, "kept": 0, "conflicts": 0})
                db.setdefault("samples", [])
                db.setdefault("seen", [])
                return db
        except Exception:
            pass
    return {"lexicon": {}, "buckets": {}, "stats": {"rounds": 0, "samples": 0, "kept": 0, "conflicts": 0},
            "samples": [], "seen": []}


def save_db(db):
    tmp = DB_FILE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(db, f, ensure_ascii=False, indent=1)
    os.replace(tmp, DB_FILE)


BUCKET_NAMES = {"dark_intense": "偏暗·激烈", "dark_calm": "偏暗·平静", "mid_intense": "中性·激烈",
                "mid_calm": "中性·平静", "bright_intense": "偏亮·激烈", "bright_calm": "偏亮·平静"}


def db_hint():
    db = load_db()
    lex = db.get("lexicon") or {}
    buckets = db.get("buckets") or {}
    if not lex and not buckets:
        return ""
    parts = []
    top = sorted(lex.items(), key=lambda kv: kv[1].get("weight", 0), reverse=True)[:28]
    if top:
        words = ["%s(明暗%d/强度%d)" % (w, round(d.get("v", 50)), round(d.get("a", 50))) for w, d in top]
        parts.append("已校准的中文情绪词（明暗 0 暗-100 亮，强度 0 静-100 烈）：" + "、".join(words))
    lines = []
    for k in ("dark_intense", "dark_calm", "mid_intense", "mid_calm", "bright_intense", "bright_calm"):
        b = buckets.get(k) or {}
        toks = b.get("tokens") or {}
        if not b.get("n") or not toks:
            continue
        top_toks = [t for t, _ in sorted(toks.items(), key=lambda kv: kv[1], reverse=True)[:10]]
        lines.append("%s：%s" % (BUCKET_NAMES[k], ", ".join(top_toks)))
    if lines:
        parts.append("各情绪区间高频配乐词（来自音乐侧与评论侧对照一致的样本）：\n" + "\n".join(lines))
    return "\n".join(parts)


def system_prompt():
    hint = db_hint()
    if not hint:
        return SYSTEM
    return (SYSTEM + "\n7. 以下是本工具自我成长学到的情绪—配乐对照数据，打分与写 music 时优先参考，"
            "但以文章实际内容为准；其中若出现 brass / timpani / soaring strings / epic 等宏大套话，仍按上面的配器约束过滤：\n" + hint)


def parse_json_any(text):
    t = re.sub(r"^```(?:json)?\s*|\s*```$", "", text.strip(), flags=re.S)
    i, j = t.find("{"), t.rfind("}")
    a, b = t.find("["), t.rfind("]")
    if a >= 0 and b > a and (i < 0 or a < i):
        return json.loads(t[a:b + 1])
    if i >= 0 and j > i:
        return json.loads(t[i:j + 1])
    raise ValueError("响应里没有 JSON")


def netease_get(path, timeout=20):
    req = urllib.request.Request("https://music.163.com" + path,
                                 headers={"User-Agent": NETEASE_UA, "Referer": "https://music.163.com/"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read().decode("utf-8"))


def search_playlists(seed, limit=5):
    last = {}
    for path in ("/api/cloudsearch/pc?s=%s&type=1000&limit=%d&offset=0",
                 "/api/search/get/web?s=%s&type=1000&limit=%d&offset=0"):
        try:
            j = netease_get(path % (quote(seed), limit))
        except Exception:
            continue
        last = j
        pls = ((j.get("result") or {}).get("playlists") or [])
        if pls:
            return pls
        time.sleep(1.2)
    return ((last.get("result") or {}).get("playlists") or [])


def playlist_detail(pid, n=24):
    j = netease_get("/api/v6/playlist/detail?id=%d&n=%d" % (int(pid), n))
    return j.get("playlist") or {}


def song_comments(sid, limit=30):
    j = netease_get("/api/v1/resource/comments/R_SO_4_%d?limit=%d&offset=0" % (int(sid), limit))
    out, seen = [], set()
    for c in (j.get("topComments") or []) + (j.get("hotComments") or []) + (j.get("comments") or []):
        t = re.sub(r"\s+", " ", str(c.get("content", ""))).strip()
        if len(t) < 4 or t in seen:
            continue
        seen.add(t)
        out.append({"text": t[:90], "likes": int(c.get("likedCount") or 0)})
    out.sort(key=lambda x: -x["likes"])
    return out[:14]


def collect_samples(seeds, per_seed, max_songs, log):
    samples, seen = [], set(load_db().get("seen") or [])
    for seed in seeds:
        if len(samples) >= max_songs:
            break
        try:
            pls = search_playlists(seed, 4)
        except Exception as e:
            log("搜索「%s」失败：%s" % (seed, e))
            continue
        got = 0
        for pl in pls:
            if got >= per_seed or len(samples) >= max_songs:
                break
            tags = [str(t) for t in (pl.get("tags") or [])][:6]
            try:
                detail = playlist_detail(pl.get("id"), 24)
                time.sleep(0.2)
            except Exception as e:
                log("歌单详情失败：%s" % e)
                continue
            for tr in (detail.get("tracks") or []):
                if got >= per_seed or len(samples) >= max_songs:
                    break
                sid = tr.get("id")
                if not sid or sid in seen:
                    continue
                seen.add(sid)
                try:
                    cmts = song_comments(sid)
                    time.sleep(0.2)
                except Exception:
                    continue
                if len(cmts) < 5:
                    continue
                artists = "/".join(a.get("name", "") for a in (tr.get("ar") or [])[:2])
                samples.append({"sid": sid, "seed": seed, "tags": tags, "song": str(tr.get("name", ""))[:40],
                                "artist": artists[:30], "comments": cmts})
                got += 1
                log("采集：%s · %s（%s）→ 热评 %d 条" % (seed, str(tr.get("name", ""))[:16], artists[:12], len(cmts)))
        time.sleep(0.5)
    return samples


def grow_prompt_a(batch, base):
    rows = []
    for k, s in enumerate(batch):
        cm = "；".join("%s（赞%d）" % (c["text"], c["likes"]) for c in s["comments"][:12])
        rows.append("[%d] 热评：%s" % (base + k, cm))
    return "样本如下（方括号里的数字就是 i，每条只有评论）：\n\n" + "\n\n".join(rows)


def grow_prompt_b(batch, base, blind):
    rows = []
    for k, s in enumerate(batch):
        idx = base + k
        a = blind.get(idx, {})
        mood = "、".join(str(m.get("w", "")) for m in (a.get("mood") or [])[:6] if isinstance(m, dict))
        rows.append("[%d] 种子：%s｜歌单标签：%s｜歌名：%s - %s\n听众盲评：明暗 %s / 强度 %s；听众词：%s；概括：%s" % (
            idx, s["seed"], "/".join(s["tags"]) or "无", s["song"], s["artist"] or "未知",
            a.get("comment_valence", "?"), a.get("comment_arousal", "?"), mood or "无", a.get("gist", "")))
    return "样本如下（方括号里的数字就是 i）：\n\n" + "\n\n".join(rows)


def _items_of(raw):
    obj = parse_json_any(raw)
    items = obj.get("items") if isinstance(obj, dict) else obj
    return [x for x in items if isinstance(x, dict)] if isinstance(items, list) else []


def learn_batch(batch, base):
    # 先盲评热评
    blind = {}
    for x in _items_of(call_llm(GROW_A_SYSTEM, grow_prompt_a(batch, base), max_tokens=1800, temperature=0.3)):
        try:
            blind[int(x.get("i"))] = x
        except Exception:
            continue
    if not blind:
        raise ValueError("盲评阶段没有返回可用条目")
    # 再看类别并写提示词
    out = []
    for x in _items_of(call_llm(GROW_B_SYSTEM, grow_prompt_b(batch, base, blind), max_tokens=2400, temperature=0.3)):
        try:
            key = int(x.get("i"))
        except Exception:
            continue
        a = blind.get(key, {})
        y = dict(x)
        y["i"] = key
        y["comment_valence"] = a.get("comment_valence", x.get("valence"))
        y["comment_arousal"] = a.get("comment_arousal", x.get("arousal"))
        y["mood"] = a.get("mood") or []
        out.append(y)
    return out


def clamp100(x, d=50.0):
    try:
        return max(0.0, min(100.0, float(x)))
    except Exception:
        return float(d)


def bucket_key(v, a):
    p = "dark" if v < 38 else ("bright" if v > 62 else "mid")
    return p + ("_intense" if a >= 50 else "_calm")


def merge_items(db, samples, items, base):
    kept = conflicts = 0
    for it in items:
        if not isinstance(it, dict):
            continue
        try:
            i = int(it.get("i", -1))
        except Exception:
            continue
        idx = i - base
        if not (0 <= idx < len(samples)):
            idx = i if 0 <= i < len(samples) else -1
        if idx < 0:
            continue
        s = samples[idx]
        v, a = clamp100(it.get("valence")), clamp100(it.get("arousal"))
        cv, ca = clamp100(it.get("comment_valence"), v), clamp100(it.get("comment_arousal"), a)
        gap = (abs(v - cv) + abs(a - ca) * 0.6) / 1.6
        w = max(0.15, 1.0 - gap / 100.0)
        prompt = re.sub(r"\s+", " ", str(it.get("prompt", ""))).strip()[:400]
        words = []
        if gap <= 42:
            kept += 1
            for m in (it.get("mood") or [])[:6]:
                if not isinstance(m, dict):
                    continue
                word = re.sub(r"\s+", "", str(m.get("w", "")))[:8]
                if len(word) < 2:
                    continue
                words.append(word)
                mv, ma = clamp100(m.get("v"), v), clamp100(m.get("a"), a)
                e = db["lexicon"].setdefault(word, {"v": 0.0, "a": 0.0, "hits": 0, "weight": 0.0})
                e["v"] = (e["v"] * e["hits"] + mv) / (e["hits"] + 1)
                e["a"] = (e["a"] * e["hits"] + ma) / (e["hits"] + 1)
                e["hits"] += 1
                e["weight"] += w
            if prompt and gap <= 32:
                # 情绪区间用两侧融合坐标：提示词以听众感受为主、类别为辅
                bk = bucket_key((v + cv) / 2, (a + ca) / 2)
                b = db["buckets"].setdefault(bk, {"n": 0, "tokens": {}, "prompts": []})
                b["n"] += 1
                toks = b["tokens"]
                for tok in re.findall(r"[a-z][a-z\-]{2,}", prompt.lower()):
                    if tok in GRAMMAR:
                        continue
                    toks[tok] = round(toks.get(tok, 0) + w, 3)
                b["prompts"].append({"p": prompt, "w": round(w, 2)})
                b["prompts"].sort(key=lambda x: -x["w"])
                del b["prompts"][24:]
        else:
            conflicts += 1
        db["samples"].append({"song": s["song"], "seed": s["seed"], "v": round(v), "a": round(a),
                              "cv": round(cv), "ca": round(ca), "gap": round(gap), "w": round(w, 2),
                              "prompt": prompt, "mood": words, "check": str(it.get("check", ""))[:60]})
    del db["samples"][:-400]
    return kept, conflicts


def _grow_thread(seeds, per_seed, max_songs, ctx):
    _REQ.llm_key, _REQ.llm_base, _REQ.llm_model, _REQ.suno_key = ctx
    run_grow(seeds, per_seed, max_songs)


def run_grow(seeds, per_seed, max_songs):
    seeds = list(seeds)
    random.shuffle(seeds)

    def log(msg):
        with GROW_LOCK:
            GROW["log"].append(time.strftime("%H:%M:%S ") + msg)
            del GROW["log"][:-80]

    try:
        with GROW_LOCK:
            GROW["phase"] = "采集网易云歌单与热评"
        log("开始一轮成长：%d 个种子词，每词最多 %d 首，上限 %d 首" % (len(seeds), per_seed, max_songs))
        samples = collect_samples(seeds, per_seed, max_songs, log)
        if not samples:
            raise RuntimeError("没有采集到可用样本（网易云接口无响应或评论不足）")
        with GROW_LOCK:
            GROW["total"] = len(samples)
            GROW["done"] = 0
            GROW["phase"] = "大模型盲评热评 → 再看类别写提示词"
        log("共采集 %d 首，开始让模型识别情绪并写配乐提示词" % len(samples))

        def work(item):
            batch, base = item
            last = None
            for _ in range(2):
                try:
                    return base, learn_batch(batch, base)
                except Exception as e:  # noqa
                    last = e
            return base, last

        batches = [(samples[i:i + 5], i) for i in range(0, len(samples), 5)]
        results = []
        with concurrent.futures.ThreadPoolExecutor(max_workers=3) as ex:
            for base, res in ex.map(work, batches):
                if isinstance(res, Exception):
                    log("一批样本识别失败：%s" % res)
                else:
                    results.append((base, res))
                with GROW_LOCK:
                    GROW["done"] = min(GROW["total"], GROW["done"] + 5)

        db = load_db()
        kept = conflicts = 0
        with DB_LOCK:
            for base, items in results:
                k, c = merge_items(db, samples[base:base + 5], items, base)
                kept += k
                conflicts += c
            st = db["stats"]
            st["rounds"] = int(st.get("rounds", 0)) + 1
            st["samples"] = int(st.get("samples", 0)) + len(samples)
            st["kept"] = int(st.get("kept", 0)) + kept
            st["conflicts"] = int(st.get("conflicts", 0)) + conflicts
            st["last_run"] = time.strftime("%Y-%m-%d %H:%M")
            st["lexicon_size"] = len(db["lexicon"])
            db["seen"] = (db.get("seen") or []) + [s["sid"] for s in samples]
            del db["seen"][:-3000]
            save_db(db)
        msg = "本轮完成：分析 %d 首，音乐与评论一致 %d 首（已入库），分歧 %d 首（只记录不学）；情绪词库现有 %d 个词" % (
            len(samples), kept, conflicts, len(db["lexicon"]))
        log(msg)
        with GROW_LOCK:
            GROW["phase"] = "空闲"
            GROW["result"] = msg
    except Exception as e:
        log("本轮中止：%s" % e)
        with GROW_LOCK:
            GROW["phase"] = "空闲"
            GROW["result"] = "失败：" + str(e)
    finally:
        with GROW_LOCK:
            GROW["running"] = False


def db_public():
    db = load_db()
    lex = db.get("lexicon") or {}
    items = sorted(lex.items(), key=lambda kv: kv[1].get("weight", 0), reverse=True)[:150]
    buckets = {}
    for k, b in (db.get("buckets") or {}).items():
        toks = b.get("tokens") or {}
        buckets[k] = {
            "n": b.get("n", 0),
            "tokens": [t for t, _ in sorted(toks.items(), key=lambda kv: kv[1], reverse=True)[:16]],
            "prompts": [x.get("p", "") for x in (b.get("prompts") or [])[:3]],
        }
    return {
        "stats": db.get("stats") or {},
        "lexicon": [{"w": w, "v": round(d.get("v", 50), 1), "a": round(d.get("a", 50), 1),
                     "hits": d.get("hits", 0), "weight": round(d.get("weight", 0), 2)} for w, d in items],
        "buckets": buckets,
    }


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def _send(self, code, payload, ctype="application/json; charset=utf-8"):
        data = payload if isinstance(payload, bytes) else payload.encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        _set_req(self.headers)
        path = self.path.split("?")[0]
        if path in ("/", "/sonic-text.html"):
            with open(os.path.join(HERE, "sonic-text.html"), "rb") as f:
                self._send(200, f.read(), "text/html; charset=utf-8")
        elif path == "/api/health":
            self._send(200, json.dumps({
                "ok": True, "model": load_model(), "hasKey": bool(load_key()),
                "hasSuno": bool(load_suno_key()), "sunoModel": SUNO_MODEL,
                "base": load_base(),
            }, ensure_ascii=False))
        elif path == "/api/music/balance":
            try:
                j = suno_call("GET", "/user/balance", timeout=30)
                b = (j.get("data") or {}).get("balance") or {}
                self._send(200, json.dumps({
                    "amount": b.get("effective_amount", 0),
                    "text": b.get("formatted_effective_amount", ""),
                }, ensure_ascii=False))
            except Exception as e:
                self._send(502, json.dumps({"error": str(e)}, ensure_ascii=False))
        elif path == "/api/db":
            self._send(200, json.dumps(db_public(), ensure_ascii=False))
        elif path == "/api/grow/status":
            with GROW_LOCK:
                snap = {"running": GROW["running"], "phase": GROW["phase"], "done": GROW["done"],
                        "total": GROW["total"], "log": GROW["log"][-40:], "result": GROW["result"]}
            self._send(200, json.dumps(snap, ensure_ascii=False))
        elif path == "/api/music/progress":
            try:
                qs = parse_qs(urlparse(self.path).query)
                rid = (qs.get("id") or [""])[0].strip()
                if not re.match(r"^[A-Za-z0-9_\-]{6,128}$", rid):
                    self._send(400, json.dumps({"error": "id 不合法"}, ensure_ascii=False))
                    return
                j = suno_call("GET", "/music/requests/" + quote(rid), timeout=60)
                self._send(200, json.dumps({"data": j.get("data", j)}, ensure_ascii=False))
            except Exception as e:
                self._send(502, json.dumps({"error": str(e)}, ensure_ascii=False))
        else:
            self._send(404, '{"error":"not found"}')

    def do_POST(self):
        _set_req(self.headers)
        path = self.path.split("?")[0]
        if path not in ("/api/analyze", "/api/music/create", "/api/music/query", "/api/grow/start", "/api/ask", "/api/test-key"):
            self._send(404, '{"error":"not found"}')
            return
        try:
            n = int(self.headers.get("Content-Length", "0"))
            payload = json.loads(self.rfile.read(n).decode("utf-8") or "{}")
            if path == "/api/test-key":
                t0 = time.time()
                try:
                    reply = call_llm("你是接口连通性检查助手。", "请只回复 OK", max_tokens=8, temperature=0)
                    self._send(200, json.dumps({
                        "ok": True, "model": load_model(), "reply": str(reply).strip()[:40],
                        "ms": int((time.time() - t0) * 1000),
                    }, ensure_ascii=False))
                except Exception as e:
                    self._send(400, json.dumps({"ok": False, "error": str(e)[:300]}, ensure_ascii=False))
                return
            if path == "/api/grow/start":
                seeds = payload.get("seeds")
                if not isinstance(seeds, list) or not seeds:
                    seeds = GROW_SEEDS
                seeds = [re.sub(r"\s+", "", str(x))[:8] for x in seeds if str(x).strip()][:24] or GROW_SEEDS
                try:
                    per_seed = max(1, min(8, int(payload.get("perSeed") or 3)))
                    max_songs = max(5, min(150, int(payload.get("maxSongs") or 24)))
                except Exception:
                    per_seed, max_songs = 3, 48
                with GROW_LOCK:
                    if GROW["running"]:
                        self._send(409, json.dumps({"error": "已有一轮成长在运行，请等它结束"}, ensure_ascii=False))
                        return
                    GROW.update({"running": True, "phase": "准备中", "done": 0, "total": 0, "log": [], "result": None})
                ctx = (getattr(_REQ, "llm_key", ""), getattr(_REQ, "llm_base", ""),
                       getattr(_REQ, "llm_model", ""), getattr(_REQ, "suno_key", ""))
                threading.Thread(target=_grow_thread, args=(seeds, per_seed, max_songs, ctx), daemon=True).start()
                self._send(200, json.dumps({"started": True, "seeds": seeds, "perSeed": per_seed,
                                            "maxSongs": max_songs}, ensure_ascii=False))
                return
            if path == "/api/analyze":
                text = str(payload.get("text", "")).strip()
                if len(text) < 12:
                    self._send(400, json.dumps({"error": "文字太短"}, ensure_ascii=False))
                    return
                if len(text) > 12000:
                    text = text[:12000]
                res, cached = analyze(text)
                self._send(200, json.dumps({"segments": res["segments"], "prompt": res["prompt"],
                                            "arc": res["arc"], "model": load_model(), "cached": cached}, ensure_ascii=False))
            elif path == "/api/ask":
                q = str(payload.get("question", "")).strip()
                if not q:
                    self._send(400, json.dumps({"error": "问题不能为空"}, ensure_ascii=False))
                    return
                with LAST_LOCK:
                    text, result = LAST["text"], LAST["result"]
                if not result:
                    self._send(409, json.dumps({"error": "请先做一次 AI 深度分析，再追问"}, ensure_ascii=False))
                    return
                si = None
                try:
                    sv = payload.get("segment")
                    si = int(sv) if sv not in (None, "") else None
                except Exception:
                    si = None
                arc = result.get("arc") or {}
                focus = ("整体情绪弧线：%s（转折段 %s，高潮段 %s，余韵 %s）\n" %
                         (arc.get("type", "未标注"), arc.get("turns", []), arc.get("climax", 0), arc.get("ending", "")))
                if si is not None and 1 <= si <= len(result["segments"]):
                    s = result["segments"][si - 1]
                    focus += ("用户针对第 %d 段追问，该段分析：\n原文摘录：%s\n主导情绪：%s（明暗%.2f 强度%.2f）\n并存情绪：%s\n"
                              "表层：%s\n潜层：%s\n叙事功能：%s\n意象：%s\n" %
                              (si, s["text"], (s.get("primary") or {}).get("word", ""),
                               (s.get("primary") or {}).get("v", 0), (s.get("primary") or {}).get("a", 0),
                               "、".join("%s(明暗%.2f强度%.2f)" % (w["word"], w["v"], w["a"]) for w in s.get("secondary", [])),
                               s.get("surface", ""), s.get("subtext", ""), s.get("function", ""), s.get("imagery", "")))
                hist_lines = []
                for h in (payload.get("history") or [])[-4:]:
                    if isinstance(h, dict):
                        hq = str(h.get("q", "")).strip()[:300]
                        ha = str(h.get("a", "")).strip()[:1200]
                        if hq and ha:
                            hist_lines.append("问：" + hq + "\n答：" + ha)
                user = "原文：\n%s\n\n%s\n\n%s用户问题：%s" % (
                    text, focus,
                    ("以下是之前几轮追问与回答，请在此基础上延续回答：\n" + "\n\n".join(hist_lines) + "\n\n")
                    if hist_lines else "",
                    q)
                answer = call_llm(ASK_SYSTEM, user, max_tokens=800, temperature=0.4)
                self._send(200, json.dumps({"answer": answer}, ensure_ascii=False))
            elif path == "/api/music/create":
                desc = str(payload.get("description", "")).strip()
                if not desc:
                    self._send(400, json.dumps({"error": "缺少 description"}, ensure_ascii=False))
                    return
                if len(desc) > 3000:
                    self._send(400, json.dumps({"error": "description 超过 3000 字符"}, ensure_ascii=False))
                    return
                body = {
                    "description": desc,
                    "model": SUNO_MODEL,
                    "instrumental": bool(payload.get("instrumental", True)),
                    "accept_mode": "async",
                }
                j = suno_call("POST", "/music/create", body, {"Idempotency-Key": str(uuid.uuid4())}, timeout=60)
                self._send(200, json.dumps({"data": j.get("data", j)}, ensure_ascii=False))
            else:  # /api/music/query
                ids = str(payload.get("song_ids", "")).strip()
                if not ids:
                    self._send(400, json.dumps({"error": "缺少 song_ids"}, ensure_ascii=False))
                    return
                j = suno_call("POST", "/music/query", {"model": SUNO_MODEL, "song_ids": ids}, timeout=60)
                songs = j if isinstance(j, list) else (j.get("data") or [])
                self._send(200, json.dumps({"songs": songs}, ensure_ascii=False))
        except urllib.error.HTTPError as e:
            detail = e.read().decode("utf-8", "ignore")[:300]
            self._send(502, json.dumps({"error": "上游 %s: %s" % (e.code, detail)}, ensure_ascii=False))
        except Exception as e:
            self._send(502, json.dumps({"error": str(e)}, ensure_ascii=False))


def main():
    srv = ThreadingHTTPServer(("127.0.0.1", PORT), Handler)
    url = "http://127.0.0.1:%d/" % PORT
    print("文声已启动：%s  (模型 %s)" % (url, MODEL))
    if "--no-open" not in sys.argv:
        threading.Timer(0.8, lambda: webbrowser.open(url)).start()
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
