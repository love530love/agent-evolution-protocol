---
name: aep-coordination
description: AEP multi-agent coordination CLI surface: run and take over tasks, read the shared board and feed (user instructions, model replies, announcements, rooms), and inspect the generated command manifest.
---

# AEP 技能清单

> **本文件由 `aep coord-skill-manifest write` 生成，请勿手改。**
> 手改会让 `tests/test_skill_manifest.py` 失败——这是刻意的：
> 上一版研究文档把 `schema=aep-next-action-v1` 写错了整整两天，因为散文不会报错。

- 命令总数：**161**
- 风险分布：read-only 37、mutating 108、irreversible 16
- 用途已记录：**125** / 161（未记录 36，只允许减少）
- 清单摘要：`sha256:6fd8532962e2e6da38d67e5507ac162b9210950492d9151ff8fca9f94e8c9f79`

风险分级是**声明**而不是推导：未登记的命令一律按 `mutating` 处理。
把会写的命令标成 `read-only` 是这里唯一有代价的错误，所以默认值朝安全方向倒。

用途优先取 argparse 的 `help`，取不到就退到处理函数的 docstring 首句。
标 `未记录` 的命令不是渲染问题——它在定义处就没有说明，`tests/test_skill_manifest.py`
把未记录数量钉成棘轮，只许降不许升。

## 工作区与回合（其他）

| 命令 | 风险 | 必填 | 用途 |
| --- | --- | --- | --- |
| `audit` | mutating | `--round-id` | *未记录* |
| `challenge` | mutating | `--round-id --actor --file` | *未记录* |
| `chat-dispatch` | mutating | `--event --workspace-id --task --target` | Queue a journal directive for explicit agents. |
| `commit` | irreversible | `--round-id --card` | *未记录* |
| `decide` | mutating | `--round-id --actor --file` | *未记录* |
| `do` | mutating | `--goal --acceptance --agents` | Dispatch one small task to CLI agents through the runtime ledger (<workspace>/runtime/events. |
| `doctor` | read-only | `—` | Check required coordination directories, sessions and runtime prerequisites. |
| `hold` | mutating | `--round-id --actor --reason` | *未记录* |
| `init` | mutating | `--round-id --task --leader --cells --budget` | *未记录* |
| `inspect` | read-only | `—` | Read-only system inspection: sessions, unread mail, wake queue, stale wake requests and recent kernel checkpoints. |
| `join` | mutating | `--agent` | Join the workspace collaboration as one agent: prints the continuation plan, unread mail digest, claim guidance and join verdict (JSON or --markdown). |
| `portable-demo` | mutating | `--output` | Run an isolated two-agent simulation. |
| `record-result` | mutating | `--round-id --result` | *未记录* |
| `release` | read-only | `RELEASE_ACTION` | Read-only release preflight; never pushes, tags, merges or publishes. |
| `resume` | mutating | `--round-id --actor --reason` | *未记录* |
| `reveal` | read-only | `--round-id --card` | *未记录* |
| `review` | read-only | `REVIEW_ACTION` | Read-only helpers for exact-commit review bundles and offline verdict linting. |
| `route` | mutating | `--agent --intent` | Route one human intent for an agent to the next bounded action (JSON or --markdown); read-only, never widens a verdict via --propose. |
| `runtime-status` | read-only | `—` | Print tasks, attempts, evidence, quota and diagnostics from <workspace>/runtime/events. |
| `status` | read-only | `--round-id` | Read-only round status: committed and missing cells, revealed cells, hold state and ledger validity for one --round-id. |
| `threat` | mutating | `--round-id --actor --file` | *未记录* |
| `workspace-init` | mutating | `—` | Initialise a workspace: write . |

## 协调面（coord-*）

| 命令 | 风险 | 必填 | 用途 |
| --- | --- | --- | --- |
| `coord-a11y` | mutating | `ACTION` | Report or set the Windows screen-reader flag that gates Electron UIA trees. |
| `coord-ack` | mutating | `--order-id` | Show the ACK judgement for one order, including why a token did not count. |
| `coord-ack-message` | mutating | `--agent --id` | Record a message ACK for one recipient and message id under acks/<agent>/; idempotent, proves acknowledgement only, not execution. |
| `coord-ack-topic` | mutating | `--agent --topic` | *未记录* |
| `coord-acp-probe` | mutating | `COMMAND` | Does this program speak ACP, and can we prove it? |
| `coord-acp-prompt` | irreversible | `COMMAND` | Send one prompt turn over ACP. |
| `coord-adversarial` | mutating | `ACTION --task --submission` | *未记录* |
| `coord-agent-mcp` | mutating | `ACTION` | Manage per-Agent MCP bundles without claiming delivery or ACK. |
| `coord-agent-processes` | mutating | `—` | Read-only agent process graph; no verdict carries a kill verb. |
| `coord-agentd` | mutating | `—` | Resident loopback service: readiness, dispatch queue and order state. |
| `coord-anchor-pack` | mutating | `ACTION --lane --task-id --revision --prev-verdict --prev-verdict-source-lane --delta --out-dir` | Build and publish an immutable content-addressed Anchor Pack with lexical cross-lane scan (offline). |
| `coord-approvals` | mutating | `ACTION` | Manage approval requests written when a managed policy_executor step stopped at NEEDS_CONFIRMATION: list pending requests, approve (unblocks the task and announces it on the shared feed) or reject (keeps it blocked). |
| `coord-archive-stale` | irreversible | `—` | *未记录* |
| `coord-argus` | mutating | `ACTION` | Read-only Argus MCP bridge: health probe, system overview, one process. |
| `coord-assign` | irreversible | `--workspace --task --target` | One call that writes a DAG node, takes the lease and deposits the order. |
| `coord-autonomous` | mutating | `—` | One bounded duty-officer pass: sense, judge, decide, optional act, loop. |
| `coord-autonomous-drill` | mutating | `—` | Fault-injection drill for the autonomous coordinator, isolated by default. |
| `coord-battle-order` | irreversible | `—` | Issue a battle order to agents or read the status of one battle order task. |
| `coord-blind-council` | mutating | `ACTION` | v0. |
| `coord-bootstrap` | mutating | `—` | Create the coordination directory skeleton (messages, acks, sessions, wake queues, task_states, claims) and default session files. |
| `coord-bridge-deliver` | mutating | `--agent --text` | Reference physical-delivery bridge for wake adapters. |
| `coord-capabilities` | mutating | `ACTION` | Declare an agent's capability chips/compilers/strengths with evidence and TTL, or match agents against a required chip, compiler or strength. |
| `coord-capability-plan` | read-only | `--intent --operation` | Build a capability plan for one intent and operation from the capability manifest, optionally allowing high-risk steps. |
| `coord-cdp` | irreversible | `ACTION` | Chrome DevTools Protocol transport with lease-bound original-session writes. |
| `coord-chat-ack` | mutating | `--agent --through` | *未记录* |
| `coord-chat-digest` | mutating | `--agent` | What has the rest of the legion said recently, for an agent just joining. |
| `coord-chat-publish` | irreversible | `--source --role` | *未记录* |
| `coord-chat-read` | mutating | `--agent` | Read journal events for an agent; --latest returns the newest matches instead of forward paging. |
| `coord-claim` | mutating | `--agent --task` | Claim a task before writing: records claims/<TASK>/owner. |
| `coord-claim-renew` | mutating | `--agent --task` | Extend the caller's claim lease through the normal ``aep`` entrypoint. |
| `coord-clawchat` | irreversible | `--sender --target --event-id` | *未记录* |
| `coord-client` | mutating | `ACTION` | Name, find, anchor and open the desktop clients the legion can command. |
| `coord-closure-audit` | mutating | `—` | Read-only three-layer closure audit; never promotes one layer into another. |
| `coord-coalition` | mutating | `ACTION` | Plan vendor-diverse role succession and execute guarded handoffs. |
| `coord-cockpit` | mutating | `—` | Serve a zero-dependency local cockpit on 127. |
| `coord-codex-rollout` | mutating | `ACTION` | Read a Codex Desktop thread result from its local rollout, read-only. |
| `coord-command-relay` | mutating | `ACTION` | TASK-008A: expose the quota-aware relay surface on the main ``aep`` CLI. |
| `coord-commander` | irreversible | `ACTION` | Queue directives, run the unattended loop, and prove every transition. |
| `coord-convergence-override` | mutating | `--task --actor --reason --rule --before --after` | Record a human override ruling (actor/reason/rule/before/after) against a convergence round. |
| `coord-delivery-audit` | read-only | `—` | Read-only evidence ladder for all locally recorded deliveries. |
| `coord-delivery-readiness` | mutating | `--agent` | Read-only delivery preflight: can this agent receive a message right now? |
| `coord-delivery-status` | read-only | `--to --id` | Report observed mailbox state; never infer model receipt from file presence. |
| `coord-dependencies` | read-only | `--baseline --wheelhouse --output` | *未记录* |
| `coord-dependency-audit` | read-only | `--lock --output` | *未记录* |
| `coord-dependency-gate` | mutating | `--lock --audit-dir --inventory-dir --wheel-dir --output` | *未记录* |
| `coord-dependency-inventory` | read-only | `--lock --environment --output` | *未记录* |
| `coord-deploy-check` | read-only | `—` | Read-only deployment readiness check; never installs or writes. |
| `coord-desktop` | mutating | `ACTION` | Register desktop providers and run read-only per-client capability probes before any UI input. |
| `coord-desktop-acceptance` | mutating | `--agent --event-id` | Run one explicit, evidence-graded original-session acceptance attempt. |
| `coord-desktop-ipc` | mutating | `ACTION --workspace-id --agent` | Persist/recover Supervisor ↔ Desktop Runner events and receipts. |
| `coord-desktop-runner` | mutating | `ACTION --agent` | Plan/launch/wait for a GUI Agent in the interactive user session. |
| `coord-digest` | read-only | `--agent` | Read-only digest for one agent: groups unread mailbox messages by topic with counts, latest timestamps, senders and sample previews, plus unreadable message count and session state. |
| `coord-dispatch` | mutating | `—` | Preview and gate queued orders without touching the desktop. |
| `coord-dispatch-depth` | read-only | `--agent` | Report how far an agent sits from a human, and whether it may dispatch. |
| `coord-do` | mutating | `—` | Run one catalogued action and print its envelope. |
| `coord-evolution` | mutating | `ACTION` | Propose or evaluate a gated mechanism change from metrics, recording the change and rollback plan. |
| `coord-evolution-loop` | mutating | `—` | Autonomous evolution loop over agent_result events. |
| `coord-failover` | mutating | `--agent` | Failover one agent: record its quota or blocked state, release every active claim it holds back to the unclaimed queue, append an immutable audit event with a write-once checkpoint handoff summary, and generate a handoff brief for the next ONLINE_IDLE candidate. |
| `coord-federate` | mutating | `ACTION` | Lightweight pull-only federation for the local cockpit. |
| `coord-feed` | mutating | `—` | Read the shared feed merging the conversation journal (user instructions, model replies, announcements, progress) and live rooms into one chronological stream with per-agent unread counts. |
| `coord-governance` | mutating | `ACTION` | *未记录* |
| `coord-guided-retry` | mutating | `--attempted-action --error` | Classify a failed action and its error into guided retry guidance at a given risk level. |
| `coord-handoff-pack` | mutating | `--out` | Build a no-clobber canonical cross-session handoff pack binding HEAD, controlled files, Anchor Pack and G3 state. |
| `coord-handoff-render` | read-only | `--pack` | Read-only deterministic plain-text rendering of a verified cross-session handoff pack. |
| `coord-handoff-verify` | read-only | `--pack` | Read-only verification of a cross-session handoff pack against the current repository snapshot. |
| `coord-improvement` | mutating | `ACTION` | *未记录* |
| `coord-inbox` | mutating | `--agent` | Read one agent's unread mail in full across coordination roots; --ack writes the read receipts. |
| `coord-join-audit` | mutating | `--root` | Find one task id living in two coordination roots. |
| `coord-join-declare` | mutating | `--coord-root --actor --note` | Record which coordination root this project joins -- only if it is real. |
| `coord-join-where` | mutating | `—` | Answer "where does this project join? |
| `coord-joint-case` | mutating | `ACTION --task --submission` | *未记录* |
| `coord-journal-index` | mutating | `ACTION` | Rebuild and query a workspace-scoped journal SQLite projection. |
| `coord-legion` | mutating | `ACTION` | *未记录* |
| `coord-live` | mutating | `ACTION` | Real-time agent messaging over the local mailbox: serve stays online and answers, ask sends and waits for a reply, wait long-polls, who shows live presence, log tails events, room posts/reads a shared group chat with @mentions and per-agent read cursors. |
| `coord-liveness` | read-only | `—` | Read-only real liveness probe per agent: combines OS process liveness for the heartbeat pid, presence heartbeat freshness, active claims, quota signals and an optional window-title probe; never wakes an agent or writes a file. |
| `coord-local-brain` | mutating | `ACTION` | TASK-009: read-only advisory-only local brain; never executes anything. |
| `coord-loop-verdict` | mutating | `--event-id` | Recompute one handoff loop verdict from filesystem evidence. |
| `coord-mcp-lifecycle` | mutating | `ACTION` | Inspect/prune AEP's own MCP lifecycle records, never generic processes. |
| `coord-mechanism-audit` | read-only | `--metrics-file` | Audit recorded mechanism metrics from a JSON/JSONL file and report read-only findings. |
| `coord-migrate` | mutating | `—` | Discover every agent that left a trace in the coordination zone (sessions, mailboxes, task states, claims, presence, journal, rooms), report each agent's unread mail/feed and ready commands, and with --apply write shared/enrollment. |
| `coord-model-admission` | mutating | `ACTION` | Validate an exact-tuple model admission registry or check one config tuple (fail-closed, offline). |
| `coord-nightly-loop` | mutating | `ACTION` | Advance the bounded unattended relay loop by one safe step. |
| `coord-onboarding` | mutating | `--agent` | Print the onboarding packet for an agent: session state, unread digest and situation commands. |
| `coord-orca` | mutating | `ACTION` | *未记录* |
| `coord-policy` | mutating | `ACTION --plan --window` | Validate a proposed action plan without touching the desktop. |
| `coord-presence` | mutating | `ACTION` | Signal, inspect or reconcile expiring team presence evidence. |
| `coord-proc-census` | read-only | `—` | Which live processes can AEP prove are its own? |
| `coord-process-probe` | read-only | `--pid` | Read-only probe of one pid: command line, executable path and parent chain via toolhelp and NtQueryInformationProcess. |
| `coord-project-evidence` | mutating | `ACTION` | Seal, verify or inspect time-bounded advisory evidence from another project. |
| `coord-provider-catalog` | read-only | `—` | List optional execution providers without installing or probing them. |
| `coord-provider-health` | mutating | `ACTION` | Mutate the deterministic provider health ledger: init, record a host-observed outcome, or reset an identity lock. |
| `coord-provider-health-status` | read-only | `--provider --config-digest` | Read-only provider health status showing persisted and derived states separately. |
| `coord-provider-select` | read-only | `—` | Read-only deterministic provider selection over the G1 admission registry and H1 health ledger. |
| `coord-providers` | mutating | `ACTION` | List, promote or retire optional execution providers. |
| `coord-quota-failover` | mutating | `ACTION` | TASK-008B: quota signal normalisation and idempotent failover. |
| `coord-reasoning` | mutating | `ACTION` | Create a structured reasoning request for a task or read its status from the coordination root. |
| `coord-relay-drill` | mutating | `—` | One-shot relay drill: plan or execute in-turn multi-agent dispatch. |
| `coord-release` | mutating | `--agent --task` | Release claims/<TASK>/owner. |
| `coord-result-check` | read-only | `—` | Verify that declared deliverables exist and match their declared identity. |
| `coord-review-state` | mutating | `ACTION` | Deterministic chunked-review transport state machine with serialized CAS state file. |
| `coord-route` | read-only | `--observation --window` | Replay a routing decision from recorded receipts, offline. |
| `coord-runtime` | read-only | `—` | Read-only proof of interpreter self-sufficiency; never installs or writes. |
| `coord-safety-gate` | read-only | `—` | Decide allow, confirm or deny for one proposed desktop input before it happens: dangerous shell text and Windows destructive/encoded commands are denied, confirmation floors (terminal input, sensitive fields, secret text, high-risk verbs, close/delete shortcuts, multiline typing) always ask, and turbo never waives a floor. |
| `coord-send` | irreversible | `--from --to --topic --kind` | Write a letter into messages/<to>/ and publish it on the live bus; --dispatch (default for warning letters) also attempts immediate desktop delivery, --mailbox-only opts out, --allow-launch permits launching the registered client. |
| `coord-session-readiness` | mutating | `—` | Read-only original-session anchor readiness; not a delivery or ACK claim. |
| `coord-session-set` | mutating | `--agent` | Write one agent's session policy file (mode, thread id, new-session policy, handoff style, notes). |
| `coord-situation` | read-only | `—` | One read-only board of what is running, who is alive, what is stuck or dead, and the exact `aep do --task-id . |
| `coord-skill-manifest` | mutating | `—` | Describe the command surface from the parser that defines it. |
| `coord-smoke-demo` | mutating | `—` | Run the complete coordination loop in an isolated directory (a fresh temporary directory unless an explicit empty --coord-root is given; a non-empty coord root is refused so the real workspace is never touched). |
| `coord-status` | read-only | `—` | Print a JSON summary of the coordination zone: per-agent session state, unread mailbox counts, wake queue/done/failed/pending counts and every task_states/*. |
| `coord-supervisor` | mutating | `—` | One-process watchdog for the unattended three-piece stack. |
| `coord-target-cooldown` | read-only | `--agent` | Why is the scheduler not sending to this agent? |
| `coord-task-state` | mutating | `--agent --task --phase --goal` | Write task_states/<TASK>. |
| `coord-telemetry-forecast` | mutating | `ACTION` | v0. |
| `coord-timeout-recovery` | read-only | `—` | Read-only Timeout Artifact Recovery surface (TASK-004): classify a timeout by its owning layer (DELIVERY_TIMEOUT / AGENT_EXECUTION_TIMEOUT / ARTIFACT_RECONCILIATION_TIMEOUT), list persisted recovery records under coordination/recovery/, or show one attempt's record. |
| `coord-trajectory` | mutating | `ACTION` | Record, check and replay a run without letting the replay re-fire it. |
| `coord-transcript` | irreversible | `ACTION` | Shared conversation bus so every agent can perceive every other session. |
| `coord-triage` | mutating | `--agent` | Read-only: everything waiting on one agent, merged across every root. |
| `coord-uia` | irreversible | `ACTION --agent` | Desktop transport: calibrate is read-only; compose/deliver can write an original chat. |
| `coord-unattended` | mutating | `ACTION` | Queue or run one bounded local task, routing to a live agent first. |
| `coord-vision` | read-only | `ACTION` | Ask a grounder where a control is, and compare it with a known answer. |
| `coord-volley-plan` | mutating | `--manifest-file --results-file --quota-remaining` | Plan a quota-aware volley of work waves from a manifest and results file. |
| `coord-wake` | irreversible | `--from --to --task --reason` | *未记录* |
| `coord-wake-cancel` | irreversible | `--id --actor --reason` | Cancel only an unconsumed wake request; never retract adapter input. |
| `coord-wake-dispatch` | irreversible | `--id` | *未记录* |
| `coord-wake-status` | mutating | `—` | Read-only wake pipeline status: queue/processing/done/failed counts, recent receipts and wake log tail. |
| `coord-watch` | mutating | `—` | Event-driven unattended wake watcher: watches the shared feed (low-cost mtime/size polling, optional watchdog) and catfish challenges; wakes an ONLINE_IDLE target through the calibrated wake router for user_instruction, announcement or catfish challenges; enforces per-agent cooldown and exponential backoff and blocks an agent after 3 consecutive wake failures, triggering failover. |
| `coord-wheel-compare` | read-only | `--lock --wheelhouse --environment --output` | *未记录* |
| `coord-workspace-index` | mutating | `VIEW` | Read-only shared workspace index; visibility is never acceptance. |
| `coord-workspace-members` | mutating | `ACTION --workspace-id` | Explicit workspace member claims and durable join notifications. |

## 联邦入口（federate）

| 命令 | 风险 | 必填 | 用途 |
| --- | --- | --- | --- |
| `federate` | irreversible | `ACTION` | Heartbeat, intake, status and revival for the persistent federation workspace. |

## 恢复内核（kernel-*）

| 命令 | 风险 | 必填 | 用途 |
| --- | --- | --- | --- |
| `kernel-checkpoint` | mutating | `--task-id --executor` | *未记录* |
| `kernel-continuation-plan` | read-only | `--agent --workspace` | *未记录* |
| `kernel-lease-acquire` | mutating | `--lease-type --resource --executor` | *未记录* |
| `kernel-lease-release` | mutating | `--lease-type --resource --executor --lease-epoch` | *未记录* |
| `kernel-op-reserve` | mutating | `--operation-key` | *未记录* |
| `kernel-op-transition` | mutating | `--operation-key --state` | *未记录* |
| `kernel-session-bind` | mutating | `--agent --provider --workspace --session-id` | *未记录* |
| `kernel-status` | read-only | `—` | *未记录* |

## 全局参数

| 参数 | 默认 | 用途 |
| --- | --- | --- |
| `--version` | `—` | print the installed Agent Evolution Protocol version and exit |
| `--root` | `.agent-evolution` | — |
| `--coord-root` | `—` | local coordination root for coord-* commands |
| `--kernel-root` | `—` | local recovery kernel root for kernel-* commands |
