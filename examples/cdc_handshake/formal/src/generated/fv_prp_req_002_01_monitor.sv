// PRP-REQ-002-01: an accepted send sets o_busy on the next clk_a edge
// kind=next req=REQ-002
module fv_mon_prp_req_002_01 (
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
  logic fv_trig_d1;
  initial fv_trig_d1 = 1'b0;
  always_ff @(posedge clk_a) begin
    fv_trig_d1 <= (fv_armed) && ((i_send && !o_busy));
  end
  always @* begin
    if (fv_armed && fv_trig_d1) assert(o_busy == 1'b1);
  end
endmodule
