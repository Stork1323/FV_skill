// COV-REQ-006-01: a transfer completes with o_valid high
// role=cover kind=cover req=REQ-006
module fv_cov_cov_req_006_01 (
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
  wire fv_armed = fv_start && !(rst_b);
  wire fv_rst_armed = fv_start && (rst_b);
  assign fv_cover = (fv_armed) && (o_valid);
endmodule
