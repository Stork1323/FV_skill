// ACT-REQ-002-01: auto activation witness for PRP-REQ-002-01
// role=cover kind=cover req=REQ-002
module fv_cov_act_req_002_01 (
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
  wire fv_armed = fv_start && !(!rst_a_n);
  wire fv_rst_armed = fv_start && (!rst_a_n);
  assign fv_cover = (fv_armed) && (i_req && !dbg_req_a);
endmodule
