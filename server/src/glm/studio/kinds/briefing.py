from glm.studio.registry import Kind

kind = Kind(
    "briefing",
    "Briefing",
    "簡報文件",
    ("summary", "findings", "limitations"),
    "Write concise factual statements, one statement per unit.",
    "document",
    section_instructions={
        "summary": (
            "Write only the executive summary section: concise factual statements "
            "covering the overall scope, purpose, and main conclusions of the sources, "
            "one flat statement per unit."
        ),
        "findings": (
            "Write only the key findings section: concrete facts, evidence, "
            "figures, dates, and conclusions established across the sources, "
            "one flat statement per unit."
        ),
        "limitations": (
            "Write only the limitations and open questions section: explicit limits, "
            "uncertainties, assumptions, and constraints stated in the sources, "
            "one flat statement per unit."
        ),
    },
)
