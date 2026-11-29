# Clock/reset domains and CDC

- **Flops:** 4  **Clock domains:** 2  **Resets:** 2  **Crossings:** 1 (unsafe: 0)

Structural analysis of the flattened netlist. It locates crossings; it does not prove metastability safety, data coherency or reset-domain ordering.

## Clocks

| Domain | Signal | Edge | Kind | Flops |
|---|---|---|---|---:|
| `clk_b` | `clk_b` | posedge | port | 3 |
| `clk_a` | `clk_a` | posedge | port | 1 |

## Resets

| Reset | Kind | Active | Clock domains | Flops |
|---|---|---|---|---:|
| `rst_b_n` | async | low | clk_b (3) | 3 |
| `rst_a_n` | async | low | clk_a (1) | 1 |

## Crossings

| ID | Class | Severity | From | To | Source | Destination | Width |
|---|---|---|---|---|---|---|---:|
| `CDC-001` | two_flop_sync | info | clk_a | clk_b | dbg_req_a | req_b_meta | 1 |

## Port domains

| Port | Domains |
|---|---|
| `clk_a` | - |
| `clk_b` | - |
| `dbg_req_a` | clk_a |
| `dbg_req_b_sync` | clk_b |
| `i_req` | clk_a |
| `o_ack` | clk_b |
| `rst_a_n` | - |
| `rst_b_n` | - |
