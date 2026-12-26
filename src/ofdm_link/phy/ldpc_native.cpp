// 5G NR LDPC for one transport block at a time (TS 38.212): CRC attachment,
// segmentation into code blocks, LDPC encoding, rate matching with bit
// interleaving, and the way back to bytes.
// The LDPC encoder, the layered min-sum decoder and the CRC are OCUDU's
// (third_party/ocudu); rate matching and interleaving are here.  The GIL is
// released while computing, and each thread has its own encoder and decoder.
// Base graph, segment count and lifting size are decided in block_codec.py.
// "Block" is the caller's block (NR: transport block), "segment" a code block.

#define PY_SSIZE_T_CLEAN
#include <Python.h>

#include <algorithm>
#include <cmath>
#include <cstdint>
#include <cstring>
#include <memory>
#include <optional>
#include <stdexcept>
#include <string>
#include <vector>

#include "crc_calculator_lut_impl.h"
#include "ocudu/phy/upper/channel_coding/ldpc/ldpc_encoder_buffer.h"

#if defined(__AVX2__)
#include "ldpc_decoder_avx2.h"
#include "ldpc_encoder_avx2.h"
#elif defined(__aarch64__)
#include "ldpc_decoder_neon.h"
#include "ldpc_encoder_neon.h"
#else
#error "the LDPC module needs AVX2 (x86-64) or NEON (aarch64)"
#endif

namespace {

using ocudu::bit_buffer;
using ocudu::span;
using Llr = ocudu::log_likelihood_ratio;
static_assert(sizeof(Llr) == 1, "an OCUDU LLR is one int8");

// Soft values are int8 in steps of 0.2 (natural-log LLR), so +-120 is +-24.
constexpr float kStepsPerLlr = 5.0F;
constexpr float kLlrLimit = 120.0F;

class AllowThreads {
public:
    AllowThreads() : state_(PyEval_SaveThread()) {}
    ~AllowThreads() { PyEval_RestoreThread(state_); }
    AllowThreads(const AllowThreads&) = delete;
    AllowThreads& operator=(const AllowThreads&) = delete;

private:
    PyThreadState* state_;
};

class Buffer {
public:
    Buffer(PyObject* object, const char* name) {
        if (PyObject_GetBuffer(object, &view_, PyBUF_CONTIG_RO) != 0) {
            throw std::runtime_error(std::string(name) + " must be a contiguous buffer");
        }
    }
    ~Buffer() { PyBuffer_Release(&view_); }
    Buffer(const Buffer&) = delete;
    Buffer& operator=(const Buffer&) = delete;
    template <typename T>
    const T* data() const { return static_cast<const T*>(view_.buf); }
    template <typename T>
    size_t size() const { return static_cast<size_t>(view_.len) / sizeof(T); }

private:
    Py_buffer view_{};
};

// Sizes in bits, with the names of TS 38.212 5.2.2 and 5.3.2.  All segments of a block are alike.
struct Code {
    int block_bytes;
    int block_crc_bits;
    int segments;
    int segment_payload;  // the segment's share of the block and its CRC
    int k_info;   // K': what a segment carries, with its own CRC24B when there are several
    int graph;    // 1 or 2
    int z;        // lifting size
    int k;        // K: K' and filler
    int n;        // N: circular buffer
    // The first 2Z bits are never sent, so the filler sits at [filler_start, filler_end) of the buffer.
    int filler_start;
    int filler_end;
};

Code make_code(int block_bytes, int graph, int segments, int z) {
    if (block_bytes < 1 || (graph != 1 && graph != 2) || segments < 1) {
        throw std::runtime_error("block_bytes, base_graph or segments out of range");
    }
    if (std::none_of(ocudu::ldpc::all_lifting_sizes.begin(), ocudu::ldpc::all_lifting_sizes.end(),
                     [z](auto size) { return static_cast<int>(size) == z; })) {
        throw std::runtime_error("not a lifting size of TS 38.212");
    }
    Code c{};
    c.block_bytes = block_bytes;
    c.block_crc_bits = 8 * block_bytes > 3824 ? 24 : 16;
    c.segments = segments;
    const int block_bits = 8 * block_bytes + c.block_crc_bits;
    if (block_bits % segments != 0) {
        throw std::runtime_error("the block does not divide into equal segments");
    }
    c.segment_payload = block_bits / segments;
    c.k_info = c.segment_payload + (segments > 1 ? 24 : 0);
    c.graph = graph;
    c.z = z;
    c.k = (graph == 1 ? 22 : 10) * z;
    c.n = (graph == 1 ? 66 : 50) * z;
    c.filler_start = c.k_info - 2 * z;
    c.filler_end = c.k - 2 * z;
    if (c.k_info > c.k || c.filler_start <= 0) {
        throw std::runtime_error("the block does not fit the base graph and lifting size");
    }
    return c;
}

// Calls run(buffer position, output position, length) for the consecutive pieces of the circular
// buffer that carry e bits from the starting point of rv, skipping the filler (5.4.2.1).
template <typename Run>
void for_each_run(const Code& c, int rv, int e, Run&& run) {
    static constexpr int kStart[2][4] = {{0, 17, 33, 56}, {0, 13, 25, 43}};
    int position = kStart[c.graph - 1][rv] * c.z;
    int done = 0;
    while (done < e) {
        if (position >= c.filler_start && position < c.filler_end) position = c.filler_end;
        const int stop = position < c.filler_start ? c.filler_start : c.n;
        const int length = std::min(stop - position, e - done);
        run(position, done, length);
        done += length;
        position = (position + length) % c.n;
    }
}

struct Codec {
#if defined(__AVX2__)
    std::unique_ptr<ocudu::ldpc_encoder> encoder = std::make_unique<ocudu::ldpc_encoder_avx2>();
    std::unique_ptr<ocudu::ldpc_decoder> decoder = ocudu::create_ldpc_decoder_avx2(false, false);
#else
    std::unique_ptr<ocudu::ldpc_encoder> encoder = std::make_unique<ocudu::ldpc_encoder_neon>();
    std::unique_ptr<ocudu::ldpc_decoder> decoder = ocudu::create_ldpc_decoder_neon(false, false);
#endif
    std::vector<uint8_t> block;  // block and its CRC, one spare byte
    std::vector<uint8_t> message;
    std::vector<uint8_t> selected;
    std::vector<float> received;
    std::vector<float> sum;
    std::vector<Llr> soft;
};

Codec& thread_codec() {
    static thread_local Codec codec;
    return codec;
}

// The tables are built together, once: OCUDU keeps them in a map that is not thread safe.
struct Calculators {
    ocudu::crc_calculator_lut_impl crc16{ocudu::crc_generator_poly::CRC16};
    ocudu::crc_calculator_lut_impl crc24a{ocudu::crc_generator_poly::CRC24A};
    ocudu::crc_calculator_lut_impl crc24b{ocudu::crc_generator_poly::CRC24B};
};

Calculators& calculators() {
    static Calculators all;
    return all;
}

ocudu::crc_calculator& block_crc(const Code& c) {
    return c.block_crc_bits == 24 ? calculators().crc24a : calculators().crc16;
}

// The check that ends the decoding of a segment: its own CRC24B, or the block's when it is alone.
ocudu::crc_calculator& segment_crc(const Code& c) {
    return c.segments > 1 ? calculators().crc24b : block_crc(c);
}

// Bits [first, first + count) of source, MSB first, to the start of out; the rest of out's last byte is
// zero.  Reads one byte past the last bit.
void copy_bits_out(const uint8_t* source, int first, int count, uint8_t* out) {
    source += first / 8;
    const int shift = first % 8;
    const int bytes = (count + 7) / 8;
    for (int i = 0; i < bytes; ++i) {
        out[i] = static_cast<uint8_t>((source[i] << shift) | (source[i + 1] >> (8 - shift)));
    }
    if (count % 8 != 0) out[bytes - 1] &= static_cast<uint8_t>(0xFF << (8 - count % 8));
}

// The first count bits of source into out from bit first on; out must be zero there.  Writes one byte
// past the last bit.
void copy_bits_in(const uint8_t* source, int count, uint8_t* out, int first) {
    out += first / 8;
    const int shift = first % 8;
    const int bytes = (count + 7) / 8;
    for (int i = 0; i < bytes; ++i) {
        unsigned value = source[i];
        if (i == bytes - 1 && count % 8 != 0) value &= 0xFFU << (8 - count % 8);
        out[i] |= static_cast<uint8_t>(value >> shift);
        out[i + 1] |= static_cast<uint8_t>(value << (8 - shift));
    }
}

// E_r of 5.4.2.1 for one layer: whole symbols, the first segments one symbol shorter when uneven.
int segment_output_bits(const Code& c, int qm, int e, int segment) {
    const int symbols = e / qm;
    return qm * (symbols / c.segments + (segment >= c.segments - symbols % c.segments ? 1 : 0));
}

template <typename Configuration>
Configuration configuration_of(const Code& c) {
    Configuration configuration;
    configuration.base_graph =
        c.graph == 1 ? ocudu::ldpc_base_graph_type::BG1 : ocudu::ldpc_base_graph_type::BG2;
    configuration.lifting_size = static_cast<ocudu::ldpc::lifting_size_t>(c.z);
    return configuration;
}

// The K message bits, packed, as the view OCUDU takes.
bit_buffer message_bits(std::vector<uint8_t>& message, const Code& c) {
    message.assign(static_cast<size_t>((c.k + 7) / 8), 0);
    return bit_buffer::from_bytes(span<uint8_t>(message.data(), message.size()))
        .first(static_cast<unsigned>(c.k));
}

void encode_segment(const Code& c, int segment, int qm, int e, int rv, uint8_t* out) {
    Codec& codec = thread_codec();
    bit_buffer message = message_bits(codec.message, c);
    copy_bits_out(codec.block.data(), segment * c.segment_payload, c.segment_payload,
                  codec.message.data());
    if (c.segments > 1) {
        const auto payload = static_cast<unsigned>(c.segment_payload);
        const unsigned crc = calculators().crc24b.calculate(message.first(payload));
        for (unsigned i = 0; i < 3; ++i) {
            message.insert((crc >> (16 - 8 * i)) & 0xFFU, payload + 8 * i, 8);
        }
    }
    const ocudu::ldpc_encoder_buffer& codeword = codec.encoder->encode(
        message, configuration_of<ocudu::ldpc_encoder::configuration>(c));
    codec.selected.resize(static_cast<size_t>(e));
    uint8_t* selected = codec.selected.data();
    for_each_run(c, rv, e, [&](int position, int done, int length) {
        codeword.write_codeblock(span<uint8_t>(selected + done, static_cast<size_t>(length)),
                                 static_cast<unsigned>(position));
    });
    // Bit interleaving (5.4.2.2): written in rows of E/Qm, read by columns.
    const int columns = e / qm;
    for (int i = 0; i < columns; ++i) {
        for (int j = 0; j < qm; ++j) out[i * qm + j] = selected[j * columns + i];
    }
}

void encode_block(const Code& c, const uint8_t* block, int qm, int e, int rv, uint8_t* out) {
    std::vector<uint8_t>& with_crc = thread_codec().block;
    const size_t bytes = static_cast<size_t>(c.block_bytes);
    with_crc.assign(bytes + 4, 0);
    std::memcpy(with_crc.data(), block, bytes);
    const unsigned crc = block_crc(c).calculate_byte(span<const uint8_t>(block, bytes));
    for (int i = 0; i < c.block_crc_bits / 8; ++i) {
        with_crc[bytes + static_cast<size_t>(i)] =
            static_cast<uint8_t>(crc >> (c.block_crc_bits - 8 * (i + 1)));
    }
    for (int segment = 0; segment < c.segments; ++segment) {
        const int bits = segment_output_bits(c, qm, e, segment);
        encode_segment(c, segment, qm, bits, rv, out);
        out += bits;
    }
}

// Undoes the bit interleaving of e LLRs.  A constant Qm lets the compiler vectorize the usual orders.
template <int Qm>
void deinterleave(const float* llrs, int e, float* received) {
    const int columns = e / Qm;
    for (int j = 0; j < Qm; ++j) {
        for (int i = 0; i < columns; ++i) received[j * columns + i] = llrs[i * Qm + j];
    }
}

void deinterleave(const float* llrs, int qm, int e, float* received) {
    switch (qm) {
        case 2: return deinterleave<2>(llrs, e, received);
        case 4: return deinterleave<4>(llrs, e, received);
        case 6: return deinterleave<6>(llrs, e, received);
        default: break;
    }
    const int columns = e / qm;
    for (int i = 0; i < columns; ++i) {
        for (int j = 0; j < qm; ++j) received[j * columns + i] = llrs[i * qm + j];
    }
}

// e received LLRs -> the n soft values of a segment's circular buffer (0 = nothing received, and filler).
void recover_segment(const Code& c, const float* llrs, int qm, int e, int rv, int8_t* soft) {
    Codec& codec = thread_codec();
    codec.received.resize(static_cast<size_t>(e));
    float* received = codec.received.data();
    deinterleave(llrs, qm, e, received);
    codec.sum.assign(static_cast<size_t>(c.n), 0.0F);
    float* sum = codec.sum.data();
    for_each_run(c, rv, e, [&](int position, int done, int length) {
        float* to = sum + position;
        const float* from = received + done;
        for (int i = 0; i < length; ++i) to[i] += from[i];
    });
    for (int i = 0; i < c.n; ++i) {
        float value = sum[i] * kStepsPerLlr;
        value = value == value ? value : 0.0F;  // NaN carries no information
        value = value > kLlrLimit ? kLlrLimit : value;
        value = value < -kLlrLimit ? -kLlrLimit : value;
        soft[i] = static_cast<int8_t>(static_cast<int>(value + std::copysign(0.5F, value)));
    }
}

void recover_block(const Code& c, const float* llrs, int qm, int e, int rv, int8_t* soft) {
    for (int segment = 0; segment < c.segments; ++segment) {
        const int bits = segment_output_bits(c, qm, e, segment);
        recover_segment(c, llrs, qm, bits, rv, soft + segment * c.n);
        llrs += bits;
    }
}

// Soft values -> the bits of a segment in codec.message; the number of iterations when its CRC holds,
// nothing when it fails.
std::optional<unsigned> decode_segment(const Code& c, const int8_t* soft, int max_iterations) {
    Codec& codec = thread_codec();
    codec.soft.resize(static_cast<size_t>(c.n));
    for (int i = 0; i < c.n; ++i) codec.soft[static_cast<size_t>(i)] = soft[i];
    std::fill(codec.soft.begin() + c.filler_start, codec.soft.begin() + c.filler_end,
              Llr::infinity());
    auto configuration = configuration_of<ocudu::ldpc_decoder::configuration>(c);
    configuration.nof_filler_bits = static_cast<unsigned>(c.k - c.k_info);
    configuration.nof_crc_bits = static_cast<unsigned>(c.segments > 1 ? 24 : c.block_crc_bits);
    configuration.max_iterations = static_cast<unsigned>(max_iterations);
    bit_buffer message = message_bits(codec.message, c);
    return codec.decoder->decode(message, span<const Llr>(codec.soft.data(), codec.soft.size()),
                                 &segment_crc(c), configuration);
}

struct Decoded {
    bool ok;
    int iterations;  // of the slowest segment
};

// Soft values of all segments -> block bytes.  ok: every segment's CRC and the block's hold.
Decoded decode_block(const Code& c, const int8_t* soft, int max_iterations, uint8_t* block) {
    Codec& codec = thread_codec();
    const size_t bytes = static_cast<size_t>(c.block_bytes);
    codec.block.assign(bytes + 5, 0);
    Decoded result{true, 0};
    for (int segment = 0; segment < c.segments; ++segment) {
        const auto iterations = decode_segment(c, soft + segment * c.n, max_iterations);
        result.ok = result.ok && iterations.has_value();
        result.iterations = std::max(
            result.iterations, iterations ? static_cast<int>(*iterations) : max_iterations);
        copy_bits_in(codec.message.data(), c.segment_payload, codec.block.data(),
                     segment * c.segment_payload);
    }
    if (c.segments > 1) {
        const size_t with_crc = bytes + static_cast<size_t>(c.block_crc_bits / 8);
        result.ok = result.ok && block_crc(c).calculate_byte(
            span<const uint8_t>(codec.block.data(), with_crc)) == 0;
    }
    std::memcpy(block, codec.block.data(), bytes);
    return result;
}

// The transmitted bits of each block, checked against what the caller handed over in total.
std::vector<int> read_output_bits(PyObject* object, int qm, int rv, size_t total) {
    Buffer buffer(object, "output_bits");
    const int32_t* values = buffer.data<int32_t>();
    std::vector<int> output_bits(values, values + buffer.size<int32_t>());
    size_t sum = 0;
    for (int e : output_bits) {
        if (qm < 1 || e < 1 || e % qm != 0) {
            throw std::runtime_error("output_bits must be positive multiples of bits_per_symbol");
        }
        sum += static_cast<size_t>(e);
    }
    if (total != 0 && sum != total) {
        throw std::runtime_error("expected " + std::to_string(sum) + " LLRs, got "
                                 + std::to_string(total));
    }
    if (rv < 0 || rv > 3) throw std::runtime_error("rv must be 0, 1, 2 or 3");
    return output_bits;
}

void check_iterations(int max_iterations) {
    if (max_iterations < 1) throw std::runtime_error("max_iterations must be positive");
}

PyObject* to_bytes(const uint8_t* data, size_t size) {
    return PyBytes_FromStringAndSize(reinterpret_cast<const char*>(data),
                                     static_cast<Py_ssize_t>(size));
}

PyObject* raise(const std::exception& error) {
    if (!PyErr_Occurred()) PyErr_SetString(PyExc_ValueError, error.what());
    return nullptr;
}

// encode(blocks, block_bytes, base_graph, segments, lifting_size, bits_per_symbol, output_bits, rv)
//   -> one byte per bit, the blocks one after another
PyObject* native_encode(PyObject*, PyObject* args) {
    PyObject* blocks_object = nullptr;
    PyObject* output_bits_object = nullptr;
    int block_bytes = 0, graph = 0, segments = 0, z = 0, qm = 0, rv = 0;
    if (!PyArg_ParseTuple(args, "OiiiiiOi", &blocks_object, &block_bytes, &graph, &segments, &z,
                          &qm, &output_bits_object, &rv)) {
        return nullptr;
    }
    try {
        const Code code = make_code(block_bytes, graph, segments, z);
        const std::vector<int> output_bits = read_output_bits(output_bits_object, qm, rv, 0);
        Buffer blocks(blocks_object, "blocks");
        if (blocks.size<uint8_t>() != output_bits.size() * static_cast<size_t>(block_bytes)) {
            throw std::runtime_error("blocks do not match the plan");
        }
        size_t total = 0;
        for (int e : output_bits) total += static_cast<size_t>(e);
        std::vector<uint8_t> bits(total);
        {
            AllowThreads unlocked;
            const uint8_t* block = blocks.data<uint8_t>();
            uint8_t* out = bits.data();
            for (int e : output_bits) {
                encode_block(code, block, qm, e, rv, out);
                block += block_bytes;
                out += e;
            }
        }
        return to_bytes(bits.data(), bits.size());
    } catch (const std::exception& error) {
        return raise(error);
    }
}

// decode(llrs, block_bytes, base_graph, segments, lifting_size, bits_per_symbol, output_bits, rv,
//        max_iterations) -> [(ok, bytes, iterations, soft values)] for each block
PyObject* native_decode(PyObject*, PyObject* args) {
    PyObject* llrs_object = nullptr;
    PyObject* output_bits_object = nullptr;
    int block_bytes = 0, graph = 0, segments = 0, z = 0, qm = 0, rv = 0, max_iterations = 0;
    if (!PyArg_ParseTuple(args, "OiiiiiOii", &llrs_object, &block_bytes, &graph, &segments, &z,
                          &qm, &output_bits_object, &rv, &max_iterations)) {
        return nullptr;
    }
    try {
        const Code code = make_code(block_bytes, graph, segments, z);
        check_iterations(max_iterations);
        Buffer llrs(llrs_object, "llrs");
        if (llrs.size<float>() == 0) throw std::runtime_error("llrs is empty");
        const std::vector<int> output_bits =
            read_output_bits(output_bits_object, qm, rv, llrs.size<float>());
        const size_t count = output_bits.size();
        const size_t n = static_cast<size_t>(code.segments * code.n);
        std::vector<uint8_t> blocks(count * static_cast<size_t>(block_bytes));
        std::vector<int8_t> soft(count * n);
        std::vector<Decoded> decoded(count);
        {
            AllowThreads unlocked;
            const float* received = llrs.data<float>();
            for (size_t b = 0; b < count; ++b) {
                recover_block(code, received, qm, output_bits[b], rv, &soft[b * n]);
                decoded[b] = decode_block(code, &soft[b * n], max_iterations,
                                          &blocks[b * static_cast<size_t>(block_bytes)]);
                received += output_bits[b];
            }
        }
        PyObject* results = PyList_New(static_cast<Py_ssize_t>(count));
        if (results == nullptr) return nullptr;
        for (size_t b = 0; b < count; ++b) {
            const bool ok = decoded[b].ok;
            PyObject* result = Py_BuildValue(
                "(NNiN)", PyBool_FromLong(ok),
                to_bytes(&blocks[b * static_cast<size_t>(block_bytes)],
                         static_cast<size_t>(block_bytes)),
                decoded[b].iterations,
                ok ? Py_NewRef(Py_None)
                   : to_bytes(reinterpret_cast<const uint8_t*>(&soft[b * n]), n));
            if (result == nullptr) {
                Py_DECREF(results);
                return nullptr;
            }
            PyList_SET_ITEM(results, static_cast<Py_ssize_t>(b), result);
        }
        return results;
    } catch (const std::exception& error) {
        return raise(error);
    }
}

// decode_soft(soft values, block_bytes, base_graph, segments, lifting_size, max_iterations)
//   -> (ok, bytes, iterations)
PyObject* native_decode_soft(PyObject*, PyObject* args) {
    PyObject* soft_object = nullptr;
    int block_bytes = 0, graph = 0, segments = 0, z = 0, max_iterations = 0;
    if (!PyArg_ParseTuple(args, "Oiiiii", &soft_object, &block_bytes, &graph, &segments, &z,
                          &max_iterations)) {
        return nullptr;
    }
    try {
        const Code code = make_code(block_bytes, graph, segments, z);
        check_iterations(max_iterations);
        Buffer soft(soft_object, "soft values");
        if (soft.size<int8_t>() != static_cast<size_t>(code.segments * code.n)) {
            throw std::runtime_error("the soft values belong to another block size or base graph");
        }
        std::vector<uint8_t> block(static_cast<size_t>(block_bytes));
        Decoded decoded{};
        {
            AllowThreads unlocked;
            decoded = decode_block(code, soft.data<int8_t>(), max_iterations, block.data());
        }
        return Py_BuildValue("(NNi)", PyBool_FromLong(decoded.ok),
                             to_bytes(block.data(), block.size()), decoded.iterations);
    } catch (const std::exception& error) {
        return raise(error);
    }
}

PyMethodDef methods[] = {
    {"encode", native_encode, METH_VARARGS, "CRC, LDPC encoding, rate matching, interleaving."},
    {"decode", native_decode, METH_VARARGS, "Rate recovery and LDPC decoding of whole blocks."},
    {"decode_soft", native_decode_soft, METH_VARARGS, "LDPC decoding of (combined) soft values."},
    {nullptr, nullptr, 0, nullptr},
};

PyModuleDef module = {
    PyModuleDef_HEAD_INIT,
    "_ldpc_native",
    "5G NR LDPC transport blocks (TS 38.212) on OCUDU's encoder and decoder.",
    -1,
    methods,
    nullptr,
    nullptr,
    nullptr,
    nullptr,
};

}  // namespace

PyMODINIT_FUNC PyInit__ldpc_native() {
    return PyModule_Create(&module);
}
