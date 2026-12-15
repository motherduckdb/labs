---
title: Airline domain - tools, reservation fields, bookings, cancellations, refunds
description: Airline traces (800). Tool list with argument names and result shapes, the reservation JSON object (flights, passengers, payment_history, cabin, insurance, status), and SQL for cancellations, refunds, bookings, flight/cabin changes, baggage, compensation certificates, flight searches. Open for any airline business question.
topic: domains/airline
---
# Airline domain (`(attributes->>'domain') = 'airline'`, 800 traces)

All tools are called by the agent. Result = `output->>'content'` (text); parse JSON ones with `(output->>'content')::JSON` after filtering `status = 'OK'`.

| tool (`name`) | `input` arguments | result |
|---|---|---|
| `get_user_details` | user_id | user object: name, address, email, dob, payment_methods (map id -> {source, amount}), saved_passengers, membership (regular/silver/gold), reservations (list of ids) |
| `get_reservation_details` | reservation_id | reservation object (below) |
| `search_direct_flight` / `search_onestop_flight` | origin, destination, date | list of flights (onestop: list of 2-flight lists); `[]` = none found (status OK) |
| `get_flight_status` | flight_number, date | plain text: available / delayed / landed / cancelled |
| `book_reservation` | user_id, origin, destination, flight_type, cabin, flights[], passengers[], payment_methods[{payment_id, amount}], total_baggages, nonfree_baggages, insurance | new reservation object |
| `update_reservation_flights` | reservation_id, cabin, flights[{flight_number, date}], payment_id | updated reservation object (also used for cabin upgrades/downgrades) |
| `update_reservation_baggages` | reservation_id, total_baggages, nonfree_baggages, payment_id | updated reservation object |
| `update_reservation_passengers` | reservation_id, passengers[{first_name, last_name, dob}] | updated reservation object |
| `cancel_reservation` | reservation_id | reservation object with `"status": "cancelled"` |
| `send_certificate` | user_id, amount | text `Certificate certificate_N added to user U with amount A.` (compensation) |
| `calculate`, `list_all_airports`, `transfer_to_human_agents` | expression / none / summary | number as text / list / `Transfer successful` |

**Reservation object** keys: reservation_id (6 chars, e.g. `8C8K4E`), user_id (e.g. `mia_kim_4397`), origin, destination (IATA), flight_type (`one_way`/`round_trip`), cabin (`basic_economy`/`economy`/`business`), flights [{flight_number `HAT123`, origin, destination, date, price}], passengers [{first_name, last_name, dob}], payment_history [{payment_id, amount}], created_at, total_baggages, nonfree_baggages, insurance (`yes`/`no`), status (null, or `cancelled`).
- `payment_history.amount` is signed: positive = charged, **negative = refunded**. A cancellation appends a negative entry for the full amount; a flight change appends the price difference (+ charge or - refund). Payment ids start with `credit_card_`, `gift_card_`, `certificate_`.
- **A business action happened only if its row has `status = 'OK'`.** Failed attempts are `status = 'ERROR'` (`Error: Payment amount does not add up...`, `Not enough seats`, `Gift card balance is not enough`), common on `book_reservation` and `update_reservation_flights`.
- A reservation can be looked up or changed several times per trace: `count(DISTINCT input->>'reservation_id')` for reservations, `count(*)` for calls.

## Patterns
```sql
-- cancellations: calls, traces, and total refunded
SELECT count(DISTINCT s.span_id) AS cancellations, count(DISTINCT s.trace_id) AS traces,
       -sum((p.e->>'amount')::DOUBLE) FILTER (WHERE (p.e->>'amount')::DOUBLE < 0) AS refunded_usd
FROM tau2_traces.main.spans s,
     unnest(from_json((s.output->>'content')::JSON->'payment_history', '["json"]')) AS p(e)
WHERE s.name = 'cancel_reservation' AND s.status = 'OK';
```
(The unnest repeats each call once per payment entry, so count calls with `count(DISTINCT span_id)`.)

Succeeded vs failed per action: `count(*) FILTER (WHERE status = 'OK')` and `... = 'ERROR'` grouped by `name` over the write tools (`book_reservation`, `cancel_reservation`, `update_reservation_*`, `send_certificate`).
```sql
-- bookings by cabin with amount paid at booking (sum over a list argument)
SELECT input->>'cabin' AS cabin, count(*) AS bookings,
       sum(list_sum([(x->>'amount')::DOUBLE FOR x IN from_json(input->'payment_methods', '["json"]')])) AS paid_usd
FROM tau2_traces.main.spans
WHERE name = 'book_reservation' AND status = 'OK' GROUP BY ALL;
```
- Certificates issued: `name = 'send_certificate' AND status = 'OK'`, amount `(input->>'amount')::DOUBLE`.
- Cabin changes and flight changes both use `update_reservation_flights`; compare `input->>'cabin'` with the cabin in the earlier `get_reservation_details` result.
- Membership/insurance come from lookup results: `(output->>'content')::JSON->>'membership'` on `get_user_details` OK rows.
