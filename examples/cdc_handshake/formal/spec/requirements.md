---
schema_version: 1.0
design: cdc_handshake
top: cdc_handshake
spec: spec/spec.md
spec_sha256: a2f732923506b488d42bd2cf5dec552c4121920a2df07b9432b66b05c4d77972
generated_by: formal-sva/fv_extract.py
---

# Formal requirement extraction: cdc_handshake

## Features

| ID | Class | Statement | Source |
|---|---|---|---|
| `F01` | Mandatory | Send handshake in clock domain A | L15 |
| `F02` | Mandatory | Receive and valid pulse in clock domain B | L16 |
| `F03` | Mandatory | End-to-end transfer latency across the clock domains | L17 |

## Requirements

### REQ-001 -- Domain A reset clears busy

- **Feature:** F01
- **Category:** reset
- **Statement:** While rst_a_n is low, o_busy shall be 0.
- **Source:** L37
- **Evidence:** "While `rst_a_n` is low, `o_busy` shall be 0."
- **Clarity:** clear
- **Proposed property:** reset_value
- **Owner:** spec_agent
- **Blocking:** no

### REQ-002 -- An accepted send sets busy

- **Feature:** F01
- **Category:** handshake
- **Statement:** When i_send is 1 and o_busy is 0, o_busy shall be 1 on the next rising edge of clk_a.
- **Source:** L39
- **Evidence:** "When `i_send` is 1 and `o_busy` is 0, `o_busy` shall be 1 on the next rising edge of `clk_a`."
- **Clarity:** clear
- **Proposed property:** next
- **Owner:** spec_agent
- **Blocking:** no

### REQ-003 -- Domain B synchronous reset clears valid

- **Feature:** F02
- **Category:** reset
- **Statement:** When rst_b is 1 on a rising edge of clk_b, o_valid shall be 0 after that edge.
- **Source:** L43
- **Evidence:** "When `rst_b` is 1 on a rising edge of `clk_b`, `o_valid` shall be 0 after that edge."
- **Clarity:** clear
- **Proposed property:** reset_value
- **Owner:** spec_agent
- **Blocking:** no

### REQ-004 -- Valid is a one-cycle pulse

- **Feature:** F02
- **Category:** protocol
- **Statement:** When o_valid is 1, o_valid shall be 0 on the next rising edge of clk_b.
- **Source:** L45
- **Evidence:** "When `o_valid` is 1, `o_valid` shall be 0 on the next rising edge of `clk_b`."
- **Clarity:** clear
- **Proposed property:** next
- **Owner:** spec_agent
- **Blocking:** no

### REQ-005 -- Send to valid latency across domains

- **Feature:** F03
- **Category:** latency
- **Statement:** After a send is accepted in domain A, o_valid shall be 1 within 3 to 5 rising edges of clk_b.
- **Source:** L49
- **Evidence:** "After a send is accepted in domain A, `o_valid` shall be 1 within 3 to 5 rising edges of `clk_b`."
- **Clarity:** clear
- **Proposed property:** response
- **Owner:** spec_agent
- **Blocking:** no
- **Notes:** "Accepted" is defined by section 4.1 (i_send 1 while o_busy 0); edges are counted after the accepting clk_a edge.

### REQ-006 -- A completed transfer is reachable

- **Feature:** F03
- **Category:** reachability
- **Statement:** A transfer that completes with o_valid 1 shall be reachable after reset.
- **Source:** L55
- **Evidence:** "A transfer that completes with `o_valid` 1 shall be reachable after reset."
- **Clarity:** clear
- **Proposed property:** cover
- **Owner:** spec_agent
- **Blocking:** no
