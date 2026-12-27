"""Run with uv --directory server run python ../deploy/update-doctor-tables.py."""

from pathlib import Path

from glm.ops.doctor import render_check_table

root = Path(__file__).resolve().parents[1]
for filename, language, header in (
    ("INSTALL.md", "en", "| Check ID |"),
    ("INSTALL.zh-TW.md", "zh-Hant", "| 檢查代號 |"),
):
    path = root / "docs" / filename
    before, table = path.read_text().split(header, 1)
    _, *after = table.split("\n\n", 1)
    path.write_text(before + render_check_table(language) + "\n" + "\n\n".join(after))
