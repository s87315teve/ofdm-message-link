// One code block through OCUDU alone, for vectors.py: its own choice of CRC, base graph, lifting size and
// filler, its portable encoder and its rate matcher.  Built from a full OCUDU checkout, not from third_party/.
#include "ldpc_encoder_generic.h"
#include "ldpc_rate_matcher_impl.h"
#include "../crc_calculator_lut_impl.h"
#include "ocudu/ran/sch/sch_segmentation.h"
#include <cstring>
#include <memory>
#include <vector>

using namespace ocudu;

// base_graph 0: OCUDU chooses it from the rate.  Writes output_bits bytes of 0/1 and returns the base graph used,
// or 0 when OCUDU would cut the block into several code blocks.
extern "C" int reference_encode(const uint8_t* block, int block_bytes, int base_graph, float rate, int bits_per_symbol,
                                int output_bits, int rv, uint8_t* bits)
{
  const units::bits          tbs(8U * unsigned(block_bytes));
  const ldpc_base_graph_type graph =
      base_graph == 0 ? get_ldpc_base_graph(rate, tbs) : static_cast<ldpc_base_graph_type>(base_graph);
  if (compute_nof_codeblocks(tbs, graph) != 1) {
    return 0;
  }
  const unsigned crc_bits     = compute_tb_crc_size(tbs).value();
  const unsigned lifting_size = compute_lifting_size(tbs, graph, 1);
  const unsigned k            = compute_codeblock_size(graph, lifting_size).value();

  std::vector<uint8_t> message((k + 7) / 8, 0);
  std::memcpy(message.data(), block, size_t(block_bytes));
  crc_calculator_lut_impl crc(crc_bits == 24 ? crc_generator_poly::CRC24A : crc_generator_poly::CRC16);
  const unsigned          checksum = crc.calculate_byte(span<const uint8_t>(block, size_t(block_bytes)));
  for (unsigned i = 0; i != crc_bits / 8; ++i) {
    message[size_t(block_bytes) + i] = uint8_t(checksum >> (crc_bits - 8 * (i + 1)));
  }

  codeblock_metadata metadata;
  metadata.tb_common.base_graph         = graph;
  metadata.tb_common.lifting_size       = static_cast<ldpc::lifting_size_t>(lifting_size);
  metadata.tb_common.rv                 = unsigned(rv);
  metadata.tb_common.mod                = static_cast<modulation_scheme>(bits_per_symbol);
  metadata.cb_specific.full_length      = ldpc::compute_full_codeblock_size(graph, units::bits(k)).value();
  metadata.cb_specific.rm_length        = unsigned(output_bits);
  metadata.cb_specific.nof_filler_bits  = k - tbs.value() - crc_bits;
  metadata.cb_specific.nof_crc_bits     = crc_bits;

  ldpc_encoder::configuration configuration;
  configuration.base_graph   = graph;
  configuration.lifting_size = metadata.tb_common.lifting_size;
  auto                 encoder = std::make_unique<ldpc_encoder_generic>();
  auto                 matcher = std::make_unique<ldpc_rate_matcher_impl>();
  std::vector<uint8_t> packed((size_t(output_bits) + 7) / 8, 0);
  bit_buffer           out = bit_buffer::from_bytes(packed).first(unsigned(output_bits));
  const bit_buffer     in  = bit_buffer::from_bytes(message).first(k);
  matcher->rate_match(out, static_cast<ldpc_encoder&>(*encoder).encode(in, configuration), metadata);
  for (int i = 0; i != output_bits; ++i) {
    bits[i] = (packed[size_t(i) / 8] >> (7 - i % 8)) & 1U;
  }
  return static_cast<int>(graph);
}
