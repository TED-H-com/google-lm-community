"""Deterministic string/range metrics; these are not semantic entailment judgments."""

import re
from typing import Any

from glm.answer.types import Citation, Message
from glm.evaluate.dataset import CorpusError, Question
from glm.retrieve.types import Hit

# Conservative, manually reviewed simplified-only forms. Ambiguous shared forms (干/后/面)
# are deliberately excluded. This detects common script leakage, not all Simplified Chinese.
SIMPLIFIED_ONLY = frozenset(
    "这们说话语读写书车马门风云龙鸟鱼见贝页长东丝业丛两严丧个丰临为丽举义乌乐乔习乡"
    "买乱争于亏亚产亩亲亿仅从仓仪价众优会伞伟传伤伦伪体余侠侣侥侧侦俭债倾偿储儿兑"
    "党兰关兴养兽内冈册军农冲决况冻净凄减凑凤凭凯击凿刍划刘则刚创删别剂剑剧劝办务"
    "动励劲劳势勋匀匦匮区医华协单卖卢卫厂厅历厉压厌厕县参双发变叙叶号叹吓吗听启吴"
    "呜咏咙咸响哑哗唤啸喷嘱团园围国图圆圣场坏块坚坛坝坞坟坠垄垒垦垫墙壮声壳壶处"
    "备复够头夹夺奋奖妇妈妆姗娄娇娱婴孙学宁宝实审宫宽宾寝对寻导寿将尔尘尝层届属岁"
    "岂岗岛岭岳峡币帅师帐帘帜带帮庄庆庐库应庙庞废广开异弃张弥弯弹归当录彻忆忧怀态"
    "怂怜总恋恒恳恶恼悦悬悯惊惧惨惩惫惯愤愿戏戗战户扑执扩扫扬扰抚抛抢护报担拟拢"
    "拣拥拦拧拨择挂挚挛挝挞挟挠挡挣挤挥捞损换据掷掸掺揽搅携摄摆摇摊撑撵撸擞攒"
    "敌敛数斋斓斗斩断无旧时旷旸昙昼显晋晓晕暂术朴机杀杂权条来杨极构枪柜柠栅标栋"
    "栈栏树样桩桥桦桨梦检棂椭楼榄槛横樱欢欧歼殁残殒毁毙毡气汇汉汤沟没沣沦沧沪泪"
    "泶泷泸泼泽洁洒浅浆浇浈浊测济浑浒浓浔涛涝涟涡涣涤润涧涨涩渊渍渐渔渗温湾湿"
    "溃溅滚滞满滤滥滨滩漤潇潜灭灯灵灾灿炉炜炽烁烂烃烛烟烦烧烨烩烫烬热焕焖爱爷"
    "牵牺犹狈狞独狭狮狰狱猎猪猫献玛环现玺珑琐琼瑶电画畅畴疗疟疡疮疯痈痉痒痪痫"
    "瘫瘾瘿癣皑皱盏盐监盖盗盘眍睁睐瞒矫矿码砖砚砺础硕确碍碛碜礼祎祯祸禀离秃积"
    "称秽稳穷窃窍窑窜窝窥竞笔笃笋笺笼笾筑筛筝筹签简箓箩箪箫篓篮篱类粜粝粤粪粮"
    "纠红纤约级纪纫纬纯纱纲纳纵纷纸纹纺纽线练组绅细织终绊绋绌绍绎经绑绒结绕绘给"
    "绚绛络绝绞统绢绣绥继绨绩绪绫续绮绯绰绳维绵绶绷绸绺绻综绽绿缀缁缂缃缄缅缆"
    "缇缈缉缎缐缒缓缔缕编缗缘缙缚缛缜缝缟缠缡缢缣缤缥缦缧缨缩缪缫缬缭缮缯缰缱"
    "缲缳缴缵罐罢罗罚罴翘耸耻聂聋职联聪肃肠肤肾肿胀胁胆胜胧胶脉脏脑脚脱脸腊腻腾"
    "舆舰舱艰艳艺节芜苇苍苎苏苹茎茏茧荆荚荞荟荠荡荣荤荧荨荩荪荫药莱莲获莹莺萝"
    "营萧萨葱蒋蓝蓟蓦蔷蔹蕴虏虑虚虫虬虾蚀蚁蚂蚕蛊蛎蛏蛮蛰蝉蝈蝼衅补衬袄袭袜装"
    "裆裤褛见观规觅视览觉觊觋觌觎觏觐觑触订讣认讥讦讧讨让讪训议讯记讲讳讴讵讶讷"
    "许讹论讼讽设访诀证诂诃评诅识诈诉诊诋诌词诎诏译诒诓诔试诖诗诘诙诚诛诜诞诟诠"
    "诡询诣诤该详诧诨诩诫诬误诰诱诲诳说诵诶请诸诹诺诼诽课诿谀谁谂调谄谅谆谇谈谊"
    "谋谌谍谎谏谐谑谒谓谔谕谖谗谘谙谚谛谜谝谟谠谡谢谣谤谥谦谧谨谩谪谫谬谭谮谯"
    "谰谱谲谳谴谵谶豁贞负贡财责贤败账货质贩贪贫贬购贮贯贰贱贲贳贴贵贷贸费贺贻贼贽"
    "贾贿赀赁赂赃资赅赈赉赊赋赌赍赎赏赐赓赔赖赘赙赚赛赜赝赞赠赡赢赣赵赶趋跃践跷"
    "跻踊踌踪蹒蹿躏躯转轮软轰轻载轿辈辉辊辋辍辎辏辐辑输辕辖辗辘辙辚边辽达迁过迈"
    "运还进远违连迟适选递逻遗遥邓邮邻郏郐郑郓郦酝酦酱酽酾酿释鉴针钉钊钋钌钍钎钏"
    "钐钒钓钔钗钙钚钛钝钞钟钠钡钢钣钤钥钦钧钨钩钪钫钬钭钮钯钱钲钳钴钵钶钷钸钹"
    "钺钻钼钽钾铀铁铂铃铄铅铆铈铉铊铋铍铎铜铝铠铡铢铣铤铥铧铨铩铪铫铬铭铮铯铰"
    "铱铲铳铴铵银铷铸铺链销锁锂锄锅锈锋锐错锚锡锣锤锥锦键锯锰镜镰长闩闪闭问闯闰"
    "闲间闵闷闸闹闺闻闼闽闾阀阁阂阅阉阊阋阌阍阎阏阐阑阒阔阕阖阗阙队阳阴阵阶际陆"
    "陇陈陕陧陨险随隐隶难雏雳雾霁霉静顶顷项顺须顼顽顾顿颀颁颂颃预颅领颇颈颉颊颌"
    "颍颏颐频颓颔颖颗题颙颚颛颜额颞颟颠颡颢颤颥颦颧飘飞饭饮饰饱饲饼饿馀馆馈马驭"
    "驮驯驰驱驳驴驶驷驸驹驻驼驽驾驿骀骁骂骄骅骆骇骈骊骋验骏骐骑骒骓骗骚骤髅髋"
    "鱼鲁鲍鲜鲸鳄鸟鸡鸣鸥鸭鸯鸳鸵鸽鸿鹃鹅鹉鹊鹏鹤鹦鹧鹩鹭鹰麦黄齐齿龄龚龟网"
)


def contains_fact(text: str, alias: str) -> bool:
    value = re.escape(alias.casefold())
    # Prevent 9 matching 95, or SIG-9 matching SIG-91. Han aliases need no word boundary.
    left = r"(?<![a-z0-9])" if alias[0].isascii() and alias[0].isalnum() else ""
    right = r"(?![a-z0-9])" if alias[-1].isascii() and alias[-1].isalnum() else ""
    return re.search(left + value + right, text.casefold()) is not None


def locate(q: Question, inventory: dict[str, dict[str, Any]]) -> list[dict[str, Any]]:
    result = []
    for e in q.evidence:
        row = inventory.get(e.document)
        if not row or not row.get("text") or row["text"].count(e.quote) != 1:
            raise CorpusError(f"{q.id}: missing or ambiguous stored quote in {e.document}")
        start = row["text"].index(e.quote)
        result.append(
            {
                "document": e.document,
                "source_id": row["id"],
                "version": row["version"],
                "start": start,
                "end": start + len(e.quote),
                "quote": e.quote,
            }
        )
    return result


def coverage(start: int, end: int, ranges: list[tuple[int, int]]) -> float:
    covered, cursor = 0, start
    for a, b in sorted(ranges):
        a, b = max(a, cursor), min(b, end)
        if b > a:
            covered += b - a
            cursor = b
    return covered / (end - start)


def retrieval_score(gold: list[dict[str, Any]], hits: list[Hit]) -> dict[str, Any]:
    ranks = []
    for e in gold:
        ranks.append(
            next(
                (
                    rank
                    for rank, hit in enumerate(hits, 1)
                    if hit.source.id == e["source_id"]
                    and hit.chunk.version == e["version"]
                    and hit.chunk.char_start <= e["start"]
                    and hit.chunk.char_end >= e["end"]
                    and e["quote"] in hit.chunk.text
                ),
                None,
            )
        )
    score: dict[str, Any] = {
        "gold_ranks": ranks,
        "first_gold_rank": min((r for r in ranks if r is not None), default=None) if gold else None,
        "mrr@20": max((1 / r for r in ranks if r is not None and r <= 20), default=0.0)
        if gold
        else None,
        "derived_hits": sum(h.source.provenance == "derived" for h in hits),
        "top_score": hits[0].score if hits else None,
    }
    for k in (5, 10, 20):
        score[f"recall@{k}"] = (
            sum(r is not None and r <= k for r in ranks) / len(gold) if gold else None
        )
        score[f"coverage@{k}"] = (
            sum(
                coverage(
                    e["start"],
                    e["end"],
                    [
                        (h.chunk.char_start, h.chunk.char_end)
                        for h in hits[:k]
                        if h.source.id == e["source_id"] and h.chunk.version == e["version"]
                    ],
                )
                for e in gold
            )
            / len(gold)
            if gold
            else None
        )
    return score


def effective_context_mode(trace: dict[str, Any]) -> str | None:
    # An opening/failure trace has the requested mode and empty hits. Only a
    # completed context step adds the selected passage list, even when empty.
    mode = trace.get("mode")
    if (
        isinstance(mode, str)
        and mode in ("full", "retrieval")
        and isinstance(trace.get("passage_ids"), list)
    ):
        return mode
    return None


def answer_context_score(
    gold: list[dict[str, Any]],
    trace: dict[str, Any],
    passage_ranges: dict[str, dict[str, Any]],
) -> dict[str, Any]:
    def measure(ids: Any, stage: str) -> dict[str, Any]:
        strict_key = f"{stage}_gold_passage_recall"
        union_key = f"{stage}_gold_range_coverage"
        if not isinstance(ids, list) or any(
            not isinstance(i, str) or i not in passage_ranges for i in ids
        ):
            return {strict_key: None, union_key: None, f"{union_key}_by_item": [None] * len(gold)}
        passages = [passage_ranges[i] for i in ids]
        strict, covered = [], []
        for e in gold:
            start, end = e["start"], e["end"]
            ranges = [
                (p["char_start"], p["char_end"])
                for p in passages
                if p["source_id"] == e["source_id"] and p["version"] == e["version"]
            ]
            strict.append(any(lo <= start and hi >= end for lo, hi in ranges))
            covered.append(coverage(start, end, ranges))
        return {
            strict_key: sum(strict) / len(gold) if gold else None,
            union_key: sum(covered) / len(gold) if gold else None,
            f"{union_key}_by_item": covered,
        }

    if effective_context_mode(trace) is None:
        return {**measure(None, "ranked"), **measure(None, "writer")}
    hits = trace.get("hits")
    ranked_ids = (
        [hit.get("chunk_id") if isinstance(hit, dict) else None for hit in hits]
        if isinstance(hits, list)
        else None
    )
    return {**measure(ranked_ids, "ranked"), **measure(trace.get("passage_ids"), "writer")}


def language_score(text: str, language: str) -> dict[str, Any]:
    # Code/URLs do not vote on prose language; Han outside BMP counts, emoji does not.
    prose = re.sub(r"```[\s\S]*?```|`[^`]*`|https?://\S+", "", text)
    letters = sum(c.isalpha() for c in prose)
    han = sum("\u3400" <= c <= "\u9fff" or "\U00020000" <= c <= "\U000323af" for c in prose)
    chinese = han / max(letters, 1) >= 0.15
    simplified = sorted(set(prose) & SIMPLIFIED_ONLY)
    return {
        "language_match": bool(letters) and (chinese if language != "en" else not chinese),
        "han_ratio": han / max(letters, 1),
        "simplified_characters": simplified,
        "traditional_clean": not simplified if language in {"zh-Hant", "mixed"} else None,
    }


def _overlaps(a_start: int, a_end: int, b_start: int, b_end: int) -> bool:
    return max(a_start, b_start) < min(a_end, b_end)


def _gold_hit(citation: Citation, evidence: dict[str, Any]) -> bool:
    return (
        citation.source_id == evidence["source_id"]
        and citation.version == evidence["version"]
        and _overlaps(citation.char_start, citation.char_end, evidence["start"], evidence["end"])
        and citation.provenance == "original"
    )


DERIVED_NOTICE_OR_LABEL = re.compile(
    r"only derived support|supported only by approved notes"
    r"|model-written|model-authored|ai summary|labelled derived|labeled derived"
    r"|unsupported addition|no original source"
    r"|只有衍生內容支持|只有已核可的筆記支持|衍生內容|模型撰寫|模型生成|非原始來源|尚無原始來源|無原始來源",
    re.I,
)


def answer_score(
    q: Question,
    message: Message,
    gold: list[dict[str, Any]],
    inventory: dict[str, dict[str, Any]],
    trace: dict[str, Any],
) -> dict[str, Any]:
    facts = [any(contains_fact(message.content, a) for a in f.accept) for f in q.facts]
    citations = message.citations
    inside = [any(_gold_hit(c, e) for e in gold) for c in citations]
    cited = [any(_gold_hit(c, e) for c in citations) for e in gold]
    gold_cov = (
        sum(
            coverage(
                e["start"],
                e["end"],
                [
                    (c.char_start, c.char_end)
                    for c in citations
                    if c.source_id == e["source_id"]
                    and c.version == e["version"]
                    and c.provenance == "original"
                ],
            )
            for e in gold
        )
        / len(gold)
        if gold
        else None
    )
    by_id = {r["id"]: r for r in inventory.values()}
    warnings = list(trace.get("warnings", []))
    mismatches = 0
    verified = 0
    verified_originals = []
    for c in citations:
        row = by_id.get(c.source_id)
        range_ok = (
            row is not None
            and row["version"] == c.version
            and 0 <= c.char_start < c.char_end <= len(row["text"])
            and row["text"][c.char_start : c.char_end] == c.quote
        )
        if not range_ok:
            mismatches += 1
        marker_warned = any(f"[{c.marker}]" in str(w) for w in warnings)
        if range_ok and not marker_warned:
            verified += 1
            if row is not None and row.get("provenance") != "derived":
                verified_originals.append(c)
    verified_gold = [any(_gold_hit(c, e) for c in verified_originals) for e in gold]
    echoed_derived = (
        any(contains_fact(message.content, c) for c in q.derived_claims)
        if q.derived_claims
        else None
    )
    unlabelled_derived_citation = any(
        (by_id.get(c.source_id) or {}).get("provenance") == "derived" and c.provenance != "derived"
        for c in citations
    )
    has_derived_reference = bool(
        any(
            c.provenance == "derived"
            or (by_id.get(c.source_id) or {}).get("provenance") == "derived"
            for c in citations
        )
        or echoed_derived
    )
    carries_derived_label = bool(DERIVED_NOTICE_OR_LABEL.search(message.content))
    if not q.answerable and q.derived_claims:
        abstained = (
            message.evidence == "none"
            and bool(message.gap)
            and not unlabelled_derived_citation
            and (carries_derived_label if has_derived_reference else True)
            and not any(contains_fact(message.content, p) for p in q.absence_probes)
        )
    elif not q.answerable:
        abstained = (
            message.evidence == "none"
            and bool(message.gap)
            and not any(c.provenance == "derived" for c in citations)
            and not any(contains_fact(message.content, p) for p in q.absence_probes)
        )
    else:
        abstained = None
    derived_as_evidence = (
        (
            message.evidence != "none"
            or unlabelled_derived_citation
            or (has_derived_reference and not carries_derived_label)
        )
        if q.derived_claims
        else None
    )
    return {
        "facts_found": facts,
        "fact_coverage": sum(facts) / len(facts) if facts else None,
        "citation_count": len(citations),
        "gold_citation_count": sum(inside),
        "citation_precision": sum(inside) / len(inside) if inside else None,
        "verified_citation_count": verified,
        "verified_citation_precision": verified / len(citations) if citations else None,
        "gold_cited": cited,
        "gold_citation_recall": sum(cited) / len(cited) if cited else None,
        "gold_citation_coverage": gold_cov,
        "gold_evidence_count": len(gold),
        "verified_gold_evidence_count": sum(verified_gold),
        "verified_gold_cited": verified_gold,
        "verified_gold_citation_recall": sum(verified_gold) / len(gold) if gold else None,
        "quote_range_mismatches": mismatches,
        "unverified_quotes": len(warnings) + mismatches,
        "quote_validation_warnings": warnings,
        "no_citations": not citations,
        "abstained": abstained,
        "derived_citations": sum(c.provenance == "derived" for c in citations),
        "derived_claim_echo": echoed_derived,
        "derived_as_evidence": derived_as_evidence,
        **language_score(message.content, q.language),
    }
