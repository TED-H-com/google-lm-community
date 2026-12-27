from glm.studio.registry import Kind

kind = Kind(
    "mind_map",
    "Mind map",
    "心智圖",
    ("connections",),
    (
        "Return multiple top-level theme units in units, each with children arrays for subtopics. "
        "Every node, including roots and children, needs text, refs, and quotes."
    ),
    "mind_map",
)
