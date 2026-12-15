---
title: Telecom domain - agent tools vs customer device tools, lines, bills, fixes
description: Telecom traces (1,376). Two tool families (agent back-office tools vs phone/device tools usually run by the customer, requestor=user), agent-only traces with no customer, task_id format (issue type, injected faults, persona), result text formats (status bar, speed test, MMS, SIM), and SQL for payments, data refuel, roaming, line resume, device troubleshooting. Open for any telecom question.
topic: domains/telecom
---
# Telecom domain (`(attributes->>'domain') = 'telecom'`, 1,376 traces)

## Two kinds of traces
- **With customer (735 traces):** the agent calls back-office tools; the customer runs phone tools when asked. Those TOOL rows have `(attributes->>'requestor') = 'user'` (7,920 rows) and follow a `user-message` row with NULL `input.content` whose `input.tool_calls` lists them.
- **Agent-only (641 traces):** no `user-message` rows; the agent calls the phone tools itself (`requestor = 'assistant'`), ends with the text `###STOP###`. Only models gpt-4.1 and o4-mini.
- So **classify a tool by `name`, not requestor**, for questions about device actions; use requestor only for "who ran it".
- Only agent-requested calls ever have `status = 'ERROR'`.

## task_id (root row)
Format `[issue]fault1|fault2|...[PERSONA:x]`, e.g. `[service_issue]airplane_mode_on|overdue_bill_suspension[PERSONA:None]`.
```sql
SELECT regexp_extract(attributes->>'task_id', '^\[([a-z_]+)\]', 1) AS issue,       -- mms_issue, mobile_data_issue, service_issue
       regexp_extract(attributes->>'task_id', 'PERSONA:(\w+)', 1) AS persona,       -- None, Easy, Hard
       count(*) AS traces
FROM tau2_traces.main.spans
WHERE parent_span_id IS NULL AND (attributes->>'domain') = 'telecom'
GROUP BY ALL ORDER BY traces DESC;
```
Fault test: `(attributes->>'task_id') LIKE '%overdue_bill_suspension%'`.

## Agent back-office tools
| tool | arguments | result |
|---|---|---|
| `get_customer_by_phone` / `get_customer_by_id` / `get_customer_by_name` | phone_number / customer_id / full_name, dob | customer JSON: customer_id (`C1001`), full_name, account_status, line_ids, bill_ids (by_name returns a list, `[]` if none) |
| `get_details_by_id` | id | JSON for a line (`L...`: phone_number, status `Active`/`Suspended`, plan_id, data_used_gb, data_refueling_gb, roaming_enabled, contract_end_date), plan (`P...`: name, data_limit_gb, price_per_month), bill (`B...`: total_due, due_date, line_items, status `Paid`/`Issued`/`Overdue`/`Draft`), device (`D...`), customer (`C...`) |
| `get_bills_for_customer` | customer_id | list of bill JSON |
| `get_data_usage` | customer_id, line_id | {data_used_gb, data_limit_gb, data_refueling_gb, cycle_end_date} (numbers as strings) |
| `send_payment_request` | customer_id, bill_id | text `Payment request sent...`; error if one is already pending |
| `refuel_data` | customer_id, line_id, gb_amount | {message, new_data_refueling_gb, charge} |
| `enable_roaming` / `disable_roaming` | customer_id, line_id | text `Roaming enabled successfully` |
| `resume_line` | customer_id, line_id | {message, line}; error `Line must be suspended to resume` |
| `transfer_to_human_agents` | summary | `Transfer successful` (542 traces) |

## Phone/device tools (results are sentences, not JSON)
No arguments unless noted. Many results end with a line `Status Bar: ...`.
- Checks: `check_status_bar` (`✈️ Airplane Mode`, `📵 No Signal`, `📶⁴ Excellent | 5G | 📱 Data Enabled`), `check_network_status` (lines such as `Airplane Mode: ON`, `SIM Card Status: missing`, `Cellular Connection: no_service`), `check_sim_status` (`active and working` / `No SIM card detected` / `locked with a PIN code`), `run_speed_test` (`Speed Test Result: 275.00 Mbps (Excellent)...` or `Speed test failed: No Connection.`), `can_send_mms` (`can send` / `cannot send`), `check_apn_settings`, `check_network_mode_preference`, `check_wifi_calling_status`, `check_data_restriction_status`, `check_vpn_status`, `check_installed_apps`, `check_app_permissions` (app_name), `check_payment_request`.
- Fixes: `toggle_airplane_mode`, `toggle_data`, `toggle_roaming`, `toggle_wifi_calling`, `toggle_data_saver_mode`, `set_network_mode_preference` (mode), `reset_apn_settings`, `set_apn_settings`, `reseat_sim_card`, `reboot_device`, `disconnect_vpn`, `grant_app_permission` (app_name, permission), `make_payment` (`Payment of 65.0 USD has been made for bill B1234321.`).
- A failed check or no-op is still `status = 'OK'` (`Speed test failed`, `cannot send MMS`, `make_payment` -> `You do not have a payment request.`): read the text with `LIKE`/`regexp_extract`.

## Patterns
Who ran each tool: group TOOL rows by `name, attributes->>'requestor'`.
```sql
-- outcome per trace: did the final MMS / speed check pass?
SELECT trace_id,
       arg_max(output->>'content', (attributes->>'message_index')::INT) FILTER (WHERE name = 'can_send_mms' AND status = 'OK') AS last_mms_check,
       arg_max(regexp_extract(output->>'content', '\(([A-Za-z ]+)\)', 1), (attributes->>'message_index')::INT) FILTER (WHERE name = 'run_speed_test') AS last_speed_rating
FROM tau2_traces.main.spans
WHERE (attributes->>'domain') = 'telecom' GROUP BY trace_id;
```
```sql
-- payments made and amount paid (parsed from text)
SELECT count(*) AS payments, count(DISTINCT trace_id) AS traces,
       sum(regexp_extract(output->>'content', 'Payment of ([0-9.]+) USD', 1)::DOUBLE) AS paid_usd
FROM tau2_traces.main.spans
WHERE name = 'make_payment' AND (output->>'content') LIKE 'Payment of%';
```
- Data refuel charge: `((output->>'content')::JSON->>'charge')::DOUBLE` on `refuel_data` OK rows; GB: `(input->>'gb_amount')::DOUBLE`.
- Line was suspended: `get_details_by_id` OK row with `((output->>'content')::JSON->>'status') = 'Suspended'`; resumed: `resume_line` with `status = 'OK'`.
