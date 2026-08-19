# 06 offline synthetic acceptance

This directory is the only write scope for group 06. The framework consumes
approved, non-payment deliveries from groups 01-04 and fails closed. It never
starts a service, browser, native delivery binary, or production connection.

## Fixed execution

Use the approved absolute runtime. Relative executables and PATH lookup are
rejected by the runner.

```powershell
& 'C:\Users\27945\.cache\codex-runtimes\codex-primary-runtime\dependencies\python\python.exe' -B 'C:\Users\27945\Documents\ChatGPT\架构\implementation\06-acceptance\run_acceptance.py' inventory
& 'C:\Users\27945\.cache\codex-runtimes\codex-primary-runtime\dependencies\python\python.exe' -B 'C:\Users\27945\Documents\ChatGPT\架构\implementation\06-acceptance\run_acceptance.py' self-test
& 'C:\Users\27945\.cache\codex-runtimes\codex-primary-runtime\dependencies\python\python.exe' -B 'C:\Users\27945\Documents\ChatGPT\架构\implementation\06-acceptance\run_acceptance.py' wire-test
& 'C:\Users\27945\.cache\codex-runtimes\codex-primary-runtime\dependencies\python\python.exe' -B 'C:\Users\27945\Documents\ChatGPT\架构\implementation\06-acceptance\run_acceptance.py' owner-accept --group 03
& 'C:\Users\27945\.cache\codex-runtimes\codex-primary-runtime\dependencies\python\python.exe' -B 'C:\Users\27945\Documents\ChatGPT\架构\implementation\06-acceptance\run_acceptance.py' staged-wire-test
& 'C:\Users\27945\.cache\codex-runtimes\codex-primary-runtime\dependencies\python\python.exe' -B 'C:\Users\27945\Documents\ChatGPT\架构\implementation\06-acceptance\run_acceptance.py' http-core-technical
& 'C:\Users\27945\.cache\codex-runtimes\codex-primary-runtime\dependencies\python\python.exe' -B 'C:\Users\27945\Documents\ChatGPT\架构\implementation\06-acceptance\run_acceptance.py' accept
```

`inventory` is metadata-only. `self-test` exercises only 06 code and synthetic
files. `wire-test` is the explicitly authorized 03/04 JSON round-trip contract
test for reserve, release, independent manual retire, and both terminal old-ID
replay decisions. It never equates local Python class identity with the wire
schema and does not unlock global acceptance. `accept` does not run the remaining business
suites until every required delivery, manifest, boundary scan, rollback item,
and external attestation is ready.

`owner-accept` is a non-release technical gate for one structurally `READY`
01, 03, or 04 manifest. It hashes and scans only that owner root, copies declared
artifacts into the 06-local `.work` area, and runs the staged owner and migration
probes under the same offline guards. It never reads or executes 07 assembly.
`staged-wire-test` independently stages both READY owners and validates their
strict JSON encode/decode bridge without requiring 01 or local type identity.

`http-core-technical` is the separately authorized 07 technical gate. It copies
only the fixed recharge-app business-v2 and recharge-control HTTP/Provider
whitelists into 06 `.work`, excludes app entrypoints, current/old YIKA material,
worker paths, and caches, then runs only synthetic SQLite and standard-library
HTTP tests. Its numeric-loopback-only socket mode still blocks DNS, external
addresses, and subprocesses. A PASS does not satisfy `07_RELEASE_ASSEMBLY` and
does not authorize production.

`watch` is a bounded polling mode for a later supervised run. It requires an
explicit cycle limit and is not started automatically:

```powershell
& 'C:\Users\27945\.cache\codex-runtimes\codex-primary-runtime\dependencies\python\python.exe' -B 'C:\Users\27945\Documents\ChatGPT\架构\implementation\06-acceptance\run_acceptance.py' watch --max-cycles 20 --interval-seconds 30
```

Exit codes are `0` for a successful requested operation, `2` for `PENDING`,
and `3` for a blocked or failed gate. Technical acceptance never authorizes a
production release; the architecture window must authorize each object.

## Hard boundaries

- Allowed future release objects are only `recharge-app` and `recharge-control`.
- Group 02 remains handoff-only and is never built or tested by this runner.
- The legacy Chrome1 candidate, old workers, and any new order executor are out
  of scope and cannot be processed, executed, or released by this runner.
- The current external provider remains disabled. Only a replaceable interface,
  category-balance sync contract, error isolation, and synthetic fake are in
  scope; the replacement wire contract is injected in a later phase.
- The `super-store` hash is consumed only from redacted owner evidence. The
  target itself is never opened, hashed, built, started, stopped, or deployed.
- Payment, Android, Nginx payment routes, real data, browser profiles, and
  credentials are excluded.
- Python child suites use the fixed runtime, a minimal scrubbed environment,
  no bytecode, a 06-local temporary directory, and process-local network and
  subprocess guards. Node probes use the fixed Node runtime and preload guard.
- Arbitrary commands from delivery files or manifests are never executed.

See `READONLY_GATE_REPORT.md`, `RELEASE_GATES.md`, `TEST_PLAN.md`, and
`REVALIDATION_STATUS.md` for the frozen scope, scenario matrix, and latest
corrected-delivery discovery status.
