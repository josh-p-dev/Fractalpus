# AnytimeScientist

Pure Python 3.10+ standard-library (`python -I` compatible) sequential hypothesis-testing and closed-loop mutation evaluation engine in `fractalpus/anytime_scientist.py` (historical/archived reference; module is no longer present at that path — see `benchmarks/anytime_scientist_w22b.py` if relevant).

## 1. Architecture

`AnytimeScientist` combines causal off-policy pre-screening, anytime-valid sequential testing, early abort rules, multiple-testing FDR control, and automated promotion/graveyarding:

1. **Strict Input Validation (`_require_finite_float`, `_validate_traces_strict`)**: Rejects `None`, `bool`, `NaN`, and `Inf` without coercing missing values to `0.0`.
2. **Causal DR-OPE Pre-Screening (`prescreen_dr_ope`)**: Uses `DoublyRobustOPE` (`fractalpus.causal_replay`) to compute doubly-robust terms, effective sample size (`ess`), and `clipping_rate`. Streams with `ess < min_ess` or `clipping_rate > max_clipping_rate` are immediately marked `INCONCLUSIVE` (`ope_prescreen_failed`).
3. **Sequential Evaluation (`evaluate_stream`)**: Streams observations through `BettingEProcess` with:
   - **Ceiling-Saturation Abort (`CEILING_ABORT`)**: Aborts early if the trailing `ceiling_window` observations are saturated at the upper bound (`var <= 1e-12` and `|mean - high| <= 1e-9`).
   - **Early Regression Abort (`GRAVEYARDED`)**: Aborts early if the anytime-valid confidence sequence upper bound falls below zero (`cs_high < 0.0`).
   - **Confirmation (`CONFIRMED`)**: Confirms when the e-value crosses Ville's threshold (`e_value >= 1 / alpha`) and `cs_low > 0.0`.
4. **Online Multiple-Testing Control (`StoppedEBHController`)**: Registers each hypothesis arm's `BettingEProcess` and applies stopped e-BH (`select_discoveries`) across concurrent arms.
5. **Closed-Loop Ledger & Promotion Hooks**:
   - `GRAVEYARDED` verdicts with `state_dir` and `proposal` record a `NegativeResultLedger` entry.
   - `CONFIRMED` verdicts with `state_dir`, `proposal`, and `trial_receipt` invoke `promote_winner` (respecting `dry_run`).
   - Every cycle returns a `ScientistCycleReceipt` with a canonical SHA-256 `provenance_sha256`.

## 2. Mathematical Guarantees

### ONS Betting E-Process (`BettingEProcess`)
Under the null hypothesis $H_0: \mathbb{E}[X_t \mid \mathcal{F}_{t-1}] = \mu_0$ with $X_t \in [\text{low}, \text{high}]$, the wealth process
$$W_t = \prod_{i=1}^t \bigl(1 + \lambda_i (X_i - \mu_0)\bigr), \quad W_0 = 1.0$$
uses predictable Online Newton Step (ONS) bets $\lambda_i$ clipped to the strict positivity domain $1 + \lambda (x - \mu_0) > 0$. By Ville's inequality, $W_t$ is a non-negative martingale under $H_0$, guaranteeing anytime-valid Type-I error control under arbitrary optional stopping:
$$\mathbb{P}_{H_0}\!\left(\exists t \ge 1 : W_t \ge \frac{1}{\alpha}\right) \le \alpha.$$

### MEL-OPE Confidence Sequence (`confidence_sequence`)
The confidence sequence $(\text{cs\_low}, \text{cs\_high})$ at level $\alpha$ is obtained by inverting the betting e-process over $\mu \in [\text{low}, \text{high}]$:
$$\{\mu : W_t(\mu) < 1/\alpha\}$$
using a 101-point grid scan followed by 20-step bisection refinement at both endpoints. By Ville's inequality, $\mathbb{P}(\forall t \ge 1,\, \mu^* \in [\text{cs\_low}_t, \text{cs\_high}_t]) \ge 1 - \alpha$.

### Stopped e-BH Online FDR (`StoppedEBHController`)
Given $m$ concurrent hypothesis arms with e-values $E_1, \dots, E_m$ sorted in descending order $E_{(1)} \ge \dots \ge E_{(m)}$, `select_discoveries(fdr_alpha)` selects the largest $k$ such that:
$$E_{(k)} \ge \frac{m}{\alpha_{\text{FDR}} \cdot k}.$$
Because each $E_j$ is a valid stopped e-value, e-BH controls the False Discovery Rate at level $\alpha_{\text{FDR}}$ without independence assumptions across arms.

## 3. Configuration & Usage

### `AnytimeConfig` Defaults
- `alpha = 0.05`
- `fdr_alpha = 0.05`
- `min_ess = 30.0`
- `max_clipping_rate = 0.25`
- `ceiling_window = 12`
- `max_steps = 200`
- `ons_eta = 0.5`
- `value_bounds = (-20.0, 20.0)`

### Python API
```python
from fractalpus.anytime_scientist import AnytimeConfig, AnytimeScientist

sci = AnytimeScientist(config=AnytimeConfig(alpha=0.05, max_steps=100, value_bounds=(-1.0, 1.0)))
receipt = sci.evaluate_stream("hyp-1", [0.4] * 60, ess=80.0, clipping_rate=0.05)
discoveries = sci.ebh.select_discoveries(fdr_alpha=0.05)
```

### CLI
Run the built-in self-test under isolated Python (`python -I`):
```bash
python -I -m fractalpus.anytime_scientist --self-test
```
