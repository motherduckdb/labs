---
title: Airline domain - tools, reservation fields, refund sign convention
description: Airline tool names with argument and result field paths, the reservation JSON object (flights, passengers, payment_history, cabin, insurance, status), how cancellations, refunds, flight/cabin changes and compensation certificates appear. Open for any airline business question.
topic: domains/airline
---
# Airline

Agent-called tools only. JSON results are text in `output.content`.

| tool | `input` | `output.content` |
|---|---|---|
| `get_user_details` | user_id | user: name, address, email, dob, payment_methods {id: {source, amount}}, saved_passengers, membership (regular/silver/gold), reservations [ids] |
| `get_reservation_details` | reservation_id | reservation |
| `search_direct_flight`, `search_onestop_flight` | origin, destination, date | [flight] (onestop: [[flight, flight]]); flight: flight_number, origin, destination, status, scheduled times, available_seats and prices per cabin |
| `get_flight_status` | flight_number, date | available / delayed / landed / cancelled |
| `book_reservation` | user_id, origin, destination, flight_type, cabin, flights[{flight_number, date}], passengers[], payment_methods[{payment_id, amount}], total_baggages, nonfree_baggages, insurance | reservation |
| `update_reservation_flights` | reservation_id, cabin, flights[], payment_id | reservation (also changes cabin) |
| `update_reservation_baggages` | reservation_id, total_baggages, nonfree_baggages, payment_id | reservation |
| `update_reservation_passengers` | reservation_id, passengers[{first_name, last_name, dob}] | reservation |
| `cancel_reservation` | reservation_id | reservation, status `cancelled` |
| `send_certificate` | user_id, amount | sentence (compensation) |
| `list_all_airports` | - | [{iata, city}] |

**Reservation**: reservation_id, user_id, origin, destination, flight_type (one_way/round_trip), cabin (basic_economy/economy/business), flights [{flight_number, origin, destination, date, price}], passengers, payment_history [{payment_id, amount}], created_at, total_baggages, nonfree_baggages, insurance (yes/no), status (null/`cancelled`).

- `payment_history.amount` is **signed**: positive = charge, negative = refund. Cancel appends a negative entry; a flight/cabin change appends the price difference.
- `payment_id` prefix = method: `credit_card_`, `gift_card_`, `certificate_`.
- Cabin change = `update_reservation_flights` whose `input.cabin` differs from the reservation's prior cabin.
