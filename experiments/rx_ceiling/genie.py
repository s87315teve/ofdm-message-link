"""Data-aided ("genie") error budget of one received wire-v5 burst.

The receiver under test only supplies the decoded PSDU body, MCS and scrambler
seed.  From those the burst is re-encoded (``encode_burst_v5``), so every
transmitted frequency-domain value X[s, k] is known.  Everything below then
works on the received samples and X only; no estimate of the receiver under
test (its channel estimate, pilot tracking) is used, so receiver-processing
loss and hardware impairments are separated.

Model of the payload symbols after CFO correction (s = OFDM symbol, k = carrier)::

    Y[s,k] = H[k] X[s,k] R[s,k]                      linear part
           + rx_image : nu(k)   * Q[s,k]             Q = FFT of conj(y_raw) re-rotated
           + tx_image : beta(k) * H[k] conj(X[s,-k]) R[s,k]
           + rx_dc    : c       * D[s,k]             D = FFT of the RX DC rotated by -CFO
           + tx_nl    : a3 * U3 + a5 * U5            U = H FFT(x|x|^2), H FFT(x|x|^4), made
                                                     orthogonal to H X R carrier by carrier
           + residual (additive noise, phase-noise ICI, anything else)

with R[s,k] = exp(j (phi_s + k theta_s)): phi_s the per-symbol common phase
(CPE: residual CFO + slow phase noise), theta_s the timing slope (a straight
line over the burst: sample-clock offset).  H, phi, theta are fitted on all
payload symbols jointly; the image, DC and nonlinearity coefficients by one
joint least-squares fit.  ``nu`` and ``beta`` are quadratic in k (filter
mismatch makes IQ imbalance frequency dependent).

Every contribution is returned as a power ratio to the linear signal power
(ESR, linear; ``10 log10`` gives the error level in dB below the signal), per
carrier and overall, so they add up: total residual before the fit =
sum of the explained parts + what is left.

Known limits (see summary.md): the per-symbol CPE and H fits each absorb a
little of the residual (about 1/52 and 1/N_sym of it); ``dof_correction``
undoes that on average.  A memoryless TX nonlinearity is assumed (the
channel is applied after it); an RX-side compression looks almost the same on
a flat channel and is counted here too.
"""

from __future__ import annotations

from dataclasses import dataclass, field

import numpy as np

FFT = 64
CP = 16
ACTIVE = np.array([k for k in range(-26, 27) if k != 0])
PILOTS = np.array([-21, -7, 7, 21])
DATA = np.array([k for k in ACTIVE if k not in PILOTS])
ACTIVE_BINS = ACTIVE % FFT
MIRROR_BINS = (-ACTIVE) % FFT
#: First payload sample from the STF start (STF 160 + LTF 160 + SIG 240).
PAYLOAD_OFFSET = 560
LTF_WINDOWS = (192, 256)
SIG_OFFSET = 320


def symbol_windows(n_payload: int, backoff: int) -> tuple[np.ndarray, np.ndarray]:
    """Start sample (from STF start) of every payload FFT window, and of the 2 LTF windows."""

    payload = PAYLOAD_OFFSET + 80 * np.arange(n_payload) + CP - backoff
    ltf = np.array(LTF_WINDOWS) - backoff
    return payload, ltf


def spectra(x: np.ndarray, starts: np.ndarray, origin: int = 0) -> np.ndarray:
    """64-point orthonormal FFT of each window ``x[origin + start : +64]``."""

    idx = origin + starts[:, None] + np.arange(FFT)[None, :]
    return np.fft.fft(x[idx], axis=1, norm="ortho")


@dataclass
class GenieResult:
    """One burst's error budget.  Arrays are over ``ACTIVE`` carriers unless named."""

    n_sym: int
    signal_power: np.ndarray            # mean |H X|^2 per carrier
    esr_total: np.ndarray               # residual after the linear (H, CPE, slope) fit
    esr_parts: dict[str, np.ndarray]    # explained by each model term, per carrier
    esr_left: np.ndarray                # left after all terms
    esr_cpe: float                      # what the per-symbol CPE removed (vs a smooth phase), overall
    coefficients: dict[str, list] = field(default_factory=dict)
    phi: np.ndarray | None = None
    theta: np.ndarray | None = None
    amp_bins: dict | None = None        # time-domain residual vs TX amplitude
    cfo_refined: float = 0.0            # subcarrier spacings
    esr_pn_ici: float = 0.0             # quadrature excess of esr_left (phase-noise ICI), overall
    rx_stages: dict | None = None       # ESR with receiver-like estimates (see analyse_burst)
    timing_offset: int = 0              # integer samples vs the acquisition

    def db(self, value) -> float:
        return float(10 * np.log10(max(float(value), 1e-30)))


def _orthogonal_to(u: np.ndarray, v: np.ndarray) -> np.ndarray:
    """Remove from u (symbols x carriers) its projection on v, carrier by carrier."""

    num = np.sum(u * np.conj(v), axis=0)
    den = np.sum(np.abs(v) ** 2, axis=0)
    return u - v * (num / np.maximum(den, 1e-30))[None, :]


def fit_linear(Y: np.ndarray, X: np.ndarray, iterations: int = 4):
    """Fit H[k], phi_s, theta_s (straight line) on active carriers.  Returns H, phi, theta, R."""

    k = ACTIVE.astype(float)
    S = Y.shape[0]
    H = np.sum(Y * np.conj(X), axis=0) / np.maximum(np.sum(np.abs(X) ** 2, axis=0), 1e-30)
    theta = np.zeros(S)
    phi = np.zeros(S)
    for _ in range(iterations):
        Z = Y * np.conj(X) * np.conj(H)[None, :] * np.exp(-1j * k[None, :] * theta[:, None])
        phi = np.angle(np.sum(Z, axis=1))
        Z = Z * np.exp(-1j * phi)[:, None]
        # residual slope per symbol from neighbouring carriers (only 1-spaced pairs)
        pairs = np.where(np.diff(ACTIVE) == 1)[0]
        dtheta = np.angle(np.sum(Z[:, pairs + 1] * np.conj(Z[:, pairs]), axis=1))
        sidx = np.arange(S)
        line = np.polyfit(sidx, dtheta, 1) if S > 2 else np.array([0.0, np.mean(dtheta)])
        theta = theta + np.polyval(line, sidx)
        R = np.exp(1j * (phi[:, None] + k[None, :] * theta[:, None]))
        H = np.sum(Y * np.conj(X * R), axis=0) / np.maximum(np.sum(np.abs(X) ** 2, axis=0), 1e-30)
    Z = Y * np.conj(X) * np.conj(H)[None, :] * np.exp(-1j * k[None, :] * theta[:, None])
    phi = np.angle(np.sum(Z, axis=1))
    R = np.exp(1j * (phi[:, None] + k[None, :] * theta[:, None]))
    H = np.sum(Y * np.conj(X * R), axis=0) / np.maximum(np.sum(np.abs(X) ** 2, axis=0), 1e-30)
    return H, phi, theta, R


def analyse_burst(
    rx: np.ndarray,
    ref: np.ndarray,
    stf_start: int,
    cfo_norm: float,
    *,
    tx_peak: float = 0.7,
    backoff: int = 2,
    search: int = 6,
    nl_order: int = 5,
) -> GenieResult:
    """Error budget of one burst.

    ``rx`` raw received samples (full buffer, not CFO-corrected); ``ref`` the
    re-encoded burst (no guards); ``stf_start`` its first sample in ``rx``;
    ``cfo_norm`` the receiver's acquired CFO in subcarrier spacings (only a
    starting point: what is left is fitted as part of phi).
    """

    L = ref.size
    n_payload = (L - PAYLOAD_OFFSET) // 80
    pad = search + 8
    lo = stf_start - pad
    if lo < 0 or stf_start + L + pad > rx.size:
        raise ValueError("burst too close to the buffer edge")
    seg = rx[lo : stf_start + L + pad].astype(np.complex128)
    omega = 2 * np.pi * cfo_norm / FFT
    n = np.arange(seg.size) - pad
    rot = np.exp(-1j * omega * n)
    yc = seg * rot
    # integer timing: correlate LTF+SIG
    r0 = ref.astype(np.complex128)
    best, d0 = -1.0, 0
    for d in range(-search, search + 1):
        c = abs(np.vdot(r0[160:560], yc[pad + d + 160 : pad + d + 560]))
        if c > best:
            best, d0 = c, d
    tx = r0 * (tx_peak / np.max(np.abs(r0)))
    starts, _ = symbol_windows(n_payload, backoff)
    origin_rx = pad + d0
    Yf = spectra(yc, starts, origin_rx)
    Xf = spectra(tx, starts, 0)
    Y, X = Yf[:, ACTIVE_BINS], Xf[:, ACTIVE_BINS]
    H, phi, theta, R = fit_linear(Y, X)
    # refine the CFO from the CPE trend (a CFO error left in leaves ICI inside every symbol)
    for _ in range(2):
        slope = np.polyfit(80.0 * np.arange(phi.size), np.unwrap(phi), 1)[0]
        omega += slope
        rot = np.exp(-1j * omega * n)
        yc = seg * rot
        Yf = spectra(yc, starts, origin_rx)
        Y = Yf[:, ACTIVE_BINS]
        H, phi, theta, R = fit_linear(Y, X)
    cfo_refined = omega * FFT / (2 * np.pi)
    S = Y.shape[0]
    model = H[None, :] * X * R
    E = Y - model
    sig = np.mean(np.abs(model) ** 2, axis=0)
    # dof: H removes 1/S of the residual per carrier, phi 1/52 per symbol, theta ~0
    dof = 1.0 / (1.0 - 1.0 / S - 1.0 / ACTIVE.size)
    esr_total = np.mean(np.abs(E) ** 2, axis=0) / sig * dof

    # CPE: replace phi by a smooth (quadratic) fit over the burst and see what is added
    sidx = np.arange(S)
    phi_u = np.unwrap(phi)
    smooth = np.polyval(np.polyfit(sidx, phi_u, 2), sidx)
    dphi = phi_u - smooth
    snr_lin = 1.0 / max(np.mean(esr_total), 1e-12)
    est_var = 1.0 / (2.0 * ACTIVE.size * snr_lin)
    esr_cpe = max(float(np.mean(dphi**2) - est_var), 0.0)

    # ---- regressors (payload windows only), fitted jointly with H / phi / theta
    kn = ACTIVE / 26.0
    # RX image in the corrected domain: nu conj(raw) e^{-jwn} (= nu conj(yc) e^{-j2wn})
    q = np.conj(seg) * rot
    Q = spectra(q, starts, origin_rx)[:, ACTIVE_BINS]
    D = spectra(rot.astype(np.complex128), starts, origin_rx)[:, ACTIVE_BINS]
    U = [spectra(tx * np.abs(tx) ** (order - 1), starts, 0)[:, ACTIVE_BINS] for order in range(3, nl_order + 1, 2)]
    # Without a frequency offset between the TX and RX LOs the two images are
    # the same regressor (conj X[-k] with the same rotation): fit them as one.
    T0 = H[None, :] * np.conj(Xf[:, MIRROR_BINS]) * R
    corr = abs(np.vdot(Q, T0)) / max(np.linalg.norm(Q) * np.linalg.norm(T0), 1e-30)
    separable = corr < 0.5

    def build(H, R, model):
        T = H[None, :] * np.conj(Xf[:, MIRROR_BINS]) * R
        regs = {}
        if separable:
            regs["rx_image"] = [_orthogonal_to(Q * kn[None, :] ** p, model) for p in range(3)]
            regs["tx_image"] = [_orthogonal_to(T * kn[None, :] ** p, model) for p in range(3)]
        else:
            regs["iq_image"] = [_orthogonal_to(T * kn[None, :] ** p, model) for p in range(3)]
        regs["rx_dc"] = [_orthogonal_to(D, model)]
        regs["tx_nonlinear"] = [_orthogonal_to(H[None, :] * u * R, model) for u in U]
        names = [name for name, lst in regs.items() for _ in lst]
        A = np.stack([col.ravel() for lst in regs.values() for col in lst], axis=1)
        return regs, names, A

    for _ in range(3):
        regs, names, A = build(H, R, model)
        coef, *_ = np.linalg.lstsq(A, E.ravel(), rcond=None)
        terms = (A @ coef).reshape(E.shape)
        H, phi, theta, R = fit_linear(Y - terms, X)
        model = H[None, :] * X * R
        E = Y - model
        sig = np.mean(np.abs(model) ** 2, axis=0)
    regs, names, A = build(H, R, model)
    coef, *_ = np.linalg.lstsq(A, E.ravel(), rcond=None)
    parts = {}
    fitted_all = np.zeros_like(E)
    for name in regs:
        sel = [i for i, nm in enumerate(names) if nm == name]
        f = (A[:, sel] @ coef[sel]).reshape(E.shape)
        fitted_all += f
        parts[name] = np.mean(np.abs(f) ** 2, axis=0) / sig
    left = E - fitted_all
    # each fitted parameter absorbs about 1/(S*52) of the residual
    dof_left = 1.0 / (1.0 - 1.0 / S - 1.0 / ACTIVE.size - len(names) / (S * ACTIVE.size))
    esr_left = np.mean(np.abs(left) ** 2, axis=0) / sig * dof_left
    phi_u = np.unwrap(phi)
    smooth = np.polyval(np.polyfit(sidx, phi_u, 2), sidx)
    dphi = phi_u - smooth
    est_var = float(np.mean(esr_left)) / (2.0 * ACTIVE.size)
    esr_cpe = max(float(np.mean(dphi**2) - est_var), 0.0)
    coefficients = {}
    for name in regs:
        sel = [i for i, nm in enumerate(names) if nm == name]
        coefficients[name] = [[float(c.real), float(c.imag)] for c in coef[sel]]

    # Receiver-like stages, to split the receiver's processing loss from the hardware:
    # (1) channel from the two LTF symbols only (what the receiver has), genie phases;
    # (2) the same LTF channel projected on 20 taps [-4, 16) as refine_channel_estimate does;
    # (3) (2) plus a common phase from the 4 pilots only, per symbol.
    k = ACTIVE.astype(float)
    _, ltf_starts = symbol_windows(n_payload, backoff)
    Yl = spectra(yc, ltf_starts, origin_rx)[:, ACTIVE_BINS]
    Xl = spectra(tx, ltf_starts, 0)[:, ACTIVE_BINS]
    H_ltf = np.mean(Yl / Xl, axis=0)
    taps = np.arange(-4, 16)
    F = np.exp(-2j * np.pi * np.outer(k, taps) / FFT)
    H_sm = F @ np.linalg.lstsq(F, H_ltf, rcond=None)[0]
    stages = {}
    ref_e = Y - fitted_all  # images/DC/NL stay in, as the receiver sees them
    pil = np.isin(ACTIVE, PILOTS)
    for name, Hs, pilots_only in (("ltf_channel", H_ltf, False), ("ltf_channel_smoothed", H_sm, False),
                                  ("smoothed_plus_pilot_cpe", H_sm, True)):
        Z = Y * np.conj(Hs[None, :] * X) * np.exp(-1j * k[None, :] * theta[:, None])
        ph = np.angle(np.sum(Z[:, pil] if pilots_only else Z, axis=1))
        Rs = np.exp(1j * (ph[:, None] + k[None, :] * theta[:, None]))
        Es = Y - Hs[None, :] * X * Rs
        stages[name] = float(np.sum(np.abs(Es) ** 2) / np.sum(np.abs(Hs[None, :] * X) ** 2))
    del ref_e

    # Phase-noise ICI: a phase error rotates the signal, so the error it leaves is in
    # quadrature to the signal sample by sample; additive noise is circular (as much
    # in phase as in quadrature).  The quadrature excess of what is left estimates the
    # phase-noise part of esr_left.
    full_l = np.zeros((S, FFT), complex)
    full_l[:, ACTIVE_BINS] = left
    full_s = np.zeros((S, FFT), complex)
    full_s[:, ACTIVE_BINS] = model
    lt = np.fft.ifft(full_l, axis=1, norm="ortho").ravel()
    st = np.fft.ifft(full_s, axis=1, norm="ortho").ravel()
    proj = lt * np.conj(st) / np.maximum(np.abs(st), 1e-12)
    quad_excess = float((np.sum(proj.imag**2) - np.sum(proj.real**2)) / np.sum(np.abs(st) ** 2)) * dof_left
    # ``left`` per carrier is weighted by 1/sig per carrier; overall it is sum/sum
    esr_pn_ici = max(quad_excess, 0.0)

    # time-domain residual vs TX amplitude (after removing images and DC only)
    nonl = [i for i, nm in enumerate(names) if nm != "tx_nonlinear"]
    e_lin = E - (A[:, nonl] @ coef[nonl]).reshape(E.shape)
    full_e = np.zeros((S, FFT), complex)
    full_e[:, ACTIVE_BINS] = e_lin
    full_m = np.zeros((S, FFT), complex)
    full_m[:, ACTIVE_BINS] = model
    et = np.fft.ifft(full_e, axis=1, norm="ortho").ravel()
    mt = np.fft.ifft(full_m, axis=1, norm="ortho").ravel()
    xt = np.abs(tx[starts[:, None] + np.arange(FFT)[None, :]]).ravel()
    edges = np.quantile(xt, [0, 0.5, 0.8, 0.95, 0.99, 1.0])
    amp_bins = {"edges": edges.tolist(), "esr": [], "n": [], "gain_db": [], "phase_deg": []}
    for a, b in zip(edges[:-1], edges[1:]):
        m = (xt >= a) & (xt <= b)
        amp_bins["n"].append(int(m.sum()))
        amp_bins["esr"].append(float(np.mean(np.abs(et[m]) ** 2) / np.mean(np.abs(mt[m]) ** 2)))
        ratio = np.sum((mt[m] + et[m]) * np.conj(mt[m])) / np.sum(np.abs(mt[m]) ** 2)
        amp_bins["gain_db"].append(float(20 * np.log10(abs(ratio))))
        amp_bins["phase_deg"].append(float(np.degrees(np.angle(ratio))))
    return GenieResult(
        n_sym=S,
        signal_power=sig,
        esr_total=esr_total,
        esr_parts=parts,
        esr_left=esr_left,
        esr_cpe=esr_cpe,
        coefficients=coefficients,
        phi=phi,
        theta=theta,
        amp_bins=amp_bins,
        cfo_refined=float(cfo_refined),
        esr_pn_ici=esr_pn_ici,
        rx_stages=stages,
        timing_offset=int(d0),
    )


def noise_per_carrier(noise: np.ndarray, *, keep_fraction: float = 0.8) -> np.ndarray:
    """Mean power per active carrier of 64-sample windows of a TX-off recording.

    Windows are ranked by total power and only the quietest ``keep_fraction``
    are kept, so bursts of other users (Wi-Fi) do not count as receiver noise.
    """

    m = noise.size // FFT
    w = np.fft.fft(noise[: m * FFT].reshape(m, FFT).astype(np.complex128), axis=1, norm="ortho")
    tot = np.sum(np.abs(w) ** 2, axis=1)
    keep = tot <= np.quantile(tot, keep_fraction)
    return np.mean(np.abs(w[keep][:, ACTIVE_BINS]) ** 2, axis=0)
