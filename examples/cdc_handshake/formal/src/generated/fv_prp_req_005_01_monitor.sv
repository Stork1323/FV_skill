// PRP-REQ-005-01: o_valid pulses within 3 to 5 clk_b edges after a send is accepted
// kind=response (cross-domain clk_a -> clk_b) req=REQ-005
module fv_mon_prp_req_005_01 (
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
  input logic fv_pick
);
  wire fv_src_rst = (!rst_a_n);
  wire fv_dst_rst = (rst_b);
  wire fv_armed = fv_start && !fv_src_rst && !fv_dst_rst;
  wire fv_cancel_now = fv_src_rst || fv_dst_rst;
  // source domain: latch the oracle-chosen attempt
  logic fv_x_lat;
  initial fv_x_lat = 1'b0;
  logic fv_x_scancel;
  initial fv_x_scancel = 1'b0;
  always_ff @(posedge clk_a) begin
    if (!fv_x_lat && fv_pick && fv_armed && (i_send && !o_busy)) fv_x_lat <= 1'b1;
    if (fv_x_lat && fv_cancel_now) fv_x_scancel <= 1'b1;
  end
  // destination domain: count edges strictly after the attempt
  logic [7:0] fv_x_n;
  initial fv_x_n = 8'd0;
  logic fv_x_done;
  initial fv_x_done = 1'b0;
  logic fv_x_fail;
  initial fv_x_fail = 1'b0;
  always_ff @(posedge clk_b) begin
    if (fv_x_lat && !fv_x_done) begin
      if (fv_cancel_now || fv_x_scancel) begin
        fv_x_done <= 1'b1;
      end else begin
        fv_x_n <= fv_x_n + 8'd1;
        if ((fv_x_n + 8'd1) >= 8'd3 && (o_valid)) begin
          fv_x_done <= 1'b1;
        end else if ((fv_x_n + 8'd1) >= 8'd5) begin
          fv_x_fail <= 1'b1;
          fv_x_done <= 1'b1;
        end
      end
    end
  end
  always @* begin
    if (fv_start) assert(!fv_x_fail);
  end
endmodule
