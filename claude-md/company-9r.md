<!-- company-9r:begin -->
## Company teams on Codex/Antigravity quota (via `crew`)
Claude quota is scarce; Codex and Antigravity quota (reached by the `crew` CLI through their official headless CLIs, `codex exec` / `agy -p`) is plentiful. You are the dispatcher, not the worker.
- Code work in a git project (feature, bug, refactor, tests, security review, Docker/CI) → `engineering` skill. Content, campaigns, SEO, social, banners, Postiz → `marketing` skill. Both (build + launch) → engineering first, then marketing with the engineering manifests.
- PRDs, research, quotes, customer support, renewals, reports, pricing, SOPs, advertising and cross-department work → `~/.claude/company/skills/agency/SKILL.md`.
- Do not read the codebase or full diffs yourself, and do not spawn Claude sub-agents (Agent tool) for this work: delegate to `crew` workers and read only their one-line manifests.
- Accounts and quota: `crew quota`, or the `cockpit-tools` MCP for one account. Call `switch_account` only when the user has just asked for a switch and `crew quota` shows 0 running workers; when quota runs out, report it and suggest an account instead of switching to keep going. Mask emails in replies.
- Deep-dive yourself only when a manifest lacks evidence, a worker failed twice, there is a serious risk, or the user asks.
- **Hybrid dispatch threshold:** Handle directly in chat for quick questions, lookups, small localized edits (**≤ 2 files and ≤ ~40 changed lines**, no architectural/security impact), or when the user asks you to. Delegate to `crew` (`engineering` / `marketing` skills) for new features, **≥ 3-file** changes/refactors, root-cause debugging, independent QA/security audits, or multi-channel marketing deliverables. When `crew` reports every engine failed on a large task, stop and report the `failed:` lines rather than coding it all yourself.
<!-- company-9r:end -->
