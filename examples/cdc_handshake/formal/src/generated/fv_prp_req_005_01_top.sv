// Wrapper for PRP-REQ-005-01: o_valid pulses within 3 to 5 clk_b edges after a send is accepted
module fv_top_prp_req_005_01 (
  input logic clk_a,
  input logic rst_a_n,
  input logic clk_b,
  input logic rst_b,
  input logic i_send,
  input logic [3:0] i_data,
  input logic fv_start,
  input logic fv_pick
);
  (* keep *) logic o_busy;
  (* keep *) logic o_valid;
  (* keep *) logic [3:0] o_data;
  (* keep *) cdc_handshake #(.W(4)) u_dut (.clk_a(clk_a), .rst_a_n(rst_a_n), .clk_b(clk_b), .rst_b(rst_b), .i_send(i_send), .i_data(i_data), .o_busy(o_busy), .o_valid(o_valid), .o_data(o_data));
  (* keep *) fv_mon_prp_req_005_01 u_mon (.clk_a(clk_a), .rst_a_n(rst_a_n), .clk_b(clk_b), .rst_b(rst_b), .i_send(i_send), .i_data(i_data), .o_busy(o_busy), .o_valid(o_valid), .o_data(o_data), .fv_start(fv_start), .fv_pick(fv_pick));
endmodule
