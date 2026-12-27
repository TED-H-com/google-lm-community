# Corpus rights and scope

All 48 documents are original fictional test fixtures written for google-lm in
2026. They describe the invented Tern/燕鷗 notebook. No web pages, customer data,
reference-project text, or third-party prose were copied. The project authors
make this corpus, the question records, and the generator available under CC0-1.0
(https://creativecommons.org/publicdomain/zero/1.0/). They are not operational advice.

Source: `eval/build/generate.py`; each manifest entry names a generated file,
its language, its document kind, and its intended provenance in the simulated
notebook. Synthetic primary records represent original evidence; `mix-16`
represents model-authored content and MUST be ingested as derived. Its
unsupported assertions are intentional. Binary document generation uses the
repository's reportlab and python-docx dev dependencies. The PDF uses the
standard MSung-Light CID font; no font file is copied.

Sixteen documents per language group (`en`, `zh-Hant`, `mixed`) covering
runbooks, design documents, policies with numbered clauses, meeting notes, FAQs,
transcripts with speaker turns, how-to guides with code blocks, multi-version
release notes (`Drift v1.4` and `v2.0`), comparison tables (`mix-03.md` and
`mix-13.csv`), short notes of a few lines (`en-16.md`, `zh-16.md`, `mix-12.md`),
and a forty-page capacity report (`mix-14.pdf`) where page 21 holds the unique
capacity fact. Unanswerable records carry negative sentinel probes; derived-only
records carry claims present only in `mix-16.md`.
