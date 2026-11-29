// COV-REQ-002-01: a send is accepted in domain A
// role=cover kind=cover req=REQ-002
module fv_cov_cov_req_002_01 (
  input logic clk_a,
  input logic rst_a_n,
  input logic clk_b,
  input logic rst_b,
  input logic i_send,
  input logic [3:0] i_data,
  input logic o_busy,
  input logic o_valid,
  input logic [3:0] o_data,
  input logic fv_start,
  output logic fv_cover
);
  wire fv_armed = fv_start && !(!rst_a_n);
  wire fv_rst_armed = fv_start && (!rst_a_n);
  assign fv_cover = (fv_armed) && (i_send && !o_busy);
endmodule
