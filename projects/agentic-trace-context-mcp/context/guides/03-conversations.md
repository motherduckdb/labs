---
title: Conversations - message text, ending markers, human transfer, agent-only traces
description: Where customer and agent text lives, the ###STOP### / ###TRANSFER### / ###OUT-OF-SCOPE### ending markers, how human transfer/escalation is recorded, customer messages that are tool runs, telecom traces with no customer, curly apostrophes in text. Open for questions about what was said, how a conversation ended, or escalations.
topic: conversations
---
# Conversations

- Customer text: `input.content` of `user-message` spans. Agent text: `output.content` of LLM spans (null when only tool calls).
- `message_index` 0 is the agent's canned greeting; the customer first speaks at 1.
- `user-message` with null `input.content` = customer running phone tools (telecom), not speech.
- **Agent-only traces** (telecom): no `user-message` spans; the agent runs every tool; root `input.content` null; agent's last text `###STOP###`.
- Customer text uses curly apostrophes (`’`); a straight `'` literal misses.

## Endings
Marker in the customer's last message, possibly after other text:
- `###STOP###`: customer done.
- `###TRANSFER###`: customer acknowledges hand-off to a human.
- `###OUT-OF-SCOPE###`: customer simulator gave up.
- None: length limit hit.

## Human transfer
- Agent calls `transfer_to_human_agents` (`input.summary` = reason), then says `YOU ARE BEING TRANSFERRED TO A HUMAN AGENT. PLEASE HOLD ON.`
- Tool call and `###TRANSFER###` marker can occur without each other. Default "transferred" = tool call.
- A customer asking for a human shows only in customer text.
