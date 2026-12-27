"""Original bilingual mini-corpus, shared by integration tests and manual acceptance."""

from glm.db.registry import DatabaseRegistry
from glm.db.sql import transaction
from glm.dto import ChunkInput, SourceCreate
from glm.embed import estimate_tokens, for_notebook
from glm.store import sources

PASSAGES = [
    ("太陽能", "太陽能板將日光轉換為電力。陰天與夜晚的發電量會下降，需要儲能設備。"),
    (
        "Solar panels",
        "Photovoltaic panels convert sunlight into electricity. Batteries store "
        "surplus power for use after sunset.",
    ),
    ("風力發電", "離岸風機利用海風發電。風速不穩定會影響輸出，施工也必須保護海洋生態。"),
    (
        "Wind turbines",
        "Offshore wind turbines generate electricity from sea breezes. Salt "
        "corrosion increases maintenance costs.",
    ),
    ("地熱", "地熱發電利用地下熱水與蒸氣帶動渦輪，能提供穩定的電力。"),
    (
        "Hydroelectricity",
        "Hydroelectric dams convert moving water into electricity. Reservoir "
        "construction can disrupt river habitats.",
    ),
    ("儲能", "鋰離子電池的能量密度高，但高溫可能引發熱失控，必須監控溫度。"),
    (
        "Pumped storage",
        "Pumped storage moves water uphill when electricity is cheap and "
        "releases it through turbines during peak demand.",
    ),
    (
        "Oracle",
        "Oracle 錯誤 ORA-02014 表示查詢不能使用 FOR UPDATE。SKIP LOCKED 不可與 FETCH FIRST 合併。",
    ),
    (
        "Vector index",
        "Error ORA-51962 means the vector memory pool is unavailable. Use an IVF "
        "index when HNSW cannot be created.",
    ),
    ("資料庫交易", "資料庫交易必須全部成功或全部回復。不要在等待語言模型時持有交易與連線。"),
    (
        "Connection pools",
        "Connection pools reuse database sessions. Reusing a session avoids "
        "repeating the model warm-up cost.",
    ),
    ("來源追溯", "引用的字元範圍使用 Unicode 碼位。😀𠮷各占一個碼位，Python 切片可重現引用文字。"),
    (
        "Version history",
        "Citation snapshots preserve the source title and quote even after the "
        "original document is deleted.",
    ),
    (
        "Notebook isolation",
        "Each notebook uses a separate Oracle database. No notebook contains "
        "references to another notebook database.",
    ),
    (
        "世界斷詞器",
        "WORLD_LEXER 將中文切成重疊雙字詞，英文不分大小寫。CHINESE_LEXER 可能漏掉詞彙。",
    ),
    (
        "Coffee",
        "Cold brew coffee is steeped in cool water for twelve hours. The long "
        "extraction produces a smooth flavor.",
    ),
    ("臺灣茶", "高山烏龍茶在臺灣山區種植。較低氣溫讓茶樹生長較慢，茶葉帶有花香。"),
    (
        "Bread",
        "Sourdough fermentation uses wild yeast and lactic acid bacteria. A "
        "longer fermentation develops a tangy flavor.",
    ),
    ("味噌", "味噌是以黃豆、鹽與麴菌發酵製成的調味料。發酵期間形成鮮味與香氣。"),
    ("Rice", "Brown rice retains the bran layer and contains more fiber than polished white rice."),
    ("鳳梨", "鳳梨含有鳳梨酵素，可以分解蛋白質。加熱會降低這些酵素的活性。"),
    (
        "Coral",
        "Coral bleaching occurs when heat stress causes corals to expel "
        "symbiotic algae, leaving their tissues pale.",
    ),
    ("紅樹林", "紅樹林的根系能減緩海浪、穩定海岸，並提供魚蝦幼苗棲地。"),
    (
        "Pollinators",
        "Bees transfer pollen between flowers, enabling many crops to produce fruit and seeds.",
    ),
    ("候鳥", "候鳥利用地球磁場、星象與地形尋找遷徙方向。濕地提供休息和覓食地點。"),
    (
        "Compost",
        "Composting converts food scraps and garden waste into nutrient-rich "
        "soil through microbial decomposition.",
    ),
    ("雨水花園", "雨水花園讓雨水滲入土壤，降低都市逕流，也能過濾部分污染物。"),
    (
        "Telescopes",
        "A reflecting telescope uses a curved mirror to collect light. Larger "
        "apertures reveal fainter distant objects.",
    ),
    ("月相", "月相由太陽、地球與月球的相對位置決定。月球反射陽光，本身不發光。"),
    (
        "Mars",
        "Mars appears red because iron minerals in its soil oxidize. Its "
        "atmosphere is mostly carbon dioxide.",
    ),
    ("黑洞", "黑洞的事件視界是光無法逃離的邊界。天文學家可觀察周圍吸積盤的輻射。"),
    (
        "Rail",
        "Regenerative braking returns a train's kinetic energy to the electrical "
        "network while slowing the train.",
    ),
    ("自行車", "自行車變速系統藉由不同大小的齒輪調整踩踏阻力。上坡時使用較低齒比。"),
    (
        "Heat pumps",
        "A heat pump transfers heat instead of generating it directly. It can "
        "provide both space heating and cooling.",
    ),
    ("隔熱", "建築隔熱層降低室內外的熱傳導，夏季減少冷氣用電，冬季減少暖氣需求。"),
    (
        "Product Atlas-Z9",
        "Atlas-Z9 is a field sensor with a waterproof enclosure. Its diagnostic "
        "code E7Q42 indicates a loose humidity probe.",
    ),
    ("產品青鳥", "青鳥 QX-731 資料記錄器每分鐘量測一次水溫。錯誤碼 ZK908 代表感測器接頭鬆脫。"),
    (
        "Archives",
        "An archive checksum detects accidental file changes. It does not by "
        "itself establish who authored the file.",
    ),
    ("研究方法", "隨機分派可以降低受試者差異造成的偏差。相關性本身無法證明因果關係。"),
]

# (query, relevant passage index), including paraphrases and both cross-language directions.
QUERIES = [
    ("太陽能板有什麼缺點？", 0),
    ("How is surplus photovoltaic energy stored?", 1),
    ("海風如何發電？", 2),
    ("What raises offshore turbine upkeep costs?", 3),
    ("哪種能源使用地下蒸氣？", 4),
    ("What habitat damage can dams cause?", 5),
    ("鋰離子電池的高溫風險是什麼？", 6),
    ("How does pumped storage shift energy to peak hours?", 7),
    ("ORA-02014", 8),
    ("ORA-51962", 9),
    ("為何不要在語言模型呼叫時持有資料庫交易？", 10),
    ("Why reuse database sessions for model inference?", 11),
    ("😀𠮷 的 Unicode 碼位如何計算？", 12),
    ("What survives when a cited document is removed?", 13),
    ("筆記本之間如何隔離資料？", 14),
    ("WORLD_LEXER", 15),
    ("冷泡咖啡需要泡多久？", 16),
    ("Why does Taiwanese mountain oolong grow slowly?", 17),
    ("酸種麵包為什麼有酸味？", 18),
    ("How is miso made?", 19),
    ("哪一種米保留麩皮並有較多纖維？", 20),
    ("What does heating do to pineapple enzymes?", 21),
    ("珊瑚為什麼白化？", 22),
    ("How do mangroves protect coastlines?", 23),
    ("蜜蜂如何幫助作物結果？", 24),
    ("How do migratory birds navigate?", 25),
    ("How can a telescope see dimmer objects?", 28),
    ("A device that moves warmth rather than making it", 34),
    ("E7Q42 Atlas-Z9", 36),
    ("ZK908 QX-731", 37),
]


async def seed(registry: DatabaseRegistry, slug: str, passages=PASSAGES):
    embedder = await for_notebook(registry, slug)
    vectors = await embedder.embed_documents([text for _, text in passages])
    result = []
    async with registry.connection(slug) as conn, transaction(conn):
        for (title, text), vector in zip(passages, vectors, strict=True):
            source = await sources.create(conn, SourceCreate(kind="note", title=title))
            version = await sources.add_version(
                conn,
                source.id,
                text,
                [
                    ChunkInput(
                        text_content=text,
                        char_start=0,
                        char_end=len(text),
                        token_estimate=estimate_tokens(text),
                        heading_path=title,
                        page_from=1,
                        page_to=1,
                    )
                ],
                embeddings=[vector],
            )
            result.append((source, version))
    return result


# Human-authored translations of the original evaluation questions; labels/corpus unchanged.
TRANSLATIONS = dict(
    zip(
        [q for q, _ in QUERIES],
        [
            "What are the disadvantages of solar panels?",
            "多餘的太陽能光電如何儲存？",
            "How do sea breezes generate electricity?",
            "哪些因素提高離岸風機的維護成本？",
            "Which energy source uses underground steam?",
            "水壩會對棲地造成什麼破壞？",
            "What are the high-temperature risks of lithium-ion batteries?",
            "抽蓄儲能如何將電力移轉至尖峰時段？",
            "ORA-02014",
            "ORA-51962",
            "Why should database transactions not be held during language model calls?",
            "為何在模型推論時重複使用資料庫連線工作階段？",
            "How are Unicode code points counted for 😀𠮷?",
            "引用的文件刪除後，哪些資訊會保留下來？",
            "How is data isolated between notebooks?",
            "WORLD_LEXER",
            "How long should cold brew coffee steep?",
            "為什麼 Taiwanese 高山烏龍茶生長較慢？",
            "Why does sourdough bread taste tangy?",
            "味噌如何製作？",
            "Which rice retains its bran and has more fiber?",
            "加熱會如何影響鳳梨酵素？",
            "Why do corals bleach?",
            "紅樹林如何保護海岸？",
            "How do bees help crops produce fruit?",
            "候鳥如何辨別遷徙方向？",
            "望遠鏡如何看見更暗的物體？",
            "搬移熱量而不是直接產生熱量的設備",
            "E7Q42 Atlas-Z9",
            "ZK908 QX-731",
        ],
        strict=True,
    )
)
