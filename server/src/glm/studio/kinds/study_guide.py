from glm.studio.registry import Kind

kind = Kind(
    "study_guide",
    "Study guide",
    "學習指南",
    ("concepts", "glossary", "review"),
    (
        "Explain key concepts; in glossary define terms; in review "
        "include question and its answer in text."
    ),
    "document",
    section_instructions={
        "concepts": (
            "Write only the key concepts section: explain the core concepts, "
            "principles, and relationships established in the evidence, one flat unit per "
            "concept (do not use children or choices; omit question unless naming the concept)."
        ),
        "glossary": (
            "Write only the glossary section: define important terms, names, "
            "and vocabulary introduced or used in the evidence. "
            "Put the term in question and its grounded definition in text, one flat unit per term."
        ),
        "review": (
            "Write only the review questions section: create substantive review "
            "questions and grounded answers covering distinct sources in the evidence. "
            "Put each question in question and its complete grounded answer in text."
        ),
    },
)
