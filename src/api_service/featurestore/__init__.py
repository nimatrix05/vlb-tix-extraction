"""Shared fact store for the Bild (image) and Text (page text) workflows: one PostgreSQL database behind a REST API.
Phase 1 stores books, snapshots (book x producer x DATE), append-only observations and coverage."""
__version__ = "0.1.0"
CONTRACT_VERSIONS = ("obs-contract-v2", "obs-contract-v1")
