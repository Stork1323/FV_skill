// ACT-REQ-004-01: auto activation witness for PRP-REQ-004-01
// role=cover kind=cover req=REQ-004
module fv_cov_act_req_004_01 (
  input logic clk_a,
  input logic rst_a_n,
  input logic clk_b,
  input logic rst_b_n,
  input logic i_req,
  input logic o_ack,
  input logic dbg_req_a,
  input logic dbg_req_b_sync,
  input logic fv_start,
  output logic fv_cover
);
  wire fv_armed = fv_start && !(!rst_b_n);
  wire fv_rst_armed = fv_start && (!rst_b_n);
  assign fv_cover = (fv_armed) && (dbg_req_b_sync && !o_ack);
endmodule
