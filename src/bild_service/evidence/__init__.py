"""Evidence layer: everything extracted from book images and pages, independent of NOVI features.

collect once (captures, images) -> OCR all images once (cached by content hash) -> similarity + relevance
decisions -> observations (OCR lexicon, imported LLM findings, colleague page data, optional Gemini)
-> feature registry -> DATE + ASIN export. Every step is idempotent and versioned.
"""
