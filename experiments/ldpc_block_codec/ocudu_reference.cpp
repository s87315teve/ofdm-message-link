// One transport block through OCUDU alone, for vectors.py: its own choice of base graph, its segmenter (CRCs, segments,
// lifting size, filler, E_r), its portable encoder and its rate matcher.  Built from a full OCUDU checkout, not from
// third_party/.
#include "../crc_calculator_lut_impl.h"
#include "ldpc_encoder_generic.h"
#include "ldpc_rate_matcher_impl.h"
#include "ldpc_segmenter_tx_impl.h"
#include <memory>
#include <vector>

using namespace ocudu;

// base_graph 0: OCUDU chooses it from the rate.  Writes output_bits bytes of 0/1 and returns
// 10 x segments + the base graph used.
extern "C" int reference_encode(const uint8_t* block, int block_bytes, int base_graph, float rate, int bits_per_symbol,
                                int output_bits, int rv, uint8_t* bits)
{
  segmenter_config config;
  config.transport_block_size = units::bytes(unsigned(block_bytes));
  config.base_graph           = base_graph == 0 ? get_ldpc_base_graph(rate, config.transport_block_size.to_bits())
                                                : static_cast<ldpc_base_graph_type>(base_graph);
  config.rv                   = unsigned(rv);
  config.mod                  = static_cast<modulation_scheme>(bits_per_symbol);
  config.nof_layers           = 1;
  config.nof_ch_symbols       = unsigned(output_bits / bits_per_symbol);

  ldpc_segmenter_tx_impl::sch_crc crc;
  crc.crc16  = std::make_unique<crc_calculator_lut_impl>(crc_generator_poly::CRC16);
  crc.crc24A = std::make_unique<crc_calculator_lut_impl>(crc_generator_poly::CRC24A);
  crc.crc24B = std::make_unique<crc_calculator_lut_impl>(crc_generator_poly::CRC24B);
  ldpc_segmenter_tx_impl        segmenter(crc);
  const ldpc_segmenter_buffer&  segments = static_cast<ldpc_segmenter_tx&>(segmenter).new_transmission(config);
  std::unique_ptr<ldpc_encoder> encoder  = std::make_unique<ldpc_encoder_generic>();
  auto                          matcher  = std::make_unique<ldpc_rate_matcher_impl>();

  const unsigned k = segments.get_segment_length().value();
  for (unsigned i_segment = 0; i_segment != segments.get_nof_codeblocks(); ++i_segment) {
    std::vector<uint8_t> message((k + 7) / 8, 0);
    bit_buffer           in = bit_buffer::from_bytes(message).first(k);
    segments.read_codeblock(in, span<const uint8_t>(block, size_t(block_bytes)), i_segment);

    const codeblock_metadata    metadata = segments.get_cb_metadata(i_segment);
    ldpc_encoder::configuration configuration;
    configuration.base_graph   = metadata.tb_common.base_graph;
    configuration.lifting_size = metadata.tb_common.lifting_size;

    const unsigned       e = segments.get_rm_length(i_segment);
    std::vector<uint8_t> packed((e + 7) / 8, 0);
    bit_buffer           out = bit_buffer::from_bytes(packed).first(e);
    matcher->rate_match(out, encoder->encode(in, configuration), metadata);
    for (unsigned i = 0; i != e; ++i) {
      *bits++ = (packed[i / 8] >> (7 - i % 8)) & 1U;
    }
  }
  return int(10 * segments.get_nof_codeblocks()) + static_cast<int>(config.base_graph);
}
