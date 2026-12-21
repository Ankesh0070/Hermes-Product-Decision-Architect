# Deployment checklist

Copy this into the project's release process. Tick an item only when you have **looked at the running deployment** (or its
configuration), not when you remember doing it. Items marked ◆ are things the baseline cannot check for you.

## 1. Application configuration

1. [ ] Authentication is **required** and cannot be switched off by a missing setting: the default is "on", and a test fails if it is not.
2. [ ] API documentation endpoints (`/docs`, `/redoc`, `/openapi.json`) are not served on a public host.
3. [ ] Debug mode is off; no stack traces in responses (the contract's 500 test passes against the production configuration).
4. [ ] CORS allows an explicit list of origins, never `*` with credentials.
5. [ ] The route policy table is complete (`policy_gaps` returns two empty lists) and reviewed by someone other than its author.
6. [ ] Rate limits and the probing allowance are set to real values (not 0); body size limit set.
7. [ ] Behind a proxy, the server is started with proxy-header handling for that proxy only (for uvicorn: `--proxy-headers --forwarded-allow-ips=<proxy address>`), so that `scope["client"]` is the real client. The shield counts authentication failures per client address; without this every failure counts against the proxy's address. The proxy strips forwarding headers the client sent.
8. [ ] Health probe is the only public route, and it returns no version, build or dependency information.

## 2. Secrets

9. [ ] `python -m secbase check . --strict` is green in CI for the release commit.
10. [ ] ◆ Keys live in a secret manager or the host environment; none in the image layers, the repository history, CI logs or the shell history.
11. [ ] ◆ Every credential has an owner and a documented rotation; one rotation has been **done** once, not only planned.
12. [ ] ◆ The model provider key is scoped to this project, has a spend limit and alerts on unusual use.
13. [ ] The system prompt and the rule files hold no secret and no customer data.

## 3. Network and platform

14. [ ] ◆ TLS terminates in front of the application, with a current certificate and HTTP redirected or refused; internal hops are on a private network.
15. [ ] ◆ The application binds to an internal address; only the proxy is reachable from outside.
16. [ ] ◆ Outbound network access from the application is limited to the provider and the hosts the tools need.
17. [ ] ◆ The container runs as a non-root user with a read-only filesystem except the data directory.
18. [ ] ◆ Dependencies are pinned and scanned; no known critical advisory is open. The baseline does not scan them.
19. [ ] ◆ Backups exist, are encrypted, and a restore has been tested.

## 4. Logging, monitoring, response

20. [ ] Security events go to a log pipeline that the operators can read and **cannot be edited by the application's own users**.
21. [ ] Alerts exist for: any `RAG_TENANT_VIOLATION` (critical); bursts of `AUTHZ_DENIED`, `AUTH_FAILED`, `INTERNAL_ERROR`, `OUTPUT_WITHHELD`, `RATE_LIMITED`; any `TOOL_DENIED`.
22. [ ] Logs contain no request bodies, prompts, model output or documents (spot check a day of production logs).
23. [ ] ◆ There is a named person who receives the alerts and a written first-hour response: how to revoke a key, how to disable the model endpoint, how to take a tenant offline.
24. [ ] `SECURITY.md` is published with a working contact address.

## 5. Model and tools (L1)

25. [ ] The only code that calls the provider goes through `check_model_request`; a test fails if it adds `tools` or other arguments.
26. [ ] Model output is never executed, never used to build a path, query or command, and structured output is parsed strictly.
27. [ ] Every registered tool is listed with its permission, its arguments and its blast radius in the threat model; a tool that writes requires human confirmation outside the model.
28. [ ] The fallback message and the refusal message are reviewed (they are what users see when a control fires).
29. [ ] ◆ Provider data-retention and training settings are known and acceptable for the data that will be sent.

## 6. Documents (L2)

30. [ ] Every ingest path calls `ingest`; a grep for direct writes to the store finds none.
31. [ ] The vector store enforces tenancy by its own mechanism (collection, namespace or row-level security) as well as the filter.
32. [ ] A person is assigned to the quarantine queue; the length of the queue is monitored.
33. [ ] PDF (or other format) extraction, if offered, runs in a sandbox with time, memory and output limits.
34. [ ] Deleting a document removes chunks, embeddings and cached answers; tested.
35. [ ] The `RagSecurityContract` passes against the production configuration (a staging copy with test tenants).

## 7. Final gate

36. [ ] The abuse cases in the project's threat model were tried by someone who did not build the system, and the results are written down.
37. [ ] Every "we accept this risk" line in the threat model names an owner and a date to review.
38. [ ] The rollback is known and tested.

If an item cannot be ticked, either fix it or write the exception, the reason, the owner and the review date in the threat model.
Do not ship with an unexplained gap.
