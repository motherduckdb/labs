---
title: Retail domain - tools, order fields, cancel/return/exchange, refund convention
description: Retail tool names with argument and result field paths, the order JSON object (items, status values, payment_history payment/refund entries, return/exchange fields), how cancellations (with reason), returns, exchanges, order modifications and customer authentication appear. Open for any retail business question.
topic: domains/retail
---
# Retail

Agent-called tools only. JSON results are text in `output.content`.

| tool | `input` | `output.content` |
|---|---|---|
| `find_user_id_by_email` | email | user id (authentication) |
| `find_user_id_by_name_zip` | first_name, last_name, zip | user id (authentication) |
| `get_user_details` | user_id | user: name, address, email, payment_methods {id: {source, balance}}, orders [ids] |
| `get_order_details` | order_id | order |
| `get_product_details` | product_id | {name, product_id, variants {item_id: {options, available, price}}} |
| `list_all_product_types` | - | {product name: product_id} |
| `cancel_pending_order` | order_id, reason (`no longer needed` / `ordered by mistake`) | order, status `cancelled` |
| `return_delivered_order_items` | order_id, item_ids[], payment_method_id | order, status `return requested` |
| `exchange_delivered_order_items` | order_id, item_ids[], new_item_ids[], payment_method_id | order, status `exchange requested` |
| `modify_pending_order_items` | order_id, item_ids[], new_item_ids[], payment_method_id | order, status `pending (item modified)` |
| `modify_pending_order_address` | order_id, address1, address2, city, state, country, zip | order |
| `modify_pending_order_payment` | order_id, payment_method_id | order |
| `modify_user_address` | user_id, address fields | user |

**Order**: order_id (`#W` + digits, `#` included), user_id, address, items [{name, product_id, item_id, price, options}], status (pending / processed / delivered / cancelled / pending (item modified) / return requested / exchange requested), fulfillments [{tracking_id, item_ids}], payment_history [{transaction_type, amount, payment_method_id}], cancel_reason, exchange_items, exchange_new_items, exchange_payment_method_id, exchange_price_difference, return_items, return_payment_method_id.

- product_id = product type; item_id = a variant.
- `payment_history.amount` is **always positive**; `transaction_type` (`payment`/`refund`) gives direction.
- Cancel appends a `refund` entry. Modify-items appends a `payment` or `refund` for the price difference. Return sets only `return_items`/`return_payment_method_id` (no refund entry). Exchange sets `exchange_price_difference`.
- `payment_method_id` prefix = method: `credit_card_`, `paypal_`, `gift_card_`.
