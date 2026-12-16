---
title: Telecom domain - agent tools vs customer phone tools, task_id format, result text
description: Telecom's two tool families (agent back-office tools vs phone tools run by the customer, requestor=user), agent-only traces, the task_id format (issue type, injected faults, persona), tool arguments and result fields/text formats for lines, bills, payments, data refuel, roaming and device troubleshooting. Open for any telecom question.
topic: domains/telecom
---
# Telecom

- Normal traces: agent calls back-office tools; customer runs phone tools (`requestor` = `user`).
- Agent-only traces (no `user-message` spans): agent runs the phone tools itself. Identify phone tools by `name`, not requestor.
- `task_id` = `[issue]fault1|fault2|...[PERSONA:x]`. Issue: `mms_issue`, `mobile_data_issue`, `service_issue`. Faults = injected problems (e.g. `airplane_mode_on`, `overdue_bill_suspension`). Persona: None/Easy/Hard.

## Back-office tools (JSON text unless noted)
| tool | `input` | `output.content` |
|---|---|---|
| `get_customer_by_phone`, `get_customer_by_id`, `get_customer_by_name` | phone_number / customer_id / full_name, dob | customer: customer_id, full_name, account_status, line_ids, bill_ids, payment_methods (by_name: list) |
| `get_details_by_id` | id | by id prefix: `L` line {phone_number, status Active/Suspended, plan_id, device_id, data_used_gb, data_refueling_gb, roaming_enabled, contract_end_date, suspension_start_date}; `P` plan {name, data_limit_gb, price_per_month, data_refueling_price_per_gb}; `B` bill {total_due, due_date, line_items, status Paid/Issued/Overdue/Draft}; `D` device; `C` customer |
| `get_bills_for_customer` | customer_id | [bill] |
| `get_data_usage` | customer_id, line_id | {data_used_gb, data_limit_gb, data_refueling_gb, cycle_end_date}, numbers as strings |
| `send_payment_request` | customer_id, bill_id | sentence |
| `refuel_data` | customer_id, line_id, gb_amount | {message, new_data_refueling_gb, charge} |
| `enable_roaming`, `disable_roaming` | customer_id, line_id | sentence (line's account roaming, not the phone's `toggle_roaming`) |
| `resume_line` | customer_id, line_id | {message, line} |

## Phone tools (sentence results; actions except `make_payment` append `Status Bar: ...`)
No arguments unless noted.
- Checks: `check_status_bar`, `check_network_status` (lines `Airplane Mode:`, `SIM Card Status:`, `Cellular Connection:`, `Mobile Data Enabled:`, `Data Roaming Enabled:` ...), `check_sim_status` (active / no SIM detected / locked with PIN), `run_speed_test` (`Speed Test Result: <n> Mbps (<rating>)` or `Speed test failed: No Connection.`), `can_send_mms` (`can send`/`cannot send`), `check_apn_settings`, `check_network_mode_preference`, `check_wifi_calling_status`, `check_data_restriction_status` (data saver), `check_vpn_status`, `check_installed_apps`, `check_app_permissions` (app_name), `check_app_status` (app_name), `check_payment_request`.
- Actions: `toggle_airplane_mode`, `toggle_data`, `toggle_roaming` (phone's data-roaming switch), `toggle_wifi_calling`, `toggle_data_saver_mode`, `set_network_mode_preference` (mode), `reset_apn_settings`, `set_apn_settings` (apn_settings), `reseat_sim_card`, `reboot_device`, `disconnect_vpn`, `grant_app_permission` (app_name, permission), `make_payment` (`Payment of <amount> USD has been made for bill <id>.`).
- Toggles take no target state; the result gives it (`... is now ON/OFF`).
- Failed checks and no-ops are OK status (e.g. `make_payment` without a request: `You do not have a payment request.`); only the text tells.
- Whether the issue got fixed shows only in the last check results (`can_send_mms`, `run_speed_test`, `check_status_bar`).
