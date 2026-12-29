---
description: "Prepara scripts SQL (SQL Server y Oracle) con datos de demo para clientes a partir de unos requisitos; ejecutables N veces, la limpieza solo borra lo que el lote insertó. Uso: /rs-demos [Solution.sln] <requisitos o ruta a fichero> [--lote demo-<tema>]"
argument-hint: "[<Solution>.sln] <requisitos | ruta.md> [--lote demo-<tema>]"
---

Invoke the `rs-enterprise-agent` skill in demos mode.

Usage: /rs-demos [<Solution>.sln] <requisitos | ruta a fichero> [--lote demo-<tema>]
Example: /rs-demos RSProcIN.sln "demo de cobros: 3 clientes morosos, uno con plan de pagos" --lote demo-cobros

Dispatch to the `rs-demos` subagent (runs on Opus — designs synthetic demo data and generates SQL Server + Oracle scripts through the `generate_demo_sql` tool; never runs anything against the DB) via the Agent tool. Pass in the prompt: `workspace` (session cwd), `sln_path` if given (resolved per SKILL.md "Resolución de solución"), `plugin_root` (resolved per SKILL.md "Raíz del plugin": normalize the received path, verify it contains hooks\ and runner\), the requirements text or file path verbatim and the optional lote name. The subagent stops at a design gate and waits for explicit approval before generating: relay its output verbatim — do not reformat or summarize it — and pass the user's answer back to it.
