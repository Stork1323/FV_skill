// PRP-REQ-001-01: o_busy is 0 while rst_a_n is low
// kind=reset_value req=REQ-001
module fv_mon_prp_req_001_01 (
  input logic clk_a,
  input logic rst_a_n,
  input logic clk_b,
  input logic rst_b,
  input logic i_send,
  input logic [3:0] i_data,
  input logic o_busy,
  input logic o_valid,
  input logic [3:0] o_data,
  input logic fv_start
);
  wire fv_armed = fv_start && !(!rst_a_n);
  wire fv_rst_armed = fv_start && (!rst_a_n);
  always @* begin
    if (fv_rst_armed) assert(o_busy == 1'b0);
  end
endmodule
