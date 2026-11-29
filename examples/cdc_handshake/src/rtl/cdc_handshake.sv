// Toggle-handshake data transfer between two asynchronous clock domains.
// Domain A (clk_a, async active-low rst_a_n) sends; domain B (clk_b, sync
// active-high rst_b) receives through a two-flop synchronizer and returns an
// acknowledge toggle through a second two-flop synchronizer.
module cdc_handshake #(
  parameter int W = 4
) (
  input  logic         clk_a,
  input  logic         rst_a_n,
  input  logic         clk_b,
  input  logic         rst_b,
  input  logic         i_send,
  input  logic [W-1:0] i_data,
  output logic         o_busy,
  output logic         o_valid,
  output logic [W-1:0] o_data
);
  logic         req_tog;
  logic         busy;
  logic [W-1:0] data_hold;
  logic         ack_s1, ack_s2, ack_s3;
  logic         req_s1, req_s2, req_s3;
  logic         ack_tog;
  logic         valid;
  logic [W-1:0] data_b;

  // Domain A: accept a send when idle, hold the data, wait for the acknowledge.
  always_ff @(posedge clk_a or negedge rst_a_n) begin
    if (!rst_a_n) begin
      req_tog   <= 1'b0;
      busy      <= 1'b0;
      data_hold <= '0;
      ack_s1    <= 1'b0;
      ack_s2    <= 1'b0;
      ack_s3    <= 1'b0;
    end else begin
      ack_s1 <= ack_tog;
      ack_s2 <= ack_s1;
      ack_s3 <= ack_s2;
      if (!busy && i_send) begin
        req_tog   <= ~req_tog;
        data_hold <= i_data;
        busy      <= 1'b1;
      end else if (busy && (ack_s2 != ack_s3)) begin
        busy <= 1'b0;
      end
    end
  end

  // Domain B: synchronize the request toggle, capture the data, acknowledge.
  always_ff @(posedge clk_b) begin
    if (rst_b) begin
      req_s1  <= 1'b0;
      req_s2  <= 1'b0;
      req_s3  <= 1'b0;
      ack_tog <= 1'b0;
      valid   <= 1'b0;
      data_b  <= '0;
    end else begin
      req_s1 <= req_tog;
      req_s2 <= req_s1;
      req_s3 <= req_s2;
      valid  <= (req_s2 != req_s3);
      if (req_s2 != req_s3) begin
        data_b  <= data_hold;
        ack_tog <= ~ack_tog;
      end
    end
  end

  assign o_busy  = busy;
  assign o_valid = valid;
  assign o_data  = data_b;
endmodule
