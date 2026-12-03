"""Candidate releases for assistant-proposed self-updates."""

from zero_agent.release.apply import release_candidate, rollback_candidate
from zero_agent.release.guard import (
    unverified_core_change,
    unverified_plugin_error,
    unverified_sop_error,
)
from zero_agent.release.provenance import assistant_write_violation, record_assistant_write
from zero_agent.release.store import (
    CandidateError,
    CandidateRecord,
    CandidateStore,
    discard_candidate,
    propose_candidate,
)
from zero_agent.release.verify import verify_candidate

__all__ = [
    "CandidateError",
    "CandidateRecord",
    "CandidateStore",
    "assistant_write_violation",
    "discard_candidate",
    "propose_candidate",
    "record_assistant_write",
    "release_candidate",
    "rollback_candidate",
    "unverified_core_change",
    "unverified_plugin_error",
    "unverified_sop_error",
    "verify_candidate",
]
