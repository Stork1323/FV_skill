// PRP-REQ-003-01: o_valid is 0 after a clk_b edge with rst_b high
// kind=reset_value req=REQ-003
module fv_mon_prp_req_003_01 (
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
  wire fv_armed = fv_start && !(rst_b);
  wire fv_rst_armed = fv_start && (rst_b);
  logic fv_rst_d1;
  initial fv_rst_d1 = 1'b0;
  always_ff @(posedge clk_b) fv_rst_d1 <= fv_start && (rst_b);
  always @* begin
    if (fv_start && fv_rst_d1) assert(o_valid == 1'b0);
  end
endmodule
