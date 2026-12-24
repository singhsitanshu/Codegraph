"""Architecture guardrails: propose, confirm and enforce import boundaries.

Self-contained on purpose. Nothing here may import Neo4j, an LLM client or the web
app, so a check can run in CI with only a git checkout.
"""
