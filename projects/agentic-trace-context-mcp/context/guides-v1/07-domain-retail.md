---
title: Retail domain - tools, order fields, cancellations, returns, exchanges, refunds
description: Retail traces (1,824). Tool list with argument names and result shapes, the order JSON object (items, status, payment_history with payment/refund, return/exchange fields), and SQL for order lookups, cancellations (with reason), returns, exchanges, item/address/payment modifications, customer authentication failures. Open for any retail business question.
topic: domains/retail
---
# Retail domain (`(attributes->>'domain') = 'retail'`, 1,824 traces)

All tools are called by the agent. Result = `output->>'content'` (text); parse JSON ones with `(output->>'content')::JSON` after filtering `status = 'OK'`.

| tool (`name`) | `input` arguments | result |
|---|---|---|
| `find_user_id_by_email` | email | user id as plain text (e.g. `yara_muller_8652`), or `Error: User not found` |
| `find_user_id_by_name_zip` | first_name, last_name, zip | same |
| `get_user_details` | user_id | user object: name, address, email, payment_methods (map id -> {source, balance}), orders (list of order ids) |
| `get_order_details` | order_id | order object (below), or `Error: Order not found` |
| `get_product_details` | product_id | {name, product_id, variants: map item_id -> {options, available, price}} |
| `list_all_product_types` | none | map product name -> product_id |
| `cancel_pending_order` | order_id, reason (`no longer needed` / `ordered by mistake`) | order object, status `cancelled` |
| `return_delivered_order_items` | order_id, item_ids[], payment_method_id | order object, status `return requested` |
| `exchange_delivered_order_items` | order_id, item_ids[], new_item_ids[], payment_method_id | order object, status `exchange requested` |
| `modify_pending_order_items` | order_id, item_ids[], new_item_ids[], payment_method_id | order object, status `pending (item modified)` |
| `modify_pending_order_address` | order_id, address1, address2, city, state, country, zip | order object |
| `modify_pending_order_payment` | order_id, payment_method_id | order object |
| `modify_user_address` | user_id, address fields | user object |
| `calculate`, `transfer_to_human_agents` | expression / summary | number as text / `Transfer successful` |

**Order object** keys: order_id (`#W` + 7 digits, the `#` is part of the id), user_id, address, items [{name, product_id, item_id, price, options}], status (`pending`, `processed`, `delivered`, `cancelled`, `pending (item modified)`, `return requested`, `exchange requested`), fulfillments [{tracking_id, item_ids}], payment_history [{transaction_type `payment`/`refund`, amount (always positive), payment_method_id}], cancel_reason, exchange_items, exchange_new_items, exchange_payment_method_id, exchange_price_difference, return_items, return_payment_method_id.
- product_id identifies a product type; item_id a specific variant. Payment method ids start with `credit_card_`, `paypal_`, `gift_card_`.
- **A business action happened only if its row has `status = 'OK'`.** Failed attempts are `status = 'ERROR'` (`Error: Non-delivered order cannot be exchanged`, `Payment method should be the original payment method`, ...), frequent on exchange/modify/return and on the two `find_user_id_*` tools (failed customer authentication).
- Refunds: cancelling adds a `refund` entry to `payment_history` for the paid amount; modifying items adds a `payment` or `refund` entry for the price difference. A return only records `return_items`/`return_payment_method_id` (no refund entry); an exchange records `exchange_price_difference`.
- An order is often looked up several times per trace: `count(DISTINCT input->>'order_id')` for orders, `count(*)` for calls.

## Patterns
Succeeded vs failed per action: `count(*) FILTER (WHERE status = 'OK')` and `... = 'ERROR'` grouped by `name` over the write tools (`cancel_pending_order`, `return_delivered_order_items`, `exchange_delivered_order_items`, `modify_*`).
```sql
-- cancellations by reason with refunded amount (refund entries of the returned order)
SELECT s.input->>'reason' AS reason, count(DISTINCT s.span_id) AS cancellations,
       sum((p.e->>'amount')::DOUBLE) FILTER (WHERE (p.e->>'transaction_type') = 'refund') AS refunded_usd
FROM tau2_traces.main.spans s,
     unnest(from_json((s.output->>'content')::JSON->'payment_history', '["json"]')) AS p(e)
WHERE s.name = 'cancel_pending_order' AND s.status = 'OK'
GROUP BY ALL;
```
```sql
-- returns and exchanges: items involved, price difference
SELECT name, count(*) AS calls,
       sum(json_array_length(input->'item_ids')) AS items,
       sum(((output->>'content')::JSON->>'exchange_price_difference')::DOUBLE) AS exchange_price_diff
FROM tau2_traces.main.spans
WHERE name IN ('return_delivered_order_items','exchange_delivered_order_items') AND status = 'OK'
GROUP BY name;
```
```sql
-- order lookups: status seen at lookup, and not-found lookups
SELECT coalesce((TRY_CAST((output->>'content') AS JSON))->>'status', status_message) AS result,
       count(*) AS lookups, count(DISTINCT input->>'order_id') AS orders
FROM tau2_traces.main.spans WHERE name = 'get_order_details' GROUP BY ALL ORDER BY lookups DESC;
```
- Authentication failed then succeeded: a `find_user_id_*` ERROR followed by a `find_user_id_*` OK in the same trace (retry patterns in `tools`).
