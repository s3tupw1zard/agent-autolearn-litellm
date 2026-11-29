"""Isolated auto-approver for the LiteLLM Skills Hub.

The approver is intentionally a separate service: it imports nothing from the
agent runtime, keeps its own dependencies and state, and talks to LiteLLM only
through the documented Skills Hub routes.  It uses the submitter identity for
read-only review work and the dedicated service admin key only for the
approve/reject/restore mutations.
"""

__version__ = "0.1.0"
