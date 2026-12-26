// Native scan for the long preamble (sync_long.py): both detector stages over
// one stretch of samples, with the GIL released.
//
// Stage 1 correlates every offset with the 64-sample base and adds the energy
// of 13 correlations, 64 samples apart.  The correlation is by overlap-save:
// 512-point FFTs that each give 449 offsets, four of them at a time in the
// four lanes of a 16-byte vector.  Stage 2 (the 13 correlations, signs
// removed, on a 51-point frequency grid) runs only where stage 1 passed, which
// is a handful of offsets per second in noise.  A tone at the worst frequency
// comes within 0.1 dB of its threshold at every offset, so stage 2 is held to the
// strongest 32 of any 512 offsets and the cost has a ceiling.
//
// The vectors are GCC / Clang vector extensions, which the compiler turns into
// SSE2 on x86-64 and NEON on aarch64: no ISA flag and no intrinsics.  The
// reference is sync_long._scan_reference; single precision here, double there.

#define PY_SSIZE_T_CLEAN
#include <Python.h>

#include <algorithm>
#include <cmath>
#include <cstring>
#include <stdexcept>
#include <string>
#include <utility>
#include <vector>

namespace {

constexpr double kPi = 3.14159265358979323846;
constexpr int kFft = 512;
constexpr int kBase = 64;                    // samples of one preamble segment
constexpr int kStep = kFft - kBase + 1;      // offsets one FFT gives
constexpr int kSegments = 13;
constexpr int kPreamble = kBase * kSegments;
constexpr int kLanes = 4;
constexpr int kTurnGrid = 128;               // stage 2: turns per segment in 1/128 ...
constexpr int kTurns = 26;                   // ... from -25/128 to 25/128
constexpr int kTurnsPadded = 28;             // whole vectors
constexpr long kSpan = 512;
constexpr size_t kPerSpan = 32;
constexpr int kTwiddles = 128 + 32 + 8 + 2;  // of the radix-4 stages 512, 128, 32, 8

typedef float V4 __attribute__((vector_size(16)));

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
        held_ = true;
    }
    ~Buffer() {
        if (held_) PyBuffer_Release(&view_);
    }
    Buffer(const Buffer&) = delete;
    Buffer& operator=(const Buffer&) = delete;
    const void* data() const { return view_.buf; }
    size_t bytes() const { return static_cast<size_t>(view_.len); }

private:
    Py_buffer view_{};
    bool held_ = false;
};

// ---------------------------------------------------------------------------
// 512-point FFT: four radix-4 stages and one radix-2.  The forward transform
// leaves the bins in digit-reversed order and the inverse takes them so; a
// product of two spectra does not care.

template <typename T>
struct Twiddles {
    T w[kTwiddles][6];  // re, im of w^k, w^2k, w^3k
    Twiddles() {
        int at = 0;
        for (int size = kFft; size >= 8; size /= 4) {
            for (int k = 0; k < size / 4; ++k, ++at) {
                for (int m = 1; m <= 3; ++m) {
                    const double angle = -2.0 * kPi * m * k / size;
                    w[at][2 * m - 2] = static_cast<T>(std::cos(angle));
                    w[at][2 * m - 1] = static_cast<T>(std::sin(angle));
                }
            }
        }
    }
};

template <typename T>
const Twiddles<T>& twiddles() {
    static const Twiddles<T> table;
    return table;
}

// V is one value (T) or a vector of them, one transform per lane.
template <typename V, typename T>
void forward(V* re, V* im) {
    const T(*w)[6] = twiddles<T>().w;
    for (int size = kFft; size >= 8; size /= 4) {
        const int q = size / 4;
        for (int k = 0; k < q; ++k, ++w) {
            const T w1r = (*w)[0], w1i = (*w)[1], w2r = (*w)[2];
            const T w2i = (*w)[3], w3r = (*w)[4], w3i = (*w)[5];
            for (int a = k; a < kFft; a += size) {
                const int b = a + q, c = b + q, d = c + q;
                const V t0r = re[a] + re[c], t0i = im[a] + im[c];
                const V t1r = re[a] - re[c], t1i = im[a] - im[c];
                const V t2r = re[b] + re[d], t2i = im[b] + im[d];
                const V t3r = im[b] - im[d], t3i = re[d] - re[b];  // -j (b - d)
                const V y1r = t1r + t3r, y1i = t1i + t3i;
                const V y2r = t0r - t2r, y2i = t0i - t2i;
                const V y3r = t1r - t3r, y3i = t1i - t3i;
                re[a] = t0r + t2r;
                im[a] = t0i + t2i;
                re[b] = y1r * w1r - y1i * w1i;
                im[b] = y1r * w1i + y1i * w1r;
                re[c] = y2r * w2r - y2i * w2i;
                im[c] = y2r * w2i + y2i * w2r;
                re[d] = y3r * w3r - y3i * w3i;
                im[d] = y3r * w3i + y3i * w3r;
            }
        }
    }
    for (int a = 0; a < kFft; a += 2) {
        const V sr = re[a] + re[a + 1], si = im[a] + im[a + 1];
        const V dr = re[a] - re[a + 1], di = im[a] - im[a + 1];
        re[a] = sr;
        im[a] = si;
        re[a + 1] = dr;
        im[a + 1] = di;
    }
}

// The forward transform's stages undone in reverse; kFft times the input.
template <typename V, typename T>
void inverse(V* re, V* im) {
    for (int a = 0; a < kFft; a += 2) {
        const V sr = re[a] + re[a + 1], si = im[a] + im[a + 1];
        const V dr = re[a] - re[a + 1], di = im[a] - im[a + 1];
        re[a] = sr;
        im[a] = si;
        re[a + 1] = dr;
        im[a + 1] = di;
    }
    const T(*stage)[6] = twiddles<T>().w + kTwiddles;
    for (int size = 8; size <= kFft; size *= 4) {
        const int q = size / 4;
        stage -= q;
        for (int k = 0; k < q; ++k) {
            const T w1r = stage[k][0], w1i = stage[k][1], w2r = stage[k][2];
            const T w2i = stage[k][3], w3r = stage[k][4], w3i = stage[k][5];
            for (int a = k; a < kFft; a += size) {
                const int b = a + q, c = b + q, d = c + q;
                const V y1r = re[b] * w1r + im[b] * w1i, y1i = im[b] * w1r - re[b] * w1i;
                const V y2r = re[c] * w2r + im[c] * w2i, y2i = im[c] * w2r - re[c] * w2i;
                const V y3r = re[d] * w3r + im[d] * w3i, y3i = im[d] * w3r - re[d] * w3i;
                const V s0r = re[a] + y2r, s0i = im[a] + y2i;
                const V s1r = re[a] - y2r, s1i = im[a] - y2i;
                const V s2r = y1r + y3r, s2i = y1i + y3i;
                const V s3r = y3i - y1i, s3i = y1r - y3r;  // j (y1 - y3)
                re[a] = s0r + s2r;
                im[a] = s0i + s2i;
                re[b] = s1r + s3r;
                im[b] = s1i + s3i;
                re[c] = s0r - s2r;
                im[c] = s0i - s2i;
                re[d] = s1r - s3r;
                im[d] = s1i - s3i;
            }
        }
    }
}

// ---------------------------------------------------------------------------
// stage 1

struct Scratch {
    V4 re[kFft], im[kFft];
    std::vector<float> corr_re, corr_im, energy, power, two, four, first;
};

// corr[d] = sum over n of x[d + n] conj(base[n]), for 0 <= d < count; count + 63
// samples are read.  ``spectrum`` is prepare()'s.
void correlate(const float* x, long count, const float* spectrum, Scratch& s) {
    const long samples = count + kBase - 1;
    for (long begin = 0; begin < count; begin += kLanes * kStep) {
        const bool whole = begin + (kLanes - 1) * kStep + kFft <= samples;
        for (int lane = 0; lane < kLanes; ++lane) {
            const long from = begin + static_cast<long>(lane) * kStep;
            const long have = whole ? kFft : std::max(0L, std::min<long>(kFft, samples - from));
            for (long i = 0; i < have; ++i) {
                s.re[i][lane] = x[2 * (from + i)];
                s.im[i][lane] = x[2 * (from + i) + 1];
            }
            for (long i = have; i < kFft; ++i) {
                s.re[i][lane] = 0.0F;
                s.im[i][lane] = 0.0F;
            }
        }
        forward<V4, float>(s.re, s.im);
        for (int i = 0; i < kFft; ++i) {
            const float br = spectrum[2 * i], bi = spectrum[2 * i + 1];
            const V4 xr = s.re[i], xi = s.im[i];
            s.re[i] = xr * br - xi * bi;
            s.im[i] = xr * bi + xi * br;
        }
        inverse<V4, float>(s.re, s.im);
        for (int lane = 0; lane < kLanes; ++lane) {
            const long to = begin + static_cast<long>(lane) * kStep;
            if (to >= count) break;
            const long have = std::min<long>(kStep, count - to);
            float* out_re = s.corr_re.data() + to;
            float* out_im = s.corr_im.data() + to;
            for (long i = 0; i < have; ++i) {
                out_re[i] = s.re[i][lane];
                out_im[i] = s.im[i][lane];
            }
        }
    }
}

// out[d] = v[d] + v[d + 64] + ... + v[d + 12 * 64], for 0 <= d < count.  By
// doubling, not a running sum: nothing is left over after a loud burst.
void thirteen(const std::vector<float>& values, long count, Scratch& s, std::vector<float>& out) {
    const long pairs = count + 10 * kBase, fours = count + 8 * kBase;
    s.two.resize(static_cast<size_t>(pairs));
    s.four.resize(static_cast<size_t>(fours));
    out.resize(static_cast<size_t>(count));
    const float* v = values.data();
    float* two = s.two.data();
    float* four = s.four.data();
    float* sum = out.data();
    for (long d = 0; d < pairs; ++d) two[d] = v[d] + v[d + kBase];
    for (long d = 0; d < fours; ++d) four[d] = two[d] + two[d + 2 * kBase];
    for (long d = 0; d < count; ++d) {
        sum[d] = four[d] + four[d + 4 * kBase] + four[d + 8 * kBase] + v[d + 12 * kBase];
    }
}

// ---------------------------------------------------------------------------
// stage 2

struct Turns {
    float cosine[kSegments][kTurnsPadded];
    float sine[kSegments][kTurnsPadded];
    Turns() {
        for (int i = 0; i < kSegments; ++i) {
            for (int k = 0; k < kTurnsPadded; ++k) {
                const double angle = 2.0 * kPi * i * k / kTurnGrid;
                cosine[i][k] = static_cast<float>(std::cos(angle));
                sine[i][k] = static_cast<float>(std::sin(angle));
            }
        }
    }
};

const Turns& turns() {
    static const Turns table;
    return table;
}

struct Hit {
    long at;
    double value;
    double turn;  // cycles per segment, which is subcarrier spacings
};

Hit second_stage(const Scratch& s, long at, double power, const float* cover) {
    const Turns& table = turns();
    float re[kSegments], im[kSegments];
    float rc[kTurnsPadded] = {}, rs[kTurnsPadded] = {}, ic[kTurnsPadded] = {}, is[kTurnsPadded] = {};
    for (int i = 0; i < kSegments; ++i) {
        re[i] = s.corr_re[static_cast<size_t>(at + i * kBase)] * cover[i];
        im[i] = s.corr_im[static_cast<size_t>(at + i * kBase)] * cover[i];
        for (int k = 0; k < kTurnsPadded; ++k) {
            rc[k] += re[i] * table.cosine[i][k];
            rs[k] += re[i] * table.sine[i][k];
            ic[k] += im[i] * table.cosine[i][k];
            is[k] += im[i] * table.sine[i][k];
        }
    }
    int best = 0;
    float most = -1.0F;
    for (int k = 0; k < kTurns; ++k) {
        const float up_r = rc[k] + is[k], up_i = ic[k] - rs[k];      // +k / 128 per segment
        const float down_r = rc[k] - is[k], down_i = ic[k] + rs[k];  // -k / 128
        const float up = up_r * up_r + up_i * up_i;
        const float down = down_r * down_r + down_i * down_i;
        if (up > most) {
            most = up;
            best = k;
        }
        if (down > most) {
            most = down;
            best = -k;
        }
    }
    // The rest of the turn from the phase between correlations four segments apart.
    const double turn = static_cast<double>(best) / kTurnGrid;
    double sum_r = 0.0, sum_i = 0.0;
    for (int i = 0; i + 4 < kSegments; ++i) {
        const double ar = re[i], ai = im[i], br = re[i + 4], bi = im[i + 4];
        sum_r += br * ar + bi * ai;
        sum_i += bi * ar - br * ai;
    }
    const double back = -2.0 * kPi * turn * 4.0;
    const double c = std::cos(back), d = std::sin(back);
    const double rest = std::atan2(sum_i * c + sum_r * d, sum_r * c - sum_i * d);
    return {at, static_cast<double>(most) / kSegments / power, turn + rest / 4.0 / (2.0 * kPi)};
}

struct Scan {
    std::vector<Hit> hits;
    long passed = 0;
    double rejected = 0.0;
};

Scan scan(const float* x, long samples, const float* spectrum, const float* cover,
          double first_threshold, double second_threshold, double minimum_power) {
    Scan result;
    const long offsets = samples - kPreamble + 1;
    if (offsets <= 0) return result;
    const long count = samples - kBase + 1;  // correlations; offsets + 12 * 64
    thread_local Scratch s;
    s.corr_re.resize(static_cast<size_t>(count));
    s.corr_im.resize(static_cast<size_t>(count));
    s.energy.resize(static_cast<size_t>(count));
    correlate(x, count, spectrum, s);
    {
        const float* re = s.corr_re.data();
        const float* im = s.corr_im.data();
        float* energy = s.energy.data();
        for (long d = 0; d < count; ++d) energy[d] = re[d] * re[d] + im[d] * im[d];
    }
    thirteen(s.energy, offsets, s, s.first);

    // Energy of the 832 samples from every offset: 64 by doubling, then 13 of those.
    s.power.resize(static_cast<size_t>(samples));
    {
        float* power = s.power.data();
        for (long d = 0; d < samples; ++d) power[d] = x[2 * d] * x[2 * d] + x[2 * d + 1] * x[2 * d + 1];
        long left = samples;
        for (long width = 1; width < kBase; width *= 2) {
            left -= width;
            for (long d = 0; d < left; ++d) power[d] = power[d] + power[d + width];
        }
    }
    thirteen(s.power, offsets, s, s.energy);

    const float* first = s.first.data();
    const float* power = s.energy.data();
    const float limit = static_cast<float>(first_threshold / kPreamble);
    // Also keeps the rounding of a loud neighbour out of windows of exact zeros.
    const float floor = static_cast<float>(minimum_power * kPreamble);
    std::vector<std::pair<float, long>> picked;  // minus the stage-1 metric, offset
    for (long begin = 0; begin < offsets; begin += kSpan) {
        const long end = std::min(begin + kSpan, offsets);
        int any = 0;
        for (long d = begin; d < end; ++d) any |= static_cast<int>(first[d] > limit * power[d]);
        if (!any) continue;
        picked.clear();
        for (long d = begin; d < end; ++d) {
            if (!(first[d] > limit * power[d]) || power[d] < floor) continue;
            picked.emplace_back(-first[d] / power[d], d);
        }
        result.passed += static_cast<long>(picked.size());
        if (picked.size() > kPerSpan) {
            std::nth_element(picked.begin(), picked.begin() + kPerSpan, picked.end());
            picked.resize(kPerSpan);
        }
        for (const auto& entry : picked) {
            const long d = entry.second;
            const Hit hit = second_stage(s, d, power[d], cover);
            if (hit.value >= second_threshold) {
                result.hits.push_back(hit);
            } else {
                result.rejected = std::max(result.rejected, hit.value);
            }
        }
    }
    std::sort(result.hits.begin(), result.hits.end(),
              [](const Hit& a, const Hit& b) { return a.at < b.at; });
    return result;
}

// ---------------------------------------------------------------------------
// Python glue

const float* read_floats(const Buffer& buffer, size_t count, const char* name) {
    if (buffer.bytes() != count * sizeof(float)) {
        throw std::runtime_error(std::string(name) + " has the wrong length");
    }
    return static_cast<const float*>(buffer.data());
}

// prepare(base) -> bytes: conj(FFT(base)) for scan(), scaled so that the
// correlation is with a base of unit energy.  base: 64 complex64.
PyObject* native_prepare(PyObject*, PyObject* argument) {
    try {
        Buffer buffer(argument, "base");
        const float* base = read_floats(buffer, 2 * kBase, "base");
        std::vector<double> re(kFft, 0.0), im(kFft, 0.0);
        double energy = 0.0;
        for (int i = 0; i < kBase; ++i) {
            re[static_cast<size_t>(i)] = base[2 * i];
            im[static_cast<size_t>(i)] = base[2 * i + 1];
            energy += re[static_cast<size_t>(i)] * re[static_cast<size_t>(i)]
                + im[static_cast<size_t>(i)] * im[static_cast<size_t>(i)];
        }
        if (!(energy > 0.0)) throw std::runtime_error("base must not be zero");
        forward<double, double>(re.data(), im.data());
        const double scale = 1.0 / (kFft * std::sqrt(energy));
        std::vector<float> spectrum(2 * kFft);
        for (size_t i = 0; i < kFft; ++i) {
            spectrum[2 * i] = static_cast<float>(re[i] * scale);
            spectrum[2 * i + 1] = static_cast<float>(-im[i] * scale);
        }
        return PyBytes_FromStringAndSize(reinterpret_cast<const char*>(spectrum.data()),
                                         static_cast<Py_ssize_t>(spectrum.size() * sizeof(float)));
    } catch (const std::exception& error) {
        if (!PyErr_Occurred()) PyErr_SetString(PyExc_ValueError, error.what());
        return nullptr;
    }
}

// scan(samples, spectrum, cover, first_threshold, second_threshold, minimum_power)
//     -> ([(offset, metric, turn), ...], stage-1 passes, highest rejected metric)
//
// samples: complex64; cover: 13 float32 signs; the hits by offset.
PyObject* native_scan(PyObject*, PyObject* args) {
    PyObject *samples_object, *spectrum_object, *cover_object;
    double first_threshold, second_threshold, minimum_power;
    if (!PyArg_ParseTuple(args, "OOOddd", &samples_object, &spectrum_object, &cover_object,
                          &first_threshold, &second_threshold, &minimum_power)) {
        return nullptr;
    }
    try {
        Buffer samples(samples_object, "samples");
        if (samples.bytes() % (2 * sizeof(float)) != 0) {
            throw std::runtime_error("samples must be complex64");
        }
        Buffer spectrum_buffer(spectrum_object, "spectrum");
        Buffer cover_buffer(cover_object, "cover");
        const float* spectrum = read_floats(spectrum_buffer, 2 * kFft, "spectrum");
        const float* cover = read_floats(cover_buffer, kSegments, "cover");
        Scan found;
        {
            AllowThreads unlocked;
            found = scan(static_cast<const float*>(samples.data()),
                         static_cast<long>(samples.bytes() / (2 * sizeof(float))), spectrum, cover,
                         first_threshold, second_threshold, minimum_power);
        }
        PyObject* hits = PyList_New(static_cast<Py_ssize_t>(found.hits.size()));
        if (hits == nullptr) return nullptr;
        for (size_t i = 0; i < found.hits.size(); ++i) {
            const Hit& hit = found.hits[i];
            PyObject* item = Py_BuildValue("(ldd)", hit.at, hit.value, hit.turn);
            if (item == nullptr) {
                Py_DECREF(hits);
                return nullptr;
            }
            PyList_SET_ITEM(hits, static_cast<Py_ssize_t>(i), item);
        }
        return Py_BuildValue("(Nld)", hits, found.passed, found.rejected);
    } catch (const std::exception& error) {
        if (!PyErr_Occurred()) PyErr_SetString(PyExc_ValueError, error.what());
        return nullptr;
    }
}

PyMethodDef methods[] = {
    {"prepare", native_prepare, METH_O, "Spectrum of the preamble's base for scan()."},
    {"scan", native_scan, METH_VARARGS, "Both detector stages at every offset of one buffer."},
    {nullptr, nullptr, 0, nullptr},
};

PyModuleDef module = {
    PyModuleDef_HEAD_INIT,
    "_sync_long_native",
    "Native two-stage scan for the long preamble.",
    -1,
    methods,
};

}  // namespace

PyMODINIT_FUNC PyInit__sync_long_native() {
    return PyModule_Create(&module);
}
