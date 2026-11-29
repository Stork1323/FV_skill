# CDC Handshake — Block Specification

## 1. Overview

The block transfers a W-bit data word from clock domain A to clock domain B
with a toggle request/acknowledge handshake. The two clocks are asynchronous.
Domain A uses an active-low asynchronous reset; domain B uses an active-high
synchronous reset. Both resets are applied together at power-up, and domain A
leaves reset only after domain B has left reset.

## 2. Key Features

| ID | Feature | Class |
|---|---|---|
| F01 | Send handshake in clock domain A | Mandatory |
| F02 | Receive and valid pulse in clock domain B | Mandatory |
| F03 | End-to-end transfer latency across the clock domains | Mandatory |

## 3. Interface

| Signal | Direction | Width | Clock | Reset | Description |
|---|---|---|---|---|---|
| `clk_a` | in | 1 | — | — | Domain A rising-edge clock. |
| `rst_a_n` | in | 1 | `clk_a` | — | Active-low asynchronous reset for domain A. |
| `clk_b` | in | 1 | — | — | Domain B rising-edge clock, asynchronous to `clk_a`. |
| `rst_b` | in | 1 | `clk_b` | — | Active-high synchronous reset for domain B. |
| `i_send` | in | 1 | `clk_a` | `rst_a_n` | Send request, sampled in domain A. |
| `i_data` | in | W | `clk_a` | `rst_a_n` | Data to send, captured with an accepted send. |
| `o_busy` | out | 1 | `clk_a` | `rst_a_n` | A transfer is in flight. |
| `o_valid` | out | 1 | `clk_b` | `rst_b` | One-cycle pulse: a new word is on `o_data`. |
| `o_data` | out | W | `clk_b` | `rst_b` | Received data word. |

## 4. Functional Description

### 4.1 Domain A send handshake

While `rst_a_n` is low, `o_busy` shall be 0.

When `i_send` is 1 and `o_busy` is 0, `o_busy` shall be 1 on the next rising edge of `clk_a`.

### 4.2 Domain B receive

When `rst_b` is 1 on a rising edge of `clk_b`, `o_valid` shall be 0 after that edge.

When `o_valid` is 1, `o_valid` shall be 0 on the next rising edge of `clk_b`.

### 4.3 End-to-end latency

After a send is accepted in domain A, `o_valid` shall be 1 within 3 to 5 rising edges of `clk_b`.

The acknowledge returns to domain A through a second two-flop synchronizer.

### 4.4 Verification scenarios

A transfer that completes with `o_valid` 1 shall be reachable after reset.

## 5. Notes

The synchronizers are two-flop synchronizers. Metastability and MTBF are out of
scope; the formal contract checks the logical handshake behaviour.
