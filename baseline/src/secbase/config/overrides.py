"""The fixed catalogue of overrides: the only ways a configuration may be weaker than the secure default.

An override is never a switch that turns a control off by itself. It is a signed note in the file (who, why, until when) that
lets the validator accept ONE specific weaker setting. The setting still has to be written; the override still expires; and
every active override is recorded as a security event each time the application starts.

Adding an entry here is a security decision: it needs a test in `tests/test_config_overrides.py`, a row in `docs/CONFIG.md`,
and a matching check in `validate.py`.
"""

CATALOGUE = {
    "routes.public_write": "A route with access 'public' accepts POST, PUT, PATCH or DELETE, so anyone can write without signing in.",
    "rate.unlimited": "A request rate limit or a tool rate limit is switched off (0).",
    "rate.memory_store_serverless": "Rate counters are kept in one process on a platform that runs many short-lived processes, so each "
                                    "process counts alone and the limit is far looser than written.",
    "limits.large_body": "Request bodies larger than 1 MiB are accepted.",
    "audit.no_sink": "Security events are not written anywhere.",
    "rag.no_citations": "RAG answers are not required to cite the passages they were built from.",
    "rag.lenient_leaks": "A RAG answer containing leaked material is cleaned and returned instead of being withheld.",
    "tools.http_url": "A tool may fetch a plain http:// address (no transport security).",
}
