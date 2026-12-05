"""外部题录 × 库内题录的查重匹配（纯函数，无 IO、无网络、无 LLM）。

**为什么需要它**：Agent 从库外（知网、万方、Google Scholar…）一次检索回三十条题录，
必须先知道「哪些库里已经有了」才能决定下载哪些——否则要么重复下载脏库，要么漏掉。

**为什么不能用 search_localkb 干这事**：那是语义检索，同题不同篇会拿高分，
拿它查重必然误判。查重要的是**题名同一性**，不是语义相近。

**为什么不直接用 /papers?query=**：那个匹配是「查询串整体子串命中」，一次只查一条。
外部题录与库内题录在标点、全半角、副标题、书名号上几乎必然有差异，精确子串会大面积漏判。

判定分三档，规则全部可解释（见 match_one 的 reason 字段）：
  exists   —— 库里已有，别再下
  probable —— 疑似同一篇，交给人眼确认
  missing  —— 库里没有，可以下
"""

import re
import unicodedata

# 归一化时整体丢弃的字符类：标点、符号、空白。
# 中文标题里的《》「」——：，全角/半角引号，都在这一网里。
_DROP = re.compile(r"[\s\u3000-\u303f\uff00-\uffef!-/:-@\[-`{-~·—–－「」『』《》〈〉【】]+")

# 法学/社科常用繁简归一映射（提升港台文献与简体题录查重召回率）
_T2S_MAP = {
    # 规范与法学核心字
    "條": "条", "國": "国", "區": "区", "臺": "台", "檯": "台", "灣": "湾",
    "學": "学", "論": "论", "實": "实", "踐": "践", "審": "审", "檢": "检",
    "處": "处", "罰": "罚", "護": "护", "權": "权", "義": "义", "規": "规",
    "範": "范", "證": "证", "據": "据", "訴": "诉", "訟": "讼", "矯": "矫",
    "預": "预", "歲": "岁", "齡": "龄", "釋": "释", "憲": "宪", "議": "议",
    "會": "会", "報": "报", "綜": "综", "歷": "历", "進": "进", "發": "发",
    "關": "关", "係": "系", "繫": "系", "體": "体", "網": "网", "絡": "络",
    "數": "数", "誌": "志", "叢": "丛", "雜": "杂", "匯": "汇", "彙": "汇",
    # 常用学术/制度/程序繁体字
    "與": "与", "為": "为", "爲": "为", "於": "于", "對": "对", "從": "从",
    "經": "经", "過": "过", "還": "还", "這": "这", "個": "个", "們": "们",
    "無": "无", "應": "应", "當": "当", "該": "该", "將": "将", "讓": "让",
    "說": "说", "話": "话", "語": "语", "讀": "读", "寫": "写", "記": "记",
    "錄": "录", "評": "评", "訪": "访", "談": "谈", "調": "调", "設": "设",
    "計": "计", "訂": "订", "認": "认", "識": "识", "試": "试", "誠": "诚",
    "課": "课", "請": "请", "諾": "诺", "講": "讲", "謝": "谢", "變": "变",
    "責": "责", "質": "质", "負": "负", "財": "财", "貨": "货", "貪": "贪",
    "販": "贩", "貫": "贯", "貴": "贵", "貸": "贷", "貿": "贸", "費": "费",
    "資": "资", "賠": "赔", "償": "偿", "賦": "赋", "賭": "赌", "贖": "赎",
    "賞": "赏", "賣": "卖", "買": "买", "賴": "赖", "購": "购", "賽": "赛",
    "贊": "赞", "讚": "赞", "贈": "赠", "贓": "赃", "獄": "狱", "監": "监",
    "羈": "羁", "執": "执", "訊": "讯", "問": "问", "辯": "辩", "師": "师",
    "員": "员", "長": "长", "書": "书", "職": "职", "務": "务", "業": "业",
    "產": "产", "動": "动", "勞": "劳", "勢": "势", "勵": "励", "勸": "劝",
    "辦": "办", "協": "协", "單": "单", "衛": "卫", "壓": "压", "縣": "县",
    "參": "参", "雙": "双", "敘": "叙", "號": "号", "啟": "启", "啓": "启",
    "嚴": "严", "圍": "围", "圖": "图", "團": "团", "場": "场", "堅": "坚",
    "壟": "垄", "斷": "断", "聲": "声", "備": "备", "復": "复", "複": "复",
    "夠": "够", "婦": "妇", "孫": "孙", "寧": "宁", "寬": "宽", "專": "专",
    "尋": "寻", "導": "导", "盡": "尽", "層": "层", "屆": "届", "屬": "属",
    "屢": "屡", "島": "岛", "幣": "币", "帶": "带", "幫": "帮", "幹": "干",
    "幾": "几", "廣": "广", "慶": "庆", "庫": "库", "廢": "废", "廳": "厅",
    "開": "开", "異": "异", "棄": "弃", "張": "张", "強": "强", "歸": "归",
    "徑": "径", "徵": "征", "徹": "彻", "態": "态", "懷": "怀", "懲": "惩",
    "懸": "悬", "慣": "惯", "戰": "战", "戶": "户", "擴": "扩", "揚": "扬",
    "換": "换", "損": "损", "擁": "拥", "擇": "择", "擊": "击", "擔": "担",
    "擬": "拟", "攔": "拦", "擾": "扰", "攜": "携", "時": "时", "東": "东",
    "極": "极", "構": "构", "標": "标", "樞": "枢", "樣": "样", "檔": "档",
    "歐": "欧", "殘": "残", "殺": "杀", "毀": "毁", "畢": "毕", "決": "决",
    "沒": "没", "沖": "冲", "況": "况", "洩": "泄", "溝": "沟", "測": "测",
    "準": "准", "滅": "灭", "漢": "汉", "滿": "满", "濫": "滥", "濟": "济",
    "災": "灾", "熱": "热", "營": "营", "爭": "争", "獨": "独", "獲": "获",
    "獻": "献", "現": "现", "環": "环", "電": "电", "畫": "画", "疇": "畴",
    "療": "疗", "盜": "盗", "眾": "众", "衆": "众", "確": "确", "碼": "码",
    "礙": "碍", "禮": "礼", "離": "离", "種": "种", "稱": "称", "稅": "税",
    "穩": "稳", "窮": "穷", "竊": "窃", "競": "竞", "筆": "笔", "籌": "筹",
    "簽": "签", "簡": "简", "築": "筑", "類": "类", "約": "约", "紀": "纪",
    "級": "级", "純": "纯", "納": "纳", "紙": "纸", "紛": "纷", "細": "细",
    "終": "终", "組": "组", "結": "结", "絕": "绝", "給": "给", "統": "统",
    "維": "维", "綱": "纲", "緊": "紧", "線": "线", "締": "缔", "編": "编",
    "緩": "缓", "練": "练", "緒": "绪", "緣": "缘", "縮": "缩", "縱": "纵",
    "總": "总", "績": "绩", "織": "织", "繳": "缴", "繼": "继", "續": "续",
    "羅": "罗", "習": "习", "聯": "联", "聽": "听", "肅": "肃", "脫": "脱",
    "腦": "脑", "興": "兴", "舉": "举", "舊": "旧", "艱": "艰", "節": "节",
    "藥": "药", "蘇": "苏", "薦": "荐", "虛": "虚", "虧": "亏", "衝": "冲",
    "補": "补", "裝": "装", "製": "制", "襲": "袭", "見": "见", "視": "视",
    "親": "亲", "覺": "觉", "覽": "览", "觀": "观", "觸": "触", "討": "讨",
    "訓": "训", "託": "托", "許": "许", "註": "注", "詞": "词", "詢": "询",
    "詳": "详", "誇": "夸", "誘": "诱", "誣": "诬", "誤": "误", "誹": "诽",
    "誼": "谊", "諮": "咨", "諸": "诸", "謀": "谋", "謂": "谓", "謗": "谤",
    "譯": "译", "譽": "誉", "趨": "趋", "跡": "迹", "蹤": "踪", "轉": "转",
    "輪": "轮", "輕": "轻", "較": "较", "載": "载", "輔": "辅", "輩": "辈",
    "輯": "辑", "輸": "输", "轄": "辖", "辭": "辞", "農": "农", "邊": "边",
    "達": "达", "違": "违", "遙": "遥", "遜": "逊", "遞": "递", "遠": "远",
    "適": "适", "遲": "迟", "遷": "迁", "選": "选", "遺": "遗", "邁": "迈",
    "邏": "逻", "鄰": "邻", "醫": "医", "裡": "里", "裏": "里", "銀": "银",
    "銷": "销", "鎖": "锁", "錯": "错", "錢": "钱", "鍵": "键", "鍾": "钟",
    "鐘": "钟", "鎮": "镇", "鑑": "鉴", "門": "门", "閉": "闭", "間": "间",
    "聞": "闻", "閱": "阅", "闡": "阐", "隊": "队", "階": "阶", "際": "际",
    "陸": "陆", "陳": "陈", "險": "险", "隨": "随", "隱": "隐", "隸": "隶",
    "難": "难", "靜": "静", "響": "响", "頁": "页", "頂": "顶", "項": "项",
    "順": "顺", "須": "须", "頒": "颁", "頓": "顿", "頗": "颇", "領": "领",
    "頭": "头", "頻": "频", "題": "题", "額": "额", "顏": "颜", "願": "愿",
    "顧": "顾", "顯": "显", "風": "风", "飛": "飞", "養": "养", "餘": "余",
    "館": "馆", "馬": "马", "駁": "驳", "駐": "驻", "駕": "驾", "騙": "骗",
    "驅": "驱", "驗": "验", "鬥": "斗", "點": "点", "黨": "党", "齊": "齐",
    "龍": "龙", "並": "并", "併": "并", "採": "采", "術": "术", "傳": "传",
    "傷": "伤", "傾": "倾", "僅": "仅", "僑": "侨", "優": "优", "儲": "储",
    "兒": "儿", "兩": "两", "冊": "册", "軍": "军", "淨": "净", "別": "别",
    "刪": "删", "則": "则", "剛": "刚", "創": "创", "劃": "划", "劇": "剧",
    "劉": "刘", "劑": "剂", "華": "华", "卻": "却", "厲": "厉", "葉": "叶",
    "楊": "杨", "趙": "赵", "鄭": "郑", "鄧": "邓", "黃": "黄", "莊": "庄",
    "蕭": "萧", "盧": "卢", "蔣": "蒋", "韓": "韩", "馮": "冯", "韋": "韦",
    "龔": "龚", "龐": "庞", "鄒": "邹", "偽": "伪", "疊": "叠", "隻": "只",
}
_T2S = str.maketrans(_T2S_MAP)
_DOI_PREFIX = re.compile(r"^(?:https?://(?:dx\.)?doi\.org/|doi\s*[:：]\s*)+", re.I)

# 作者串的分隔符：Zotero 用 "; "，知网用 "；" 或 "," 或 "、"，还有 " and "。
_AUTHOR_SPLIT = re.compile(r"[;；,，、/|]+|\sand\s|\s&\s")

# 作者名里的角色后缀，比对前去掉，否则「张三 著」与「张三」判不等。
_AUTHOR_NOISE = re.compile(r"(等|著|编|主编|编著|译|校|撰|着)+$")

# 判定阈值。都是字符 bigram 的 Dice 系数（0~1），不是编辑距离——
# 中文标题换一两个虚词、加个副标题，Dice 掉得比编辑距离温和，更贴合"同一篇"的直觉。
STRONG_DICE = 0.85   # 加一条旁证（作者/年份/前缀包含）即判 exists
WEAK_DICE = 0.70     # 单凭标题相似度，只敢报 probable

# 候选粗筛：先按共享 bigram 数取前 N 篇再精算，避免全库两两比对。
_CANDIDATE_POOL = 40


def _to_simplified(s):
    return (s or "").translate(_T2S)


def normalize_doi(s):
    """DOI 归一化：去 URL/doi: 前缀、转小写、去全部空白与尾标点。"""
    raw = unicodedata.normalize("NFKC", str(s or "")).strip()
    if not raw:
        return ""
    raw = _DOI_PREFIX.sub("", raw).strip()
    raw = re.sub(r"\s+", "", raw).casefold()
    raw = raw.rstrip(".,;)>]")
    return raw


def normalize_title(s):
    """标题归一化：全角折半角、法学常用繁简归一、大小写折叠、去掉全部标点与空白。

    只留下「实词字符序列」，因为外部库与 Zotero 在标点上的差异是系统性的
    （知网爱用「——」接副标题，Zotero 里常被存成「：」或直接丢掉）。
    """
    s = _to_simplified(unicodedata.normalize("NFKC", str(s or "")))
    return _DROP.sub("", s).casefold()


def _bigrams(norm):
    """归一化标题的字符 bigram 集合。单字标题退化为它自己，避免空集。"""
    if len(norm) < 2:
        return {norm} if norm else set()
    return {norm[i:i + 2] for i in range(len(norm) - 1)}


def dice(a, b):
    """Dice 系数：2|A∩B| / (|A|+|B|)。两个空集算 0，不算 1。"""
    if not a or not b:
        return 0.0
    return 2 * len(a & b) / (len(a) + len(b))


def normalize_authors(s):
    """作者串 → 归一化人名集合。

    中文名整名比对（「张三」）；西文名只留姓（"Smith, John" / "John Smith" → "smith"），
    因为外部库与 Zotero 对名字缩写（John / J.）的处理不一致，姓才是稳定的那部分。
    """
    out = set()
    for raw in _AUTHOR_SPLIT.split(_to_simplified(unicodedata.normalize("NFKC", str(s or "")))):
        name = _AUTHOR_NOISE.sub("", _DROP.sub("", raw).casefold())
        if not name:
            continue
        if re.search(r"[a-z]", name):
            # 西文：_DROP 已经把逗号和空格吃掉了，无法再分姓名，
            # 所以这里退回原串按空白/逗号切一次，取最长的一段当姓。
            parts = [p for p in re.split(r"[\s,]+", raw.casefold().strip()) if p]
            if parts:
                out.add(max(parts, key=len).strip(".").casefold())
        else:
            out.add(name)
    return out


def _year(v):
    """从任意形态的年份字段里抠出四位年；抠不出返回空串。"""
    m = re.search(r"(1[5-9]\d{2}|20\d{2})", str(v or ""))
    return m.group(1) if m else ""


def build_index(papers):
    """把库内题录建成查重索引。

    papers：可迭代的题录 dict，需要 key / title；author(s)、year、doi 有则用。
    随 papers.jsonl 变化重建即可（调用方负责缓存，本模块不碰文件）。
    """
    entries = []
    postings = {}
    exact = {}
    doi_map = {}
    for p in papers:
        title = str(p.get("title") or "")
        norm = normalize_title(title)
        doi = normalize_doi(p.get("doi") or p.get("DOI") or "")
        if not norm and not doi:
            continue          # 无题名且无 DOI 的条目无法参与查重，直接跳过
        idx = len(entries)
        grams = _bigrams(norm)
        entries.append({
            "key": p.get("key", ""),
            "title": title,
            "norm": norm,
            "grams": grams,
            "authors": normalize_authors(p.get("authors") or p.get("author") or ""),
            "year": _year(p.get("year")),
            "journal": str(p.get("journal") or ""),
            "doi": doi,
        })
        if norm:
            exact.setdefault(norm, []).append(idx)
            for g in grams:
                postings.setdefault(g, []).append(idx)
        if doi:
            doi_map.setdefault(doi, []).append(idx)
    return {"entries": entries, "postings": postings, "exact": exact, "doi": doi_map}


def _candidates(index, grams):
    """bigram 倒排粗筛：返回共享 bigram 最多的若干条下标。"""
    hits = {}
    postings = index["postings"]
    for g in grams:
        for idx in postings.get(g, ()):
            hits[idx] = hits.get(idx, 0) + 1
    if not hits:
        return []
    ranked = sorted(hits.items(), key=lambda kv: -kv[1])
    return [idx for idx, _n in ranked[:_CANDIDATE_POOL]]


def match_one(index, title, authors="", year="", doi=""):
    """查一条外部题录。返回 {verdict, reason, matches:[…]}。

    matches 按可信度降序，每条带 key/title/score，方便 Agent 直接引用或让用户核对。
    优先走可选 DOI 精确匹配；未提供或未命中 DOI 时走题名归一化 + bigram 相似度。
    """
    q_authors = normalize_authors(authors)
    q_year = _year(year)
    q_doi = normalize_doi(doi)
    if q_doi:
        doi_hits = (index.get("doi") or {}).get(q_doi) or []
        if doi_hits:
            matches = []
            for idx in doi_hits[:5]:
                e = index["entries"][idx]
                matches.append({
                    "key": e["key"],
                    "title": e["title"],
                    "year": e["year"],
                    "journal": e["journal"],
                    "doi": e["doi"],
                    "score": 1.0,
                    "doi_hit": True,
                    "author_hit": bool(q_authors & e["authors"]),
                    "year_hit": bool(q_year and q_year == e["year"]),
                })
            return {"verdict": "exists", "reason": f"DOI 精确一致（{q_doi}）", "matches": matches}

    norm = normalize_title(title)
    if not norm:
        return {"verdict": "missing", "reason": "标题为空，无法查重", "matches": []}

    q_grams = _bigrams(norm)

    scored = []
    for idx in _candidates(index, q_grams):
        e = index["entries"][idx]
        d = dice(q_grams, e["grams"])
        if d < WEAK_DICE and not (norm in e["norm"] or e["norm"] in norm):
            continue
        author_hit = bool(q_authors & e["authors"])
        year_hit = bool(q_year and q_year == e["year"])
        # 副标题被一方截断是最常见的差异形态（知网带「——副标题」，Zotero 里常没有）。
        # 只有较短的那个够长时才认，否则「论」「研究」这种碎片会到处包含。
        contains = (norm in e["norm"] or e["norm"] in norm) and min(len(norm), len(e["norm"])) >= 6
        scored.append((d, author_hit, year_hit, contains, e))

    if not scored:
        return {"verdict": "missing", "reason": "库内无题名相近的条目", "matches": []}

    scored.sort(key=lambda t: (-t[0], not t[1], not t[2]))
    matches = [{"key": e["key"], "title": e["title"], "year": e["year"],
                "journal": e["journal"], "score": round(d, 3),
                "author_hit": ah, "year_hit": yh}
               for d, ah, yh, _c, e in scored[:5]]

    d, author_hit, year_hit, contains, top = scored[0]
    if top["norm"] == norm:
        return {"verdict": "exists", "reason": "题名归一化后完全一致", "matches": matches}
    if d >= STRONG_DICE and (author_hit or year_hit or contains):
        why = "作者一致" if author_hit else ("年份一致" if year_hit else "一方为另一方的正/副标题")
        return {"verdict": "exists", "reason": f"题名高度相似（{d:.2f}）且{why}", "matches": matches}
    if contains and (author_hit or year_hit):
        why = "作者一致" if author_hit else "年份一致"
        return {"verdict": "exists", "reason": f"一方为另一方的正/副标题且{why}", "matches": matches}
    return {"verdict": "probable",
            "reason": f"题名相似（{d:.2f}）但缺少作者或年份旁证，需人工确认",
            "matches": matches}


def check_batch(papers, items):
    """批量查重。papers=库内题录可迭代对象；items=[{title,authors,year}…]。

    返回与 items 等长的结果列表（顺序一一对应），外加一份计数汇总。
    """
    index = build_index(papers)
    results = []
    counts = {"exists": 0, "probable": 0, "missing": 0}
    for it in items:
        r = match_one(index,
                      it.get("title", ""),
                      it.get("authors") or it.get("author") or "",
                      it.get("year", ""),
                      doi=it.get("doi") or it.get("DOI") or "")
        r["title"] = str(it.get("title") or "")
        results.append(r)
        counts[r["verdict"]] += 1
    return {"results": results, "counts": counts}
