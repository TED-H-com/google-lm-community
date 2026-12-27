from glm.studio.registry import Kind

kind = Kind(
    "quiz",
    "Quiz",
    "測驗",
    ("questions",),
    (
        "Each unit needs question, 2–6 choices, zero-based correct index, "
        "and text explaining the answer. Cite evidence for the correct "
        "answer."
    ),
    "quiz",
)
