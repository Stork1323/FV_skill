# Clock/reset domains and CDC

- **Flops:** 12  **Clock domains:** 2  **Resets:** 2  **Crossings:** 3 (unsafe: 0)

Structural analysis of the flattened netlist. It locates crossings; it does not prove metastability safety, data coherency or reset-domain ordering.

## Clocks

| Domain | Signal | Edge | Kind | Flops |
|---|---|---|---|---:|
| `clk_a` | `clk_a` | posedge | port | 6 |
| `clk_b` | `clk_b` | posedge | port | 6 |

## Resets

| Reset | Kind | Active | Clock domains | Flops |
|---|---|---|---|---:|
| `rst_a_n` | async | low | clk_a (6) | 6 |
| `rst_b` | sync | high | clk_b (6) | 6 |

## Crossings

| ID | Class | Severity | From | To | Source | Destination | Width |
|---|---|---|---|---|---|---|---:|
| `CDC-001` | two_flop_sync | info | clk_a | clk_b | req_tog | req_s1 | 1 |
| `CDC-002` | handshake_data | info | clk_a | clk_b | data_hold | data_b | 4 |
| `CDC-003` | two_flop_sync | info | clk_b | clk_a | ack_tog | ack_s1 | 1 |

## Port domains

| Port | Domains |
|---|---|
| `clk_a` | - |
| `clk_b` | - |
| `i_data` | clk_a |
| `i_send` | clk_a |
| `o_busy` | clk_a |
| `o_data` | clk_b |
| `o_valid` | clk_b |
| `rst_a_n` | - |
| `rst_b` | clk_b |
