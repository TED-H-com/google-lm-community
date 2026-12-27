from glm.studio.registry import Kind

kind = Kind(
    "timeline",
    "Timeline",
    "時間軸",
    ("events",),
    (
        "Each unit needs date and text. Preserve source date precision; "
        "use unknown if undated. Order chronologically."
    ),
    "timeline",
)
