---
name: float-knowledge-capture
description: >-
  Distill session learnings, verified hardware/datasheet facts, and workflow
  gotchas into docs/ground-truth-facts.md or docs/lessons.md, and promote
  repeatable audit checks into .agents/hooks/audit_hygiene.py. Use at the end
  of complex tasks or when updating project memory.
---

# Float Subsystem Knowledge Capture & Memory Gardening

## 1. Where New Knowledge Goes

1. **Verified hardware, datasheet, bench measurement, or competition rule fact (or new unverified assumption)** -> Record in `docs/ground-truth-facts.md` (Section 1 for verified facts, Section 2 for unverified assumptions). Promote items from Section 2 to Section 1 as soon as confirmed.
2. **KiCad CLI quirk, audit tooling issue, or workflow dead end** -> Add a concise row (`L-###`) to `docs/lessons.md`.
3. **Repeatable audit/doc hygiene rule that a script can catch** -> Add a deterministic regex/check to `.agents/hooks/audit_hygiene.py`.
4. **Multi-step procedure we will repeat** -> Update or create a skill in `.agents/skills/<name>/SKILL.md`.
5. **Universal, non-negotiable workspace invariant** -> Add a 1-line directive to `GEMINI.md` only if strictly necessary.

## 2. Consolidation & Pruning

- Keep `docs/lessons.md` under 200 lines by merging duplicates and marking superseded rows in the `Supersedes` column.
- Keep `docs/ground-truth-facts.md` Section 1.4 (`Verified PCB & Schematic State`) synchronized with the latest `HEAD` SHAs of `X19-Float-Board/` and `X-19-Float-Battery-Charging-Board/` after pulling or auditing.
