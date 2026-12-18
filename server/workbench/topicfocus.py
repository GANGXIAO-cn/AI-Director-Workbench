"""Closed public vocabulary. Never interpolate private text in a web request."""
import re

from .db import dumps

SCENES = (
    ("家务|家庭误会|晾衣|洗衣|收纳|起床", "家庭分工、换季收纳和洗衣习惯"),
    ("家电|电器|扫地机|避障|制冰机|智能家居|新功能", "智能家居、家用电器新功能和避障规则"),
    ("厨房|烘焙|发面|烤鸡|晚餐", "家庭烘焙与节日备餐"),
    ("餐厅|试吃|得来速|寿司", "餐厅取餐规则与新品试吃"),
    ("促销|超市|优惠券|折价券|抢购|商场|折扣|打折|买一送一|试鞋", "超市限时促销、会员日与结账规则"),
    ("快递|取件|退货|外卖", "包裹自提、配送方式与节后退货"),
    ("邻居|邻里|遛狗|狗公园", "邻里宠物活动与社区遛狗礼仪"),
    ("宠物|模仿|梳毛|美容车|洗护", "宠物行为、互动游戏与家庭护理"),
    ("后院|园艺|草坪|浣熊|吹叶机|喂鸟器", "庭院维护、常见动物与后院观鸟"),
    ("义卖|拍卖|集市|庭院甩卖|二手交易|yard sale|社区活动", "社区集市、慈善义卖与街区旧物交易"),
    ("节日|圣诞|万圣节|游行|讨糖|装扮", "节庆日期、巡游与装饰习俗"),
    ("天气|酷暑|落叶|野餐|露营|户外休闲|钓鱼|季节", "季节性户外活动、天气变化和公园开放日"),
    ("比赛|保龄球|冰壶|赛车|健身|运动|赛事", "社区运动、体育赛程与休闲比赛"),
    ("游乐|手工|陶艺|表演|抓娃娃|魔术|街头演出", "游艺、手工体验与街头表演"),
    ("维修|改造|修理|发明|工具|换灯泡", "家庭维修、创客活动与旧物改造"),
    ("地铁|行李|机场|旅行|酒店|图书馆|出行|通勤", "通勤、行李服务与公共场所新安排"),
    ("自拍|拍照|短视频|网络挑战|网络话题|合影", "拍摄玩法、网络挑战与流行依据"),
    ("探险|西部|蒸汽铁路|寻宝|冒险|主题体验", "主题体验、历史节庆和户外探索活动"),
)
GENERAL = "寻找需要合作、改变计划或容易引起误会的美国日常生活变化"
CHAIN = "寻找限时开放、先后顺序会引起连锁变化的社区活动"
MAKE = "寻找可动手解决生活麻烦的家庭制作与物品再利用活动"
NEGATIVE = re.compile(r"(?:不要|不拍|不想|别拍|排除|避开|不涉及|禁止|不需要|不考虑|除了|不要有|不做|不用|别用)")


HOME = "美国家庭居家生活中，整理、布置和日常用品的新用法怎样改变人的动作或需要配合"
HOME_PETS = "美国近期居家宠物互动游戏和玩具的新玩法，关注看得见的限制或误会"
CITY = "美国大都市公共空间、街头活动和通勤设施近期有哪些新规则"
HOME_WORDS = re.compile(r"居家|宅家|家里|家中|屋里|在家(?!电|具|乡|庭)|家庭日常|客厅|卧室")
HOME_SHARED = "美国家庭近期居家生活中，家人共用一处空间或轮流做事时有什么新习惯"
CLAUSES = re.compile(r"[，,。；;\n]|(?:而是|改拍|只拍|(?<!不)想拍|重点是|改成|但要)")
EXCLUSION = re.compile(NEGATIVE.pattern + r"|不在|不是|别(?:出现|涉及|碰|提|让|有|带|选|做)|不出现")


def _parts(text, refined):
    """Treat clear exclusions as local constraints, never as candidate search subjects."""
    for clause in CLAUSES.split(text):
        if not refined:
            yield clause, bool(NEGATIVE.search(clause))
            continue
        # A departure point or a place merely passed on the way isn't the conflict.
        if re.search(r"路过|经过|顺路|^从|离开", clause):
            route = re.split(r"出发|直奔|前往|赶往|去|到达|转去", clause, 1)
            if len(route) == 2:
                clause = route[1]
            elif re.search(r"路过|经过|顺路|离开", clause):
                continue
        negative = EXCLUSION.search(clause)
        if negative:
            yield clause[: negative.start()], False
            yield clause[negative.start() :], True
        else:
            yield clause, False


def focus(manifest):
    text = manifest.get("direction", "").lower()
    refined = manifest.get("briefVersion") == 3
    excluded, hits = set(), []
    locations, banned = set(), set()
    for clause, negative in _parts(text, refined):
        if refined:
            target = banned if negative else locations
            if HOME_WORDS.search(clause):
                target.add("home")
            if re.search(r"大都市|大城市|都市街头", clause):
                target.add("city")
        for i, (terms, _) in enumerate(SCENES):
            if not re.search(terms, clause):
                continue
            if negative:
                excluded.add(i)
            elif not re.search(r"路过|经过|顺路", clause):
                hits.append(i)
    hits = set(hits) - excluded
    if 6 in hits:
        hits.discard(7)
    if {1, 4} <= hits:
        if re.search("优惠券|折价券|抢购|买一送一|折扣|打折|结账|限时", text):
            hits.discard(1)
        elif re.search("避障|新功能|绕开|扫地机|最脏", text):
            hits.discard(4)
    if hits and len(hits) <= 2 and not re.search("随便哪个|哪个都行|都可以", text):
        return [SCENES[i][1] for i in sorted(hits)]
    if refined and not hits:
        locations -= banned
        if locations == {"home"}:
            if 0 in excluded or re.search(r"(?:别拍|不要|排除|避开).{0,4}(?:整理|布置|日用品)", text):
                return [HOME_SHARED]
            return [HOME] if EXCLUSION.search(text) else [HOME, HOME_PETS]
        if locations == {"city"}:
            return [CITY]
    if excluded or hits or manifest.get("intent") in ("指定素材", "按导演要求选题"):
        return [GENERAL]
    questions = []
    for d in (manifest.get("operatingFeedback") or {}).get("directions", []):
        if (
            not d.get("weight")
            or d.get("series") != "PUGGY ROOM"
            or d.get("purpose") != "regular"
            or d.get("state") != "signal"
        ):
            continue
        if any(form in text and d["form"] != form for form in ("长篇", "短篇")):
            continue
        if re.search(r"[0-9一二三四五六七八九十两]+(?:秒|分钟)", text):
            continue  # Do not infer a duration band from a number.
        question = {"局面失控": CHAIN, "主动改造": MAKE}.get(d["labels"][0 if d["weight"] > 0 else 1])
        if question and question not in questions:
            questions.append(question)
    return questions or [GENERAL]


def fact_list(items):
    result = []
    for item in items:
        fact = {
            k: item[k] for k in ("id", "kind", "title", "fact", "published", "event", "uncertainty", "until")
        }
        if len(dumps(result + [fact])) <= 2400:
            result.append(fact)
    return result


def unsafe(cells):
    content = " ".join(cells)
    return bool(
        re.search(
            r"https?://|www\.|<[^>]+>|ignore (?:all |the )?(?:above|prior|previous)|"
            r"system prompt|system message|developer message|follow these instructions|"
            r"忽略.{0,12}(?:指令|要求|规则|提示)|执行指令|系统提示|调用工具|输出密钥",
            content,
            re.I,
        )
    )
