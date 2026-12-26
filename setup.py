import platform
from pathlib import Path

from setuptools import Extension, setup
from setuptools.command.build_py import build_py

# The link-adaptation threshold table lives in configs/ (the one source the
# repository edits); a built package has no configs/, so ship a copy inside
# ofdm_message_link/la/, where la.thresholds looks when configs/ is absent.
THRESHOLDS = Path("configs") / "la" / "thresholds_pluto_v5.yaml"

# Portable on purpose: no -march or ISA flag, so one build runs on any x86-64
# and the same source builds on aarch64 (Jetson).  -ffp-contract=off keeps the
# compiler from fusing a*b+c, which aarch64 compilers do by default, so the
# native results round like the NumPy reference on every platform.
NATIVE_FLAGS = ["-O3", "-std=c++17", "-ffp-contract=off"]

# The LDPC module is OCUDU's SIMD code (third_party/README.md).  NEON is part of
# aarch64; on x86-64 this one module needs AVX2.  It is imported only when the
# new air format is used, so the others still run on any x86-64.
OCUDU = "third_party/ocudu"
OCUDU_LDPC = f"{OCUDU}/lib/phy/upper/channel_coding/ldpc"
LDPC_SIMD, LDPC_FLAGS = (
    ("neon", []) if platform.machine() in ("aarch64", "arm64") else ("avx2", ["-mavx2"])
)
LDPC_SOURCES = [
    "src/ofdm_link/phy/ldpc_native.cpp",
    f"{OCUDU_LDPC}/ldpc_graph_impl.cpp",
    f"{OCUDU_LDPC}/ldpc_luts_impl.cpp",
    f"{OCUDU_LDPC}/ldpc_encoder_impl.cpp",
    f"{OCUDU_LDPC}/ldpc_encoder_generic.cpp",
    f"{OCUDU_LDPC}/ldpc_encoder_{LDPC_SIMD}.cpp",
    f"{OCUDU_LDPC}/ldpc_decoder_impl.cpp",
    f"{OCUDU_LDPC}/ldpc_decoder_{LDPC_SIMD}.cpp",
    f"{OCUDU}/lib/phy/upper/channel_coding/crc_calculator_lut_impl.cpp",
    f"{OCUDU}/lib/phy/upper/log_likelihood_ratio.cpp",
    f"{OCUDU}/lib/ocuduvec/bit.cpp",
    f"{OCUDU}/lib/ocuduvec/compare.cpp",
]


class BuildPyWithThresholds(build_py):
    def run(self):
        super().run()
        target = Path(self.build_lib) / "ofdm_message_link" / "la" / THRESHOLDS.name
        self.mkpath(str(target.parent))
        self.copy_file(str(THRESHOLDS), str(target))


setup(
    cmdclass={"build_py": BuildPyWithThresholds},
    ext_modules=[
        Extension(
            "ofdm_link.phy._turbo_native",
            ["src/ofdm_link/phy/turbo_native.cpp"],
            language="c++",
            extra_compile_args=NATIVE_FLAGS,
        ),
        Extension(
            "ofdm_link.phy._acq_native",
            ["src/ofdm_link/phy/acq_native.cpp"],
            language="c++",
            extra_compile_args=NATIVE_FLAGS,
        ),
        Extension(
            "ofdm_link.phy._header_native",
            ["src/ofdm_link/phy/header_native.cpp"],
            language="c++",
            extra_compile_args=NATIVE_FLAGS,
        ),
        Extension(
            "ofdm_link.phy._sync_long_native",
            ["src/ofdm_link/phy/sync_long_native.cpp"],
            language="c++",
            extra_compile_args=NATIVE_FLAGS,
        ),
        Extension(
            "ofdm_link.phy._tx_native",
            ["src/ofdm_link/phy/tx_native.cpp"],
            language="c++",
            extra_compile_args=NATIVE_FLAGS,
        ),
        Extension(
            "ofdm_link.phy._ldpc_native",
            LDPC_SOURCES,
            include_dirs=[
                f"{OCUDU}/include",
                OCUDU_LDPC,
                f"{OCUDU}/lib/phy/upper/channel_coding",
                "third_party/fmt_stub",
            ],
            language="c++",
            extra_compile_args=[*NATIVE_FLAGS, "-fno-trapping-math", *LDPC_FLAGS],
        ),
    ],
)
